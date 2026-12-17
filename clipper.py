"""
Builds each half's compilation as fast as the machine allows.

Plain compilations: every action is cut (frame-accurate, in parallel) and the
cuts are joined without re-encoding.

Transitions: xfade needs a re-encode, so the clips are read straight from the
source (no intermediate cut files) and blended in parallel batches. The
watermark and the final encode happen once, in the last pass.

Settings (encoder, parallel jobs, threads, presets, batch size) are chosen from
the CPU, free RAM and available hardware encoders.

Environment overrides (all optional):
  PLAYERWATCH_ENCODER  = auto | libx264 | h264_nvenc | h264_qsv | h264_amf | h264_videotoolbox
  PLAYERWATCH_JOBS     = number of FFmpeg processes to run at once
  PLAYERWATCH_HWDECODE = 0 to turn off hardware decoding
  PLAYERWATCH_RETRIES  = extra attempts when an FFmpeg call fails (default 2)
"""
import json
import math
import os
import random
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from database import VIDEO_TRANSITIONS, VIDEO_CONFIG

CPU_COUNT = os.cpu_count() or 4
FFMPEG = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
# Extra attempts for an FFmpeg call that fails, before falling back to software x264
RETRIES = max(0, int(os.environ.get("PLAYERWATCH_RETRIES", "2") or 2))
ALL_TRANSITIONS = [t for t in VIDEO_TRANSITIONS if t != "random"]

# --------------------------------------------------------------------------
# Encoder profiles
#
# "cut" and "batch" are intermediates that get re-encoded later, so they favour
# speed with high quality; "final" is what the user keeps. Software presets
# scale with CPU size: small CPUs get the fastest presets.
# --------------------------------------------------------------------------


def _profiles() -> dict:
    weak_cpu = CPU_COUNT <= 4
    fast_preset = "ultrafast" if weak_cpu else "veryfast"
    final_preset = "veryfast" if weak_cpu else "fast"
    return {
        "libx264": {
            "cut":   ["-c:v", "libx264", "-preset", fast_preset, "-crf", "18"],
            "batch": ["-c:v", "libx264", "-preset", fast_preset, "-crf", "16"],
            "final": ["-c:v", "libx264", "-preset", final_preset, "-crf", "23"],
            "pix_fmt": "yuv420p",
        },
        "h264_nvenc": {
            "cut":   ["-c:v", "h264_nvenc", "-preset", "p3", "-rc", "vbr", "-cq", "19", "-b:v", "0"],
            "batch": ["-c:v", "h264_nvenc", "-preset", "p3", "-rc", "vbr", "-cq", "17", "-b:v", "0"],
            "final": ["-c:v", "h264_nvenc", "-preset", "p5", "-tune", "hq", "-rc", "vbr",
                      "-cq", "22", "-b:v", "0", "-spatial-aq", "1"],
            "pix_fmt": "yuv420p",
        },
        "h264_qsv": {
            "cut":   ["-c:v", "h264_qsv", "-preset", "veryfast", "-global_quality", "19"],
            "batch": ["-c:v", "h264_qsv", "-preset", "veryfast", "-global_quality", "17"],
            "final": ["-c:v", "h264_qsv", "-preset", "faster", "-global_quality", "22"],
            "pix_fmt": "nv12",
        },
        "h264_amf": {
            "cut":   ["-c:v", "h264_amf", "-quality", "speed", "-rc", "cqp",
                      "-qp_i", "19", "-qp_p", "21", "-qp_b", "21"],
            "batch": ["-c:v", "h264_amf", "-quality", "speed", "-rc", "cqp",
                      "-qp_i", "17", "-qp_p", "19", "-qp_b", "19"],
            "final": ["-c:v", "h264_amf", "-quality", "balanced", "-rc", "cqp",
                      "-qp_i", "22", "-qp_p", "24", "-qp_b", "24"],
            "pix_fmt": "yuv420p",
        },
        "h264_videotoolbox": {
            "cut":   ["-c:v", "h264_videotoolbox", "-q:v", "65"],
            "batch": ["-c:v", "h264_videotoolbox", "-q:v", "70"],
            "final": ["-c:v", "h264_videotoolbox", "-q:v", "55"],
            "pix_fmt": "yuv420p",
        },
    }


PROFILES = _profiles()
# Tried in this order; the first one that really encodes on this machine wins
HARDWARE_ENCODERS = ["h264_nvenc", "h264_qsv", "h264_amf", "h264_videotoolbox"]


def _encode_args(encoder: str, kind: str) -> list:
    profile = PROFILES[encoder]
    return [*profile[kind], "-pix_fmt", profile["pix_fmt"]]


def _encoder_works(name: str) -> bool:
    """Listed encoders often can't run (no GPU, old driver), so do a real test encode"""
    try:
        result = subprocess.run(
            [*FFMPEG, "-f", "lavfi", "-i", "color=c=black:s=640x360:r=25:d=0.5",
             *_encode_args(name, "final"), "-f", "null", "-"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def detect_encoder() -> str:
    choice = os.environ.get("PLAYERWATCH_ENCODER", "auto").strip().lower()
    if choice != "auto":
        return choice if choice in PROFILES else "libx264"
    try:
        listing = subprocess.run([*FFMPEG, "-encoders"], capture_output=True, text=True,
                                 timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return "libx264"
    for name in HARDWARE_ENCODERS:
        if name in listing and _encoder_works(name):
            return name
    return "libx264"


def available_ram_gb() -> float:
    """Free memory in GB, or a conservative guess if it can't be read"""
    try:
        import psutil
        return psutil.virtual_memory().available / 2 ** 30
    except ImportError:
        pass
    try:
        if os.name == "nt":
            import ctypes

            class MemoryStatus(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
                            ("total_phys", ctypes.c_ulonglong), ("avail_phys", ctypes.c_ulonglong),
                            ("total_page", ctypes.c_ulonglong), ("avail_page", ctypes.c_ulonglong),
                            ("total_virtual", ctypes.c_ulonglong), ("avail_virtual", ctypes.c_ulonglong),
                            ("avail_ext", ctypes.c_ulonglong)]

            status = MemoryStatus()
            status.length = ctypes.sizeof(MemoryStatus)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
            return status.avail_phys / 2 ** 30
        return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 2 ** 30
    except (OSError, ValueError, AttributeError):
        return 8.0


def choose_parallelism(encoder: str, ram_gb: float) -> tuple[int, int]:
    """FFmpeg processes to run at once, and threads for each.

    Several jobs with a few threads each use a CPU far better than one job with
    many (x264 scales poorly past ~8 threads on 1080p), but never more jobs than
    free memory can carry.
    """
    cpu_slots = max(2, CPU_COUNT // 4) if CPU_COUNT >= 4 else 1
    ram_slots = max(1, int(ram_gb // 2.5))
    if encoder == "libx264":
        jobs = min(cpu_slots, ram_slots, 6)
    else:
        # GPU encoders have session limits; the CPU still decodes and filters
        jobs = min(3, cpu_slots, ram_slots)
    override = os.environ.get("PLAYERWATCH_JOBS", "").strip()
    if override.isdigit() and int(override) > 0:
        jobs = int(override)
    return jobs, min(8, max(2, CPU_COUNT // jobs))


ENCODER = detect_encoder()
RAM_GB = available_ram_gb()
MAX_FFMPEG_PROCS, THREADS_PER_JOB = choose_parallelism(ENCODER, RAM_GB)
# Hardware decoding frees the CPU for filtering when a GPU encoder is doing the encoding
HWDECODE = ENCODER != "libx264" and os.environ.get("PLAYERWATCH_HWDECODE", "1") != "0"

# Hard cap on FFmpeg processes running at once across ALL players and ALL stages
FFMPEG_SLOTS = threading.BoundedSemaphore(MAX_FFMPEG_PROCS)
# One pool shared by every player for cuts and transition batches
POOL = ThreadPoolExecutor(max_workers=MAX_FFMPEG_PROCS)
CUT_POOL = POOL  # kept for existing imports
_state_lock = threading.Lock()

print(f"[clipper] encoder={ENCODER}, {MAX_FFMPEG_PROCS} parallel FFmpeg jobs x "
      f"{THREADS_PER_JOB} threads, {RAM_GB:.1f} GB RAM free, {CPU_COUNT} CPU threads")


def xfade_batch_size(width: int, height: int) -> int:
    """Most clips one xfade pass opens at once. Memory grows with every open input
    and with resolution, so use what free RAM allows rather than a fixed number."""
    per_input_gb = 0.3 * (width * height) / (1920 * 1080)
    budget_gb = RAM_GB * 0.6 / MAX_FFMPEG_PROCS
    return max(2, min(8, int(budget_gb / per_input_gb)))


class FFmpegError(RuntimeError):
    pass


class Cancelled(FFmpegError):
    """Raised when the user cancels the run"""


CANCEL = threading.Event()
_running: set = set()
_running_lock = threading.Lock()


def reset_cancel() -> None:
    CANCEL.clear()


def cancel_all() -> None:
    """Stop every FFmpeg process now and make queued work give up"""
    CANCEL.set()
    with _running_lock:
        for proc in list(_running):
            try:
                proc.terminate()
            except OSError:
                pass


def run_ffmpeg(args: list, label: str) -> None:
    """Run FFmpeg, trying again if it fails (transient errors, memory pressure,
    antivirus or overlay tools interfering). Raises after the last attempt."""
    for attempt in range(1, RETRIES + 2):
        if CANCEL.is_set():
            raise Cancelled("Cancelled")
        with FFMPEG_SLOTS:
            if CANCEL.is_set():
                raise Cancelled("Cancelled")
            proc = subprocess.Popen([*FFMPEG, *args], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            with _running_lock:
                _running.add(proc)
            try:
                stderr = proc.communicate()[1]
            finally:
                with _running_lock:
                    _running.discard(proc)
        if CANCEL.is_set():
            raise Cancelled("Cancelled")
        if proc.returncode == 0:
            return
        tail = "\n".join(stderr.decode(errors="replace").strip().splitlines()[-15:])
        if attempt > RETRIES:
            raise FFmpegError(f"FFmpeg failed for {label} (code {proc.returncode}) "
                              f"after {attempt} attempts:\n{tail}")
        print(f"[clipper] FFmpeg failed for {os.path.basename(label)} "
              f"(attempt {attempt}/{RETRIES + 1}); retrying")
        time.sleep(1)


def run_encode(build_args, label: str) -> None:
    """Run an encode with the detected encoder. build_args(encoder, hwdecode)
    returns the FFmpeg arguments. If hardware decoding fails it is switched off,
    and if a hardware encoder then fails too (session limit, driver problem) the
    run drops to software x264 and carries on."""
    global ENCODER, HWDECODE
    encoder, hwdecode = ENCODER, HWDECODE
    try:
        run_ffmpeg(build_args(encoder, hwdecode), label)
        return
    except Cancelled:
        raise
    except FFmpegError:
        if encoder == "libx264" and not hwdecode:
            raise
    if hwdecode:
        with _state_lock:
            HWDECODE = False
        try:
            run_ffmpeg(build_args(encoder, False), label)
            return
        except Cancelled:
            raise
        except FFmpegError:
            if encoder == "libx264":
                raise
    with _state_lock:
        if ENCODER == encoder:
            print(f"[clipper] {encoder} failed ({label}); switching to libx264")
            ENCODER = "libx264"
    run_ffmpeg(build_args("libx264", False), label)


def probe_video(path: str) -> tuple[int, int, float, bool]:
    """Width, height, duration in seconds, and whether the file has audio"""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams",
         "-show_format", path],
        capture_output=True, text=True, check=True)
    data = json.loads(result.stdout)
    streams = data["streams"]
    video = next(s for s in streams if s.get("codec_type") == "video")
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    return int(video["width"]), int(video["height"]), float(data["format"]["duration"]), has_audio


def write_concat_list(list_path: str, clips: list[str]) -> None:
    with open(list_path, "w", encoding="utf-8") as f:
        for clip in clips:
            path = os.path.abspath(clip).replace("\\", "/")
            # Names like N'Golo would otherwise end the quoted string early
            path = path.replace("'", "'\\''")
            f.write(f"file 'file:{path}'\n")


def build_segments(player_events: list, duration: float) -> list[tuple[float, float]]:
    """Apply pre-action padding, post-action padding and merge overlaps.

    Event start/end values have already been adjusted for half-specific video
    calibration by scrape_events.get_events().
    """
    segments = []
    pre_action_offset = float(VIDEO_CONFIG.get("start_offset") or 0)
    post_action_padding = float(VIDEO_CONFIG.get("post_action_padding", 0.5) or 0)

    for event in sorted(player_events, key=lambda e: e["start"]):
        start = max(0.0, float(event["start"]) - pre_action_offset)
        # Goal events already end exactly GOAL_CELEBRATION_DURATION after the
        # goal timestamp; do not add ordinary post-action padding on top.
        padding = 0.0 if event.get("goal_celebration") else post_action_padding
        min_length = VIDEO_CONFIG["transition_time"] * 2 + 0.5
        end = min(max(float(event["end"]) + padding, start + min_length), duration)
        if end <= start:
            continue

        # Merge overlapping footage, avoiding repeated frames when two actions
        # occur close together.
        if segments and start <= segments[-1][1]:
            segments[-1] = (segments[-1][0], max(segments[-1][1], end))
        else:
            segments.append((start, end))
    return segments


def _watermark_filter(label_in: str, wm_index: int, width: int, height: int, label_out: str) -> str:
    padding = int(height * 0.03)
    return (f"[{wm_index}:v]scale={int(width * 0.1)}:-1,format=yuva420p[wm];"
            f"[{label_in}][wm]overlay=(W-w)/2:H-h-{padding}[{label_out}]")


# --------------------------------------------------------------------------
# Plain compilation: cut in parallel, join without re-encoding
# --------------------------------------------------------------------------

def cut_segment(video_path, start, end, out_path, watermark, width, height, keep_audio):
    def build(encoder, hwdecode):
        args = ["-threads", str(THREADS_PER_JOB)]
        if hwdecode:
            args += ["-hwaccel", "auto"]
        args += ["-ss", str(start), "-t", str(end - start), "-i", video_path]
        if watermark:
            args += ["-i", watermark, "-filter_complex",
                     _watermark_filter("0:v", 1, width, height, "v"), "-map", "[v]"]
        else:
            args += ["-map", "0:v:0"]
        if keep_audio:
            # Uncompressed audio joins without clicks or drift; encoded once at the end
            args += ["-map", "0:a:0", "-c:a", "pcm_s16le"]
        # Plain cuts are the finished video, so they get final quality
        return [*args, *_encode_args(encoder, "final"), "-threads", str(THREADS_PER_JOB), out_path]

    run_encode(build, f"{video_path} at {start}s")


def join_plain(clips, output_file, audio_path, work_dir):
    """Join without re-encoding the video"""
    list_path = os.path.join(work_dir, "clips.txt")
    write_concat_list(list_path, clips)
    args = ["-f", "concat", "-safe", "0", "-i", list_path]
    if audio_path:
        args += ["-stream_loop", "-1", "-i", audio_path, "-map", "0:v", "-map", "1:a", "-shortest"]
    args += ["-c:v", "copy", "-c:a", "aac", "-b:a", "192k", output_file]
    run_ffmpeg(args, output_file)


# --------------------------------------------------------------------------
# Transitions: clips are read straight from the source and blended with xfade
# --------------------------------------------------------------------------

def pick_transitions(transition: str, count: int) -> list[str]:
    if transition != "random":
        return [transition] * count
    return [random.choice(ALL_TRANSITIONS) for _ in range(count)]


def xfade_pass(inputs, transition, output_file, clip_audio, kind, audio_path=None,
               watermark=None, size=None):
    """Blend inputs into one file.

    inputs: list of (path, start, duration). start is None for files that were
    made by an earlier pass and are read from the beginning.
    """
    td = VIDEO_CONFIG["transition_time"]
    names = pick_transitions(transition, len(inputs) - 1)
    durations = [d for _, _, d in inputs]

    vparts, aparts = [], []
    video, audio, total = "0:v", "0:a", durations[0]
    for i in range(1, len(inputs)):
        vparts.append(f"[{video}][{i}:v]xfade=transition={names[i - 1]}:duration={td}:offset={total - td}[v{i}]")
        video = f"v{i}"
        if clip_audio:
            aparts.append(f"[{audio}][{i}:a]acrossfade=d={td}[a{i}]")
            audio = f"a{i}"
        total += durations[i] - td

    next_input = len(inputs)
    wm_index = None
    if watermark and kind == "final":
        wm_index = next_input
        next_input += 1
        vparts.append(_watermark_filter(video, wm_index, size[0], size[1], "vout"))
        video = "vout"

    has_audio = bool(audio_path or clip_audio)
    # Intermediates keep uncompressed audio; only the final file is AAC
    audio_codec = ["-c:a", "aac", "-b:a", "192k"] if kind == "final" else ["-c:a", "pcm_s16le"]

    def build(encoder, hwdecode):
        # Single-threaded filter graph and capped threads keep memory bounded
        args = ["-filter_threads", "1", "-filter_complex_threads", "1"]
        for path, start, length in inputs:
            args += ["-threads", "1"]
            if start is not None:
                if hwdecode:
                    args += ["-hwaccel", "auto"]
                args += ["-ss", str(start), "-t", str(length)]
            args += ["-i", path]
        if wm_index is not None:
            args += ["-i", watermark]
        if audio_path:
            args += ["-stream_loop", "-1", "-i", audio_path]
        args += ["-filter_complex", ";".join(vparts + aparts), "-map", f"[{video}]"]
        if has_audio:
            args += ["-map", f"{next_input}:a", "-shortest"] if audio_path else ["-map", f"[{audio}]"]
        args += _encode_args(encoder, kind)
        if has_audio:
            args += audio_codec
        return [*args, "-threads", str(THREADS_PER_JOB), output_file]

    run_encode(build, output_file)


def _even_groups(items: list, batch_size: int) -> list[list]:
    """Split into the fewest groups of at most batch_size, as equal in size as possible"""
    groups = math.ceil(len(items) / batch_size)
    base, extra = divmod(len(items), groups)
    out, i = [], 0
    for g in range(groups):
        n = base + (1 if g < extra else 0)
        out.append(items[i:i + n])
        i += n
    return out


def passes_needed(count: int, batch_size: int) -> int:
    """How many FFmpeg passes a transition join of this many clips takes"""
    if count <= batch_size:
        return 1
    groups = _even_groups(list(range(count)), batch_size)
    return sum(1 for g in groups if len(g) > 1) + passes_needed(len(groups), batch_size)


class _Counter:
    """Thread-safe step counter that reports (done, total)"""

    def __init__(self, total: int, callback):
        self.done, self.total, self.callback = 0, total, callback
        self._lock = threading.Lock()
        callback(0, total)

    def tick(self) -> None:
        with self._lock:
            self.done += 1
            self.callback(self.done, self.total)

    def tick_if_ok(self, future) -> None:
        if not future.cancelled() and future.exception() is None:
            self.tick()


def join_with_transitions(inputs, transition, output_file, audio_path, work_dir, batch_size,
                          watermark, size, clip_audio, level=0, counter=None):
    """Join in parallel batches when there are more clips than one pass can hold,
    then join the batches. Only the final pass applies the watermark and
    delivery-quality encode."""
    if len(inputs) <= batch_size:
        xfade_pass(inputs, transition, output_file, clip_audio, "final", audio_path, watermark, size)
        if counter:
            counter.tick()
        return

    td = VIDEO_CONFIG["transition_time"]
    jobs = []  # (future or None, path, start, duration)
    for n, group in enumerate(_even_groups(inputs, batch_size)):
        length = sum(d for _, _, d in group) - td * (len(group) - 1)
        if len(group) == 1:
            jobs.append((None, *group[0]))
            continue
        part = os.path.join(work_dir, f"batch{level}_{n}.mkv")
        future = POOL.submit(xfade_pass, group, transition, part, clip_audio, "batch")
        if counter:
            future.add_done_callback(counter.tick_if_ok)
        jobs.append((future, part, None, length))

    try:
        for future, *_ in jobs:
            if future is not None:
                future.result()
    finally:
        # Don't delete the folder while passes are still writing into it
        for future, *_ in jobs:
            if future is not None and not future.cancel():
                future.exception()

    merged = [(path, start, length) for _, path, start, length in jobs]
    join_with_transitions(merged, transition, output_file, audio_path, work_dir, batch_size,
                          watermark, size, clip_audio, level + 1, counter)


def render(player_events: list, video_path: str, output_file: str,
           transition: str | None = None, audio_path: str | None = None,
           progress=None) -> bool:
    """Build one half's compilation. Returns False if there was nothing to cut.

    progress(done, total) is called as the steps of this half finish."""
    width, height, duration, has_audio = probe_video(video_path)
    segments = build_segments(player_events, duration)
    if not segments:
        return False

    durations = [end - start for start, end in segments]
    td = VIDEO_CONFIG["transition_time"]
    use_transition = bool(transition) and len(segments) > 1 and all(d > td * 2 for d in durations)
    watermark = VIDEO_CONFIG["watermark_path"]
    keep_audio = has_audio and not audio_path

    try:
        with tempfile.TemporaryDirectory(dir=os.path.dirname(output_file) or ".") as work_dir:
            if use_transition:
                batch_size = xfade_batch_size(width, height)
                counter = _Counter(passes_needed(len(segments), batch_size), progress) if progress else None
                inputs = [(video_path, start, end - start) for start, end in segments]
                join_with_transitions(inputs, transition, output_file, audio_path, work_dir,
                                      batch_size, watermark, (width, height), keep_audio,
                                      counter=counter)
                return True

            counter = _Counter(len(segments) + 1, progress) if progress else None
            clips = [os.path.join(work_dir, f"{i:04d}.mkv") for i in range(len(segments))]
            futures = [POOL.submit(cut_segment, video_path, start, end, clip,
                                   watermark, width, height, keep_audio)
                       for (start, end), clip in zip(segments, clips)]
            if counter:
                for future in futures:
                    future.add_done_callback(counter.tick_if_ok)
            try:
                for future in futures:
                    future.result()
            finally:
                # Don't delete the folder while cuts are still writing into it
                for future in futures:
                    if not future.cancel():
                        future.exception()
            join_plain(clips, output_file, audio_path, work_dir)
            if counter:
                counter.tick()
        return True
    except BaseException:
        # Never leave a half-written compilation behind
        try:
            os.remove(output_file)
        except OSError:
            pass
        raise
