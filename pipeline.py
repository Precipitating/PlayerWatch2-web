"""Match loading, calibration and compilation, with no user-interface code.

The web server (server.py) calls these functions; everything the old command
line asked interactively now arrives as plain arguments.
"""
import json
import os
import re
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import action_analyser
import clipper
import database
from curl_cffi import requests as curl_requests
from database import VIDEO_CONFIG
from lxml import html
from player import Player

IMPERSONATE_TARGETS = ["chrome131", "chrome133a", "chrome136", "chrome", "safari17_0"]
LINK_PATTERN = r"^https://www\.whoscored\.com/matches/(\d+)/live(?:/.*)?$"

# Settings the user may change, with the type and lowest value allowed
TUNABLES = {
    "post_action_padding": 0.0, "goal_celebration_duration": 0.0,
    "pass_fallback": 0.5, "max_pass_extension": 0.5,
    "shot_fallback": 0.5, "max_shot_extension": 0.5,
    "action_fallback": 0.5, "max_action_extension": 0.5,
    "transition_time": 0.1,
}


# --------------------------------------------------------------------------
# Match data
# --------------------------------------------------------------------------

def parse_match_id(link: str) -> str:
    match = re.match(LINK_PATTERN, (link or "").strip())
    if not match:
        raise ValueError("The link must look like https://www.whoscored.com/matches/<id>/live/...")
    return match.group(1)


def fetch_match_page(link: str) -> str | None:
    for target in IMPERSONATE_TARGETS:
        try:
            page = curl_requests.get(link, impersonate=target, timeout=20)
        except Exception as e:
            print(f"{target}: request error ({e})")
            continue
        if page.status_code == 200 and "matchCentreData" in page.text:
            print(f"Fetched OK using {target}")
            return page.text
        print(f"{target}: HTTP {page.status_code}")
    return None


def load_match(link: str) -> tuple[str, dict[str, Any], list[dict[str, Any]], bool]:
    """Returns (match_id, match_dict, events, came_from_cache). Raises ValueError
    with a message that is safe to show to the user."""
    match_id = parse_match_id(link)
    VIDEO_CONFIG["match_id"] = match_id

    if database.init_db():
        match_dict = database.get_db_dict(match_id, "match_dict")
        events = database.get_db_dict(match_id, "events")
        if match_dict and events:
            return match_id, match_dict, events, True

    page = fetch_match_page(link.strip())
    if page is None:
        raise ValueError("Couldn't fetch the match page from WhoScored. Check the link, "
                         "or try again in a minute.")
    elements = html.fromstring(page).xpath('//script[contains(text(), "matchCentreData")]')
    if not elements:
        raise ValueError("The page loaded but has no match data. Use the match's live link.")

    raw = elements[0].text.split("matchCentreData:", 1)[1].lstrip()
    match_dict, _ = json.JSONDecoder().raw_decode(raw)
    events = match_dict["events"]
    database.add_to_db(match_id, json.dumps(match_dict),
                       json.dumps(match_dict["playerIdNameDictionary"]), json.dumps(events))
    return match_id, match_dict, events, False


def players_from_match(match_dict: dict[str, Any]) -> list[dict[str, str]]:
    names = match_dict["playerIdNameDictionary"]
    return sorted(({"id": str(pid), "name": name} for pid, name in names.items()),
                  key=lambda p: p["name"].lower())


# --------------------------------------------------------------------------
# Video helpers
# --------------------------------------------------------------------------

def probe(path: str) -> dict[str, Any]:
    width, height, duration, has_audio = clipper.probe_video(path)
    return {"width": width, "height": height, "duration": duration, "has_audio": has_audio}


def grab_frame(path: str, minute: float) -> bytes:
    """One JPEG frame, `minute` minutes into the video, for reading the match clock"""
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
         "-ss", str(minute * 60), "-i", path, "-frames:v", "1", "-an", "-sn",
         "-vf", "scale='min(1280,iw)':-2", "-q:v", "3", "-f", "mjpeg", "pipe:1"],
        capture_output=True, timeout=60)
    if result.returncode != 0 or not result.stdout:
        raise ValueError("Couldn't read a frame at that point. The video may be shorter than that.")
    return result.stdout


def calibration_offset(half: int, minute: int, shown: str) -> int:
    """Seconds between the match clock shown in the video and where it should be.

    half is 1 or 2, minute is how far into the video the frame was taken, shown
    is the match clock read from that frame as MM:SS."""
    try:
        mm, ss = shown.strip().split(":")
        mm, ss = int(mm), int(ss)
    except ValueError:
        raise ValueError("Use the format MM:SS, for example 45:27.")
    if not (0 <= mm <= 120 and 0 <= ss <= 59):
        raise ValueError("That time isn't valid. Minutes are 0 to 120, seconds 0 to 59.")
    expected = (minute if half == 1 else minute + 45) * 60
    return mm * 60 + ss - expected


# --------------------------------------------------------------------------
# Building the compilations
# --------------------------------------------------------------------------

class Job:
    """State of one run, safe to read from the web server while it works"""

    def __init__(self):
        self.lock = threading.Lock()
        self.state = "idle"          # idle, running, done, failed, cancelled
        self.log: list[str] = []
        self.players: dict[str, dict] = {}
        self.error: str | None = None

    def snapshot(self, since: int) -> dict:
        with self.lock:
            return {"state": self.state, "error": self.error, "log_next": len(self.log),
                    "log": self.log[since:], "players": json.loads(json.dumps(self.players))}

    def add_log(self, text: str) -> None:
        with self.lock:
            self.log.extend(line for line in text.splitlines() if line.strip())
            del self.log[:-3000]

    def update(self, pid: str, **values) -> None:
        with self.lock:
            self.players[pid].update(values)

    def update_half(self, pid: str, period: str, **values) -> None:
        with self.lock:
            self.players[pid]["halves"][period].update(values)


def _half_entry():
    return {"state": "waiting", "done": 0, "total": 0, "events": 0}


def build_player(spec: dict[str, Any], name: str) -> Player:
    player = Player(name, spec["id"])
    player.manual_end = bool(spec.get("manual_end"))
    if player.manual_end:
        player.end_offset = max(0, int(spec.get("end_offset") or 0))
    player.custom_audio = spec.get("custom_audio") or None
    if spec.get("action_conclusion") in ("Successful", "Unsuccessful"):
        player.action_conclusion = spec["action_conclusion"]
    player.filtered_events = spec.get("filtered_events") or None
    transition = spec.get("transition")
    player.chosen_transition = transition if transition in database.VIDEO_TRANSITIONS else None
    return player


def calculate_events(match_events: list, players: dict[str, Player]) -> None:
    """Fill each player's first/second half events, adjusted for video calibration"""
    analysed = action_analyser.analyse_player_actions(match_events, players, VIDEO_CONFIG)
    for player_id, events in analysed.items():
        player = players.get(str(player_id))
        if player is None:
            continue
        for event_data in events:
            period = event_data["period"]
            offset_key = "first_half_offset" if period == "FirstHalf" else "second_half_offset"
            calibration = float(VIDEO_CONFIG.get(offset_key, 0) or 0)
            adjusted = {**event_data,
                        "start": float(event_data["start"]) - calibration,
                        "end": float(event_data["end"]) - calibration}
            (player.first_half_events if period == "FirstHalf" else player.second_half_events).append(adjusted)


def _clip_half(job: Job, player: Player, events: list, period: str) -> None:
    os.makedirs(player.name, exist_ok=True)
    output_file = os.path.join(player.name, f"{VIDEO_CONFIG['match_id']}_{player.name}_{period}_comp.mp4")
    video_path = VIDEO_CONFIG["first_half_path"] if period == "FirstHalf" else VIDEO_CONFIG["second_half_path"]

    job.update_half(player.id, period, state="working")
    print(f"Started clipping: {output_file}")

    def progress(done, total):
        job.update_half(player.id, period, done=done, total=total)

    if not clipper.render(events, video_path, output_file, player.chosen_transition,
                          player.custom_audio, progress):
        job.update_half(player.id, period, state="empty")
        print(f"{player.name}: no clips inside the video for {period}")
        return
    setattr(player, "first_half_output" if period == "FirstHalf" else "second_half_output", output_file)
    job.update_half(player.id, period, state="done")
    print(f"Saved to: {output_file}")


def _combine(player: Player, output_file: str) -> None:
    with tempfile.TemporaryDirectory() as work_dir:
        # The halves can be built differently, so give both the same timescale
        # and audio format first. Video is copied, so this is quick.
        parts = []
        for i, half in enumerate((player.first_half_output, player.second_half_output)):
            part = os.path.join(work_dir, f"half{i}.mp4")
            clipper.run_ffmpeg(["-i", half, "-c:v", "copy", "-video_track_timescale", "90000",
                                "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                                part], part)
            parts.append(part)

        list_path = os.path.join(work_dir, "halves.txt")
        clipper.write_concat_list(list_path, parts)
        args = ["-f", "concat", "-safe", "0", "-i", list_path]
        if player.custom_audio is not None:
            args += ["-stream_loop", "-1", "-i", player.custom_audio,
                     "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                     "-map", "0:v", "-map", "1:a", "-shortest"]
        else:
            args += ["-c", "copy"]
        clipper.run_ffmpeg([*args, output_file], output_file)
    print(f"Combined to: {output_file}")


def _process_player(job: Job, player: Player) -> None:
    job.update(player.id, state="working")
    try:
        if not player.first_half_events and not player.second_half_events:
            job.update(player.id, state="no_actions")
            print(f"{player.name}: no matching actions found")
            return
        for period, events in (("FirstHalf", player.first_half_events),
                               ("SecondHalf", player.second_half_events)):
            if events:
                _clip_half(job, player, events, period)

        outputs = [p for p in (player.first_half_output, player.second_half_output) if p]
        if player.first_half_output and player.second_half_output:
            job.update(player.id, state="combining")
            full = os.path.join(player.name, f"{VIDEO_CONFIG['match_id']}_{player.name}_full_comp.mp4")
            _combine(player, full)
            outputs.insert(0, full)
        job.update(player.id, state="done", outputs=[os.path.abspath(p) for p in outputs])
    except clipper.Cancelled:
        job.update(player.id, state="cancelled")
        raise
    except Exception as e:
        job.update(player.id, state="failed", error=f"{type(e).__name__}: {e}")
        print(f"{player.name} failed: {type(e).__name__}: {e}")


class _LogTee:
    """Sends print() output from every thread into the job's log"""

    def __init__(self, job: Job, original):
        self.job, self.original = job, original

    def write(self, text):
        if text.strip():
            self.job.add_log(text)
        return self.original.write(text)

    def flush(self):
        self.original.flush()


def run_job(job: Job, params: dict[str, Any], match_events: list, names: dict[str, str]) -> None:
    """Runs on a background thread. params has been validated by the server."""
    import sys
    original = sys.stdout
    sys.stdout = _LogTee(job, original)
    try:
        clipper.reset_cancel()
        VIDEO_CONFIG.update({
            "first_half_path": params["first_half_path"],
            "second_half_path": params["second_half_path"],
            "watermark_path": params.get("watermark_path"),
            "first_half_offset": params["first_half_offset"],
            "second_half_offset": params["second_half_offset"],
            "start_offset": params["start_offset"],
            **{key: params[key] for key in TUNABLES},
        })

        players = {spec["id"]: build_player(spec, names[spec["id"]]) for spec in params["players"]}
        VIDEO_CONFIG["players_list"] = players
        with job.lock:
            job.players = {pid: {"name": p.name, "state": "waiting", "error": None, "outputs": [],
                                 "halves": {"FirstHalf": _half_entry(), "SecondHalf": _half_entry()}}
                           for pid, p in players.items()}

        calculate_events(match_events, players)
        for pid, p in players.items():
            job.update_half(pid, "FirstHalf", events=len(p.first_half_events))
            job.update_half(pid, "SecondHalf", events=len(p.second_half_events))

        cancelled = False
        with ThreadPoolExecutor(max_workers=max(1, min(os.cpu_count() or 4, len(players)))) as executor:
            futures = [executor.submit(_process_player, job, p) for p in players.values()]
            for future in as_completed(futures):
                try:
                    future.result()
                except clipper.Cancelled:
                    cancelled = True

        with job.lock:
            failed = [p["name"] for p in job.players.values() if p["state"] == "failed"]
            if cancelled or clipper.CANCEL.is_set():
                job.state = "cancelled"
            elif failed and len(failed) == len(players):
                job.state, job.error = "failed", "Every player failed. See the messages below."
            else:
                job.state = "done"
                if failed:
                    job.error = "These players failed: " + ", ".join(failed)
    except Exception as e:
        with job.lock:
            job.state, job.error = "failed", f"{type(e).__name__}: {e}"
    finally:
        sys.stdout = original
