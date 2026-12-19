"""Local web server for PlayerWatch. Listens on this computer only."""
import json
import os
import secrets
import subprocess
import sys
import threading
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import clipper
import database
import pipeline
from database import VIDEO_CONFIG

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(BASE_DIR, "web")
TOKEN = secrets.token_urlsafe(16)
MAX_BODY = 1_000_000

STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/app.css": ("app.css", "text/css; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8")}

VIDEO_TYPES = "*.mp4 *.mkv *.mov *.avi *.webm *.flv *.wmv *.mpeg *.mpg *.m4v *.ts"
AUDIO_TYPES = "*.mp3 *.wav *.aac *.m4a *.flac *.ogg *.opus *.wma *.aiff *.alac"
IMAGE_TYPES = "*.png *.jpg *.jpeg *.webp"
BROWSE = {"video": ("Select a match video", VIDEO_TYPES),
          "audio": ("Select an audio file", AUDIO_TYPES),
          "image": ("Select a watermark image", IMAGE_TYPES)}

# Runs in its own process: Tk dialogs misbehave off the main thread, and this
# keeps the server responsive while the dialog is open.
DIALOG_SCRIPT = """
import sys
from tkinter import Tk, filedialog
title, types = sys.argv[1], sys.argv[2]
root = Tk(); root.withdraw(); root.attributes('-topmost', True); root.update()
path = filedialog.askopenfilename(parent=root, title=title,
                                  filetypes=[('Supported files', types), ('All files', '*.*')])
root.destroy()
print(path)
"""

job = pipeline.Job()
match = {"id": None, "events": None, "names": {}}
start_lock = threading.Lock()


class BadRequest(Exception):
    pass


def clean_path(value) -> str:
    return str(value or "").strip().strip('"').strip("'")


def existing_file(value, what: str) -> str:
    path = clean_path(value)
    if not path or not os.path.isfile(path):
        raise BadRequest(f"{what} not found. Check the path.")
    return path


def number(value, name: str, minimum: float, integer: bool = False):
    try:
        result = int(value) if integer else float(value)
    except (TypeError, ValueError):
        raise BadRequest(f"{name} must be a number.")
    if result < minimum:
        raise BadRequest(f"{name} must be at least {minimum:g}.")
    return result


def system_info() -> dict:
    return {"encoder": clipper.ENCODER, "jobs": clipper.MAX_FFMPEG_PROCS,
            "threads": clipper.THREADS_PER_JOB, "ram_gb": round(clipper.RAM_GB, 1),
            "cpu_threads": clipper.CPU_COUNT, "hw_decode": clipper.HWDECODE}


def config_payload() -> dict:
    return {"transitions": [t for t in database.VIDEO_TRANSITIONS if t != "random"],
            "action_groups": database.ACTION_GROUPS,
            "timer_minute": VIDEO_CONFIG["timer_timestamp_minute"],
            "tunables": {key: VIDEO_CONFIG[key] for key in pipeline.TUNABLES},
            "tunable_minimums": pipeline.TUNABLES,
            "system": system_info()}


def browse(kind: str) -> dict:
    if kind not in BROWSE:
        raise BadRequest("Unknown file type.")
    title, types = BROWSE[kind]
    result = subprocess.run([sys.executable, "-c", DIALOG_SCRIPT, title, types],
                            capture_output=True, text=True)
    if result.returncode != 0:
        raise BadRequest("A file dialog isn't available here. Paste the file path instead.")
    return {"path": result.stdout.strip()}


def check_file(body: dict) -> dict:
    kind = body.get("kind")
    path = existing_file(body.get("path"), "File")
    result = {"path": os.path.abspath(path)}
    if kind == "video":
        try:
            result.update(pipeline.probe(path))
        except Exception:
            raise BadRequest("That file isn't a video FFmpeg can read.")
    return result


def load_match(body: dict) -> dict:
    try:
        match_id, match_dict, events, cached = pipeline.load_match(str(body.get("link", "")))
    except ValueError as e:
        raise BadRequest(str(e))
    players = pipeline.players_from_match(match_dict)
    match.update(id=match_id, events=events, names={p["id"]: p["name"] for p in players})
    return {"match_id": match_id, "cached": cached, "players": players}


def find_club(body: dict) -> dict:
    try:
        return {"clubs": pipeline.find_clubs(str(body.get("query", "")))}
    except ValueError as e:
        raise BadRequest(str(e))


def club_matches(body: dict) -> dict:
    try:
        return {"matches": pipeline.club_recent_matches(str(body.get("team_id", "")),
                                                        str(body.get("slug", "")).lower())}
    except ValueError as e:
        raise BadRequest(str(e))


def tournament_list(body: dict) -> dict:
    return pipeline.list_tournaments()


def tournament_seasons(body: dict) -> dict:
    link = str(body.get("link", ""))
    region, tournament = str(body.get("region", "")), str(body.get("tournament", ""))
    if not link and region.isdigit() and tournament.isdigit():
        link = f"{pipeline.WHOSCORED}/regions/{region}/tournaments/{tournament}"
    try:
        return pipeline.tournament_seasons(link)
    except ValueError as e:
        raise BadRequest(str(e))


def season_matches(body: dict) -> dict:
    try:
        return {"matches": pipeline.season_matches(str(body.get("region", "")), str(body.get("tournament", "")),
                                                   str(body.get("season", "")), str(body.get("name", "")),
                                                   str(body.get("stage", "")), str(body.get("team_id", "")))}
    except ValueError as e:
        raise BadRequest(str(e))


def club_tournaments(body: dict) -> dict:
    try:
        return {"tournaments": pipeline.club_tournaments(str(body.get("team_id", "")),
                                                         str(body.get("slug", "")).lower())}
    except ValueError as e:
        raise BadRequest(str(e))


def calibrate(body: dict) -> dict:
    try:
        offset = pipeline.calibration_offset(int(body.get("half")), int(body.get("minute")),
                                             str(body.get("shown", "")))
    except ValueError as e:
        raise BadRequest(str(e))
    return {"offset": offset}


def start(body: dict) -> dict:
    try:
        match_id = pipeline.parse_match_id(str(body.get("link", "")))
    except ValueError as e:
        raise BadRequest(str(e))
    if match["id"] != match_id or not match["events"]:
        raise BadRequest("Load the match first.")

    params = {
        "first_half_path": existing_file(body.get("first_half_path"), "The first half video"),
        "second_half_path": existing_file(body.get("second_half_path"), "The second half video"),
        "watermark_path": (existing_file(body["watermark_path"], "The watermark image")
                           if clean_path(body.get("watermark_path")) else None),
        "first_half_offset": number(body.get("first_half_offset", 0), "First half offset", -10**6),
        "second_half_offset": number(body.get("second_half_offset", 0), "Second half offset", -10**6),
        "start_offset": number(body.get("start_offset", 0), "Seconds before each action", 0, integer=True),
    }
    settings = body.get("settings") or {}
    for key, minimum in pipeline.TUNABLES.items():
        params[key] = number(settings.get(key, VIDEO_CONFIG[key]), key.replace("_", " ").capitalize(), minimum)

    known_actions = {a for group in database.ACTION_GROUPS.values() for a in group}
    players = []
    for spec in body.get("players") or []:
        pid = str(spec.get("id"))
        if pid not in match["names"]:
            raise BadRequest("One of the selected players isn't in this match.")
        audio = clean_path(spec.get("custom_audio"))
        filtered = [a for a in (spec.get("filtered_events") or []) if a in known_actions]
        players.append({
            "id": pid,
            "manual_end": bool(spec.get("manual_end")),
            "end_offset": number(spec.get("end_offset", 0), "End offset", 0, integer=True)
                          if spec.get("manual_end") else 0,
            "custom_audio": existing_file(audio, f"{match['names'][pid]}'s audio file") if audio else None,
            "action_conclusion": spec.get("action_conclusion"),
            "filtered_events": filtered,
            "transition": spec.get("transition"),
        })
    if not players:
        raise BadRequest("Select at least one player.")
    params["players"] = players

    global job
    with start_lock:
        if job.state == "running":
            raise BadRequest("A run is already in progress.")
        job = pipeline.Job()
        job.state = "running"
        threading.Thread(target=pipeline.run_job, args=(job, params, match["events"], match["names"]),
                         daemon=True).start()
    return {"ok": True}


def open_folder(body: dict) -> dict:
    path = os.path.realpath(clean_path(body.get("path")))
    folder = path if os.path.isdir(path) else os.path.dirname(path)
    try:
        inside = os.path.commonpath([folder, os.path.realpath(BASE_DIR)]) == os.path.realpath(BASE_DIR)
    except ValueError:  # different drive
        inside = False
    if not inside:
        raise BadRequest("That folder isn't one PlayerWatch made.")
    if not os.path.isdir(folder):
        raise BadRequest("That folder no longer exists.")
    if sys.platform == "win32":
        os.startfile(folder)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", folder])
    else:
        subprocess.Popen(["xdg-open", folder])
    return {"ok": True}


POST_ROUTES = {
    "/api/browse": lambda b: browse(b.get("kind")),
    "/api/check_file": check_file,
    "/api/load_match": load_match,
    "/api/find_club": find_club,
    "/api/club_matches": club_matches,
    "/api/tournaments": tournament_list,
    "/api/club_tournaments": club_tournaments,
    "/api/tournament_seasons": tournament_seasons,
    "/api/season_matches": season_matches,
    "/api/calibrate": calibrate,
    "/api/start": start,
    "/api/cancel": lambda b: (clipper.cancel_all(), {"ok": True})[1],
    "/api/open": open_folder,
}


class Handler(BaseHTTPRequestHandler):
    server_version = "PlayerWatch"

    def log_message(self, *args):  # keep the console for the run log
        pass

    # -- helpers ---------------------------------------------------------
    def send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, data: dict, status: int = 200) -> None:
        self.send(status, json.dumps(data).encode(), "application/json")

    def allowed(self, query: dict) -> bool:
        port = self.server.server_address[1]
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return False  # blocks DNS rebinding
        supplied = self.headers.get("X-Token") or (query.get("token") or [""])[0]
        return secrets.compare_digest(supplied, TOKEN)

    def guarded(self, action) -> None:
        try:
            action()
        except BadRequest as e:
            self.send_json({"error": str(e)}, 400)
        except Exception:
            traceback.print_exc()
            self.send_json({"error": "Something went wrong. Details are in the console."}, 500)

    # -- routes ----------------------------------------------------------
    def do_GET(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)

        if url.path in STATIC:
            if self.headers.get("Host") not in (f"127.0.0.1:{self.server.server_address[1]}",
                                                f"localhost:{self.server.server_address[1]}"):
                return self.send_json({"error": "Forbidden"}, 403)
            name, content_type = STATIC[url.path]
            with open(os.path.join(WEB_DIR, name), "rb") as f:
                body = f.read()
            if name == "index.html":
                body = body.replace(b"__TOKEN__", TOKEN.encode())
            return self.send(200, body, content_type)

        if not self.allowed(query):
            return self.send_json({"error": "Forbidden"}, 403)

        if url.path == "/api/config":
            return self.send_json(config_payload())
        if url.path == "/api/status":
            since = int((query.get("since") or ["0"])[0] or 0)
            return self.send_json({**job.snapshot(since), "system": system_info()})
        if url.path == "/api/frame":
            def frame():
                try:
                    data = pipeline.grab_frame(existing_file((query.get("path") or [""])[0], "The video"),
                                               number((query.get("minute") or ["20"])[0], "Minute", 0))
                except ValueError as e:
                    raise BadRequest(str(e))
                self.send(200, data, "image/jpeg")
            return self.guarded(frame)
        self.send_json({"error": "Not found"}, 404)

    def do_POST(self):
        url = urlparse(self.path)
        if not self.allowed(parse_qs(url.query)):
            return self.send_json({"error": "Forbidden"}, 403)
        route = POST_ROUTES.get(url.path)
        if route is None:
            return self.send_json({"error": "Not found"}, 404)

        def handle():
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                raise BadRequest("Request too large.")
            body = json.loads(self.rfile.read(length) or b"{}")
            self.send_json(route(body))
        self.guarded(handle)


def serve(open_browser: bool = True) -> None:
    server = None
    for port in range(8765, 8785):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if server is None:
        sys.exit("Couldn't find a free port between 8765 and 8784.")
    server.daemon_threads = True
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"PlayerWatch is running at {url}\nPress Ctrl+C here to stop it.")
    if open_browser:
        threading.Timer(0.8, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        clipper.cancel_all()
        print("\nStopped.")
