"""Vigil - goes through hours of CCTV footage, finds the motion, exports the clips.

This is the engine: no window, no Tk. vigil_gui.py is the window.

    python vigil.py scan FILE [FILE...] [--sensitivity low|medium|high] [--fps 25] [--export] [--copy]
    python vigil.py selftest

How it works
    ffmpeg decodes each recording once and hands back four tiny greyscale
    pictures a second (64 x 36, each pixel the average of that patch of the
    real picture). A patch that changes by more than the sensitivity allows
    over a second is "active". Patches that are active all the time
    (the recorder's clock, a tree in the wind) are found afterwards and
    ignored. What is left is grouped into events, and each event is cut out
    of the original recording as an MP4.

Recordings
    Anything ffmpeg opens. Three kinds matter:
      - ordinary video files (MP4, AVI, MKV, MOV, TS, DAV...): have timestamps
        and can be jumped around in.
      - recorder files that start "HXVS"/"HXVT" (EseeCloud-type recorders,
        saved as .264 / .265): ffmpeg reads these as a container too, with
        the recorder's own timestamps and sound.
      - raw H.264 / H.265 (.264 / .h264 / .265 with no wrapper): no
        timestamps at all and nothing to jump by. Vigil feeds these to ffmpeg
        itself, counts the frames and notes where every keyframe starts, so a
        clip an hour in is cut from the nearest keyframe rather than by
        decoding the hour before it. Time is frames / frame rate, and the
        frame rate is a setting because the file does not say.

ffmpeg comes from imageio-ffmpeg (baked into the built app), or from the PATH.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

APP_NAME = "Vigil"
VERSION = "1.3.0"
SETTINGS_FILE = "vigil.json"
LOG_FILE = "vigil.log"

RAW_EXTS = (".264", ".h264", ".avc", ".265", ".h265", ".hevc")
# what Add folder picks up; Add files takes anything, and ffmpeg decides what it can read
VIDEO_EXTS = RAW_EXTS + (".mp4", ".m4v", ".mov", ".qt", ".avi", ".divx", ".mkv", ".webm", ".ts", ".mts", ".m2ts",
                         ".m2t", ".mpg", ".mpeg", ".m2v", ".vob", ".wmv", ".asf", ".flv", ".f4v", ".3gp", ".3g2",
                         ".ogv", ".mxf", ".mjpeg", ".mjpg", ".dv", ".rm", ".rmvb", ".dav", ".ps", ".nut", ".y4m")

GRID_W, GRID_H = 64, 36          # the tiny picture ffmpeg hands back
CELLS = GRID_W * GRID_H
SAMPLE_FPS = 4                   # tiny pictures per second of footage
# sensitivity -> (how much a patch must change, 0-255; how many patches must change at once)
SENSITIVITY = {"low": (14, 3), "medium": (8, 2), "high": (5, 1)}
GLOBAL_SHARE = 0.40              # this much of the picture changing at once = lighting, not motion
LAG = 4                          # each picture is compared with the one this many samples (1 s) before:
                                 # slow or distant movement barely shows between neighbours
MIN_RUN = LAG + 2                # one sudden change (a clock digit, a flash) shows for exactly LAG
                                 # samples; movement has to outlast that
GLOBAL_MIN_RUN = LAG + 6         # a whole-picture change counts only if it goes on (camera moved or covered)
BUSY_SHARE = 0.30                # a patch active in more than this share of the samples never stops moving
BUSY_MAX = 0.25                  # if more of the picture than this is "busy", it is a busy scene: mask nothing
RAW_FPS_CHOICES = (5, 8, 10, 12, 15, 20, 25, 30)
PREROLL = 30.0                   # seconds decoded before a clip so the cut lands where it should
# Scanning only needs a rough picture, so the decoder skips its smoothing pass
# (measured: 1.2x faster on real 1080p H.264, more on simple pictures, same events found).
FAST_DECODE = ["-skip_loop_filter", "all"]
# The graphics chip's decoder, tried per kind of footage and kept only where it
# proves faster on this computer (see pick_decoder).
HWACCEL = {"darwin": "videotoolbox", "win32": "d3d11va"}.get(sys.platform, "")
HW_MIN_BYTES = 40 << 20          # not worth the trial run on small files
HW_TRIAL_SECONDS = 20            # footage decoded each way in the trial
HW_MUST_BEAT = 0.85              # hardware is used only if it takes under this share of software's time
_hw_choice = {}                  # (codec, width, height) -> (extra ffmpeg args, note)
COPYABLE = ("h264", "hevc")      # codecs worth copying into an MP4 untouched; the rest are re-encoded


# ------------------------------------------------------------ where things live
def writable(d):
    try:
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, ".write-test")
        with open(p, "w") as fh:
            fh.write("x")
        os.remove(p)
        return True
    except OSError:
        return False


def _user_data_dir():
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, APP_NAME)


def _app_dir():
    """Settings and the log live beside the scripts / the exe; on macOS in the
    folder containing the .app. Per-user data folder if that is read-only."""
    if not getattr(sys, "frozen", False):
        return os.path.dirname(os.path.realpath(__file__))
    exe_dir = os.path.dirname(os.path.realpath(sys.executable))
    parts = exe_dir.split(os.sep)
    if (sys.platform == "darwin" and len(parts) >= 3 and parts[-1] == "MacOS"
            and parts[-2] == "Contents" and parts[-3].endswith(".app")):
        exe_dir = os.path.dirname(os.path.dirname(os.path.dirname(exe_dir)))
    if writable(exe_dir):
        return exe_dir
    fallback = _user_data_dir()
    return fallback if writable(fallback) else exe_dir


HERE = _app_dir()


def downloads_dir():
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            buf = ctypes.c_wchar_p()

            class GUID(ctypes.Structure):
                _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                            ("Data4", wintypes.BYTE * 8)]
            g = GUID(0x374DE290, 0x123F, 0x4565, (wintypes.BYTE * 8)(0x91, 0x64, 0x39, 0xC4, 0x92, 0x5E, 0x46, 0x7B))
            if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(buf)) == 0:
                p = buf.value
                ctypes.windll.ole32.CoTaskMemFree(buf)
                if p and os.path.isdir(p):
                    return p
        except Exception:
            pass
    p = os.path.join(os.path.expanduser("~"), "Downloads")
    return p if os.path.isdir(p) else os.path.expanduser("~")


DEFAULTS = {
    "save_dir": "",
    "theme": "glass",
    "dark": True,
    "window": "",
    "last_dir": "",
    "sensitivity": "medium",
    "before": 3,               # seconds kept before the motion starts
    "after": 3,                # ...and after it stops
    "gap": 5,                  # motion less than this many seconds apart is one event
    "raw_fps": 25,             # raw .264 has no timestamps; this is what one second is
    "ignore_busy": True,       # ignore the clock and anything that never stops moving
    "copy": False,             # True = no re-encode (fast, starts on a keyframe)
    "join": False,             # also one video of all the motion per recording
    "people_only": False,      # look at each event with the detector and hide the ones with no person in them
}


def settings_path():
    return os.path.join(HERE, SETTINGS_FILE)


def load_settings():
    s = dict(DEFAULTS)
    try:
        with open(settings_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            s.update(data)
    except (OSError, ValueError):
        pass
    return s


def save_settings(s):
    tmp = settings_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(s, fh, indent=2)
    os.replace(tmp, settings_path())


def default_save_dir(s):
    d = s.get("save_dir") or ""
    return d if d and os.path.isdir(d) else downloads_dir()


def output_dir(s):
    """Clips go in a Vigil folder inside the save folder."""
    return os.path.join(default_save_dir(s), APP_NAME)


def log_line(text):
    try:
        with open(os.path.join(HERE, LOG_FILE), "a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S  ") + text + "\n")
    except OSError:
        pass


def _int(v, default, lo, hi):
    try:
        return max(lo, min(hi, int(float(v))))
    except (TypeError, ValueError):
        return default


def options(s):
    """The settings the engine reads, cleaned up."""
    sens = s.get("sensitivity")
    return {
        "sensitivity": sens if sens in SENSITIVITY else "medium",
        "before": _int(s.get("before"), 3, 0, 120),
        "after": _int(s.get("after"), 3, 0, 120),
        "gap": _int(s.get("gap"), 5, 0, 600),
        "raw_fps": _int(s.get("raw_fps"), 25, 1, 120),
        "ignore_busy": bool(s.get("ignore_busy", True)),
        "copy": bool(s.get("copy")),
        "join": bool(s.get("join")),
        "people_only": bool(s.get("people_only")),
    }


def clock(seconds, sep=":"):
    seconds = max(0, int(seconds))
    h, m, s = seconds // 3600, seconds // 60 % 60, seconds % 60
    if sep == ":":
        return f"{h}:{m:02d}:{s:02d}"
    return f"{h:02d}h{m:02d}m{s:02d}s"


def human_size(n):
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("bytes", "KB") else f"{n:.1f} {unit}"
        n /= 1024.0


def find_videos(folder):
    """Every video file under a folder, in name order."""
    out = []
    for base, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for f in sorted(files):
            if f.lower().endswith(VIDEO_EXTS) and not f.startswith("."):
                out.append(os.path.join(base, f))
    return out


# ---------------------------------------------------------------- ffmpeg
class VigilError(Exception):
    pass


class Cancelled(Exception):
    pass


def find_ffmpeg():
    """Path of an ffmpeg that can be run, or ''."""
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.isfile(exe):
            return exe
    except Exception:
        pass
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    for p in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if os.path.isfile(p):
            return p
    return ""


NO_FFMPEG = ("ffmpeg was not found, and it is what reads the footage. The built app carries its own; "
             "from source, pip install imageio-ffmpeg or install ffmpeg (Mac: brew install ffmpeg).")


def _spawn_kw(kw=None):
    """How every child process is started. On Windows: no console window.
    Elsewhere: close_fds=False, which lets Python start the child with
    posix_spawn instead of fork. On a Mac, forking a program that has a Tk
    window makes Tk's fork handler touch CoreFoundation in the child, and
    macOS prints "The process has forked and you cannot use this
    CoreFoundation functionality safely" for every ffmpeg started. Python's
    own pipes and files are not inherited either way (they are close-on-exec)."""
    kw = dict(kw or {})
    if os.name == "nt":
        kw.setdefault("creationflags", 0x08000000)      # CREATE_NO_WINDOW
    else:
        kw.setdefault("close_fds", False)
    return kw


def _popen(args, **kw):
    return subprocess.Popen(args, **_spawn_kw(kw))


def _kill(proc):
    try:
        proc.kill()
    except Exception:
        pass


class _Feeder(threading.Thread):
    """Writes a file into ffmpeg's stdin from a byte offset. For raw footage:
    it gives progress (bytes sent), lets a clip start at any keyframe, and
    lets the keyframes be noted on the way past."""

    def __init__(self, proc, path, offset=0, indexer=None):
        super().__init__(daemon=True)
        self.proc, self.path, self.offset, self.indexer = proc, path, offset, indexer
        self.sent = 0
        self.start()

    def run(self):
        try:
            with open(self.path, "rb") as fh:
                fh.seek(self.offset)
                while True:
                    chunk = fh.read(1 << 20)
                    if not chunk:
                        break
                    if self.indexer is not None:
                        self.indexer.feed(chunk)
                    self.proc.stdin.write(chunk)
                    self.sent += len(chunk)
        except (OSError, ValueError):
            pass                                    # ffmpeg had enough, or was stopped
        finally:
            try:
                self.proc.stdin.close()
            except (OSError, ValueError):
                pass


class RawIndex:
    """Counts the frames in a raw H.264 / H.265 stream as it goes past and
    notes the byte offset where each keyframe's access unit starts."""

    def __init__(self, codec):
        self.hevc = codec == "hevc"
        self.frames = 0
        self.keyframes = []         # (frame number, byte offset)
        self._tail = b""
        self._base = 0              # file offset of self._tail[0]
        self._from = 0              # where in the next buffer to look from
        self._au = None             # offset of the first NAL since the last picture

    def feed(self, chunk):
        buf = self._tail + chunk
        base = self._base
        find = buf.find
        limit = len(buf) - 6        # a start code needs the bytes after it to be read
        nxt = self._from
        p = find(b"\x00\x00\x01", nxt)
        while 0 <= p < limit:
            off = base + p - (1 if p > 0 and buf[p - 1] == 0 else 0)
            b = buf[p + 3]
            if self.hevc:
                t = (b >> 1) & 0x3F
                vcl, first, key = t < 32, bool(buf[p + 5] & 0x80), 16 <= t <= 21
            else:
                t = b & 0x1F
                vcl, first, key = t in (1, 5), bool(buf[p + 4] & 0x80), t == 5
            if self._au is None:
                self._au = off
            if vcl:
                if first:
                    if key:
                        self.keyframes.append((self.frames, self._au))
                    self.frames += 1
                self._au = None
            nxt = p + 3
            p = find(b"\x00\x00\x01", nxt)
        # keep the end for next time: a start code not yet read, and the zero before it
        keep = min(len(buf), 7)
        cut = len(buf) - keep
        self._tail = buf[cut:]
        self._base = base + cut
        self._from = max(0, nxt - cut)
        return self

    def keyframe_before(self, frame):
        """(frame number, byte offset) of the last keyframe at or before a frame."""
        lo, hi, best = 0, len(self.keyframes) - 1, (0, 0)
        while lo <= hi:
            mid = (lo + hi) // 2
            if self.keyframes[mid][0] <= frame:
                best = self.keyframes[mid]
                lo = mid + 1
            else:
                hi = mid - 1
        return best


class Info:
    """What ffmpeg says a recording is."""

    def __init__(self, path):
        self.path = path
        self.size = 0
        self.fmt = ""
        self.codec = ""
        self.raw = False            # raw H.264/H.265: no timestamps, cannot be jumped in
        self.duration = None        # seconds, None when the file does not say
        self.width = self.height = 0
        self.audio = False
        self.error = ""


def probe(path, ffmpeg=None):
    ffmpeg = ffmpeg or find_ffmpeg()
    info = Info(path)
    try:
        info.size = os.path.getsize(path)
    except OSError as e:
        info.error = str(e)
        return info
    if not ffmpeg:
        info.error = NO_FFMPEG
        return info
    ext = os.path.splitext(path)[1].lower()
    tries = [[]]
    if ext in RAW_EXTS:             # ffmpeg's guess first, then both raw kinds spelled out
        first = "hevc" if ext in (".265", ".h265", ".hevc") else "h264"
        tries += [["-f", first], ["-f", "h264" if first == "hevc" else "hevc"]]
    text = ""
    for force in tries:
        try:
            r = subprocess.run([ffmpeg, "-hide_banner", "-nostdin"] + force + ["-i", path],
                               timeout=60, **_spawn_kw(dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                                            stderr=subprocess.PIPE)))
            text = r.stderr.decode("utf-8", "replace")
        except (OSError, subprocess.TimeoutExpired) as e:
            text = str(e)
            continue
        m = re.search(r"Stream #0:\d+.*?: Video: (\w+)[^\n]*?[ ,](\d{2,5})x(\d{2,5})", text)
        if not m:
            continue
        info.codec = m.group(1)
        info.width, info.height = int(m.group(2)), int(m.group(3))
        f = re.search(r"Input #0, ([^,\s]+)", text)
        info.fmt = force[1] if force else (f.group(1) if f else "")
        info.raw = info.fmt in ("h264", "hevc")
        d = re.search(r"Duration: (\d+):(\d\d):(\d\d(?:\.\d+)?)", text)
        if d and not info.raw:
            info.duration = int(d.group(1)) * 3600 + int(d.group(2)) * 60 + float(d.group(3))
        info.audio = bool(re.search(r"Stream #0:\d+.*?: Audio:", text))
        return info
    last = [ln.strip() for ln in text.splitlines() if ln.strip()]
    info.error = "ffmpeg could not read this as video" + (": " + last[-1][-160:] if last else "")
    return info


def _trial(ffmpeg, info, raw_fps, extra):
    """Decode the first HW_TRIAL_SECONDS the way a scan would. Returns (seconds taken, bytes out)."""
    vf = f"fps={SAMPLE_FPS},scale={GRID_W}:{GRID_H}:flags=area,format=gray"
    head = [ffmpeg, "-hide_banner", "-loglevel", "fatal"] + FAST_DECODE + extra
    tail = ["-t", str(HW_TRIAL_SECONDS), "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", vf, "-f", "rawvideo", "-"]
    t0 = time.time()
    try:
        if info.raw:
            proc = _popen(head + _input_args(info, raw_fps) + tail, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, bufsize=0)
            _Feeder(proc, info.path, 0)
        else:
            proc = _popen(head + ["-nostdin", "-i", info.path] + tail, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        got = 0
        while True:
            b = proc.stdout.read(1 << 16)
            if not b:
                break
            got += len(b)
            if time.time() - t0 > 60:
                break
        proc.stdout.close()
        _kill(proc)
        proc.wait()
        return time.time() - t0, got
    except OSError:
        return 1e9, 0


def pick_decoder(info, raw_fps, ffmpeg):
    """Extra ffmpeg input args for scanning this kind of footage: hardware
    decoding where this computer has it AND a trial on the footage itself
    shows it faster with the same pictures coming out; otherwise none.
    Returns (args, note for the log)."""
    key = (info.codec, info.width, info.height)
    if key in _hw_choice:
        return _hw_choice[key]
    choice = ([], "")
    if HWACCEL and info.size >= HW_MIN_BYTES:
        soft, n_soft = _trial(ffmpeg, info, raw_fps, [])
        hard, n_hard = _trial(ffmpeg, info, raw_fps, ["-hwaccel", HWACCEL])
        if n_soft and n_hard == n_soft and hard < soft * HW_MUST_BEAT:
            choice = (["-hwaccel", HWACCEL], f"hardware decoding ({HWACCEL}) {soft / max(hard, 0.01):.1f}x faster in a trial")
        else:
            choice = ([], f"hardware decoding ({HWACCEL}) not used: trial took {hard:.1f} s against {soft:.1f} s"
                      + ("" if n_hard == n_soft else ", and gave different output"))
        log_line(f"{os.path.basename(info.path)} ({info.codec} {info.width}x{info.height}): {choice[1]}")
    _hw_choice[key] = choice
    return choice


def _input_args(info, raw_fps):
    """ffmpeg's input half for a raw recording fed through stdin."""
    return ["-f", info.fmt, "-framerate", str(raw_fps), "-i", "pipe:0"]


# ------------------------------------------------------------------ scan
class Scan:
    """One recording after it has been looked through."""

    def __init__(self, info, opts):
        self.info = info
        self.path = info.path
        self.sensitivity = opts["sensitivity"]
        self.raw_fps = opts["raw_fps"]
        self.samples = 0
        self.frames = {}            # sample number -> tuple of active patches, or None = whole picture changed
        self.index = None           # RawIndex for raw recordings
        self.duration = info.duration
        self.error = ""
        self.events = []
        self.seen = {}              # (start, end) of an event -> what the detector saw in it
        self.decoder = ""           # a note on hardware decoding, when it was tried


class Event:
    def __init__(self, scan, start, end, peak, cells, bbox):
        self.scan = scan
        self.path = scan.path
        self.start, self.end = start, end       # seconds into the recording
        self.peak = peak                        # the moment most of the picture was moving
        self.cells = cells                      # patches moving at the peak
        self.bbox = bbox                        # where, as fractions of the picture (x0, y0, x1, y1); None = all of it
        self.boxes = [bbox] if bbox else []     # one box for each separate thing moving at the peak
        self.area = bbox                        # everywhere it moved during the event, same form
        self.seen = None                        # {"person": 0.9, "vehicle": 0.1, ...} once the detector has looked
        self.ticked = True

    @property
    def key(self):
        return (self.path, round(self.start, 2), round(self.end, 2))

    @property
    def length(self):
        return self.end - self.start

    @property
    def share(self):
        return self.cells / float(CELLS)


def _active_cells(cur, prev, thr):
    """Patches that changed by more than thr, after taking out the change in
    overall brightness (exposure drifting, a cloud)."""
    shift = (sum(cur) - sum(prev)) // CELLS
    if shift:
        hi, lo = thr + shift, shift - thr
        return [i for i, (a, b) in enumerate(zip(cur, prev)) if not lo <= a - b <= hi]
    return [i for i, (a, b) in enumerate(zip(cur, prev)) if not -thr <= a - b <= thr]


def scan(path, opts, progress=None, cancel=None, ffmpeg=None, info=None, partial=None):
    """Look through one recording. progress(fraction or None); cancel() -> True to stop.
    partial(scan so far, seconds reached) is called every few seconds, so
    what has been found can be shown while the rest is read.
    Returns a Scan with .events filled (or .error set)."""
    ffmpeg = ffmpeg or find_ffmpeg()
    info = info or probe(path, ffmpeg)
    res = Scan(info, opts)
    if info.error:
        res.error = info.error
        return res
    thr, _ = SENSITIVITY[res.sensitivity]
    vf = f"fps={SAMPLE_FPS},scale={GRID_W}:{GRID_H}:flags=area,format=gray"
    hw, res.decoder = pick_decoder(info, res.raw_fps, ffmpeg)
    head = [ffmpeg, "-hide_banner", "-loglevel", "fatal"] + FAST_DECODE + hw
    tail = ["-map", "0:v:0", "-an", "-sn", "-dn", "-vf", vf, "-f", "rawvideo", "-"]
    errlog = tempfile.TemporaryFile()
    feeder = None
    if info.raw:
        res.index = RawIndex(info.fmt)
        proc = _popen(head + _input_args(info, res.raw_fps) + tail,
                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errlog, bufsize=0)
        feeder = _Feeder(proc, path, 0, res.index)
    else:
        proc = _popen(head + ["-nostdin", "-i", path] + tail,
                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errlog, bufsize=0)
    limit = int(CELLS * GLOBAL_SHARE)
    recent = []                     # the last LAG pictures
    n = 0
    last_tick = 0.0
    last_partial = time.time()
    try:
        out = proc.stdout
        while True:
            buf = out.read(CELLS)
            while buf and len(buf) < CELLS:
                more = out.read(CELLS - len(buf))
                if not more:
                    break
                buf += more
            if len(buf) < CELLS:
                break
            if recent and buf != recent[0]:
                cells = _active_cells(buf, recent[0], thr)
                if cells:
                    res.frames[n] = None if len(cells) > limit else tuple(cells)
            recent.append(buf)
            if len(recent) > LAG:
                del recent[0]
            n += 1
            if n % 16 == 0:
                if cancel and cancel():
                    raise Cancelled()
                now = time.time()
                if progress and now - last_tick > 0.2:
                    last_tick = now
                    if feeder is not None:
                        progress(min(1.0, feeder.sent / float(info.size or 1)))
                    elif info.duration:
                        progress(min(1.0, n / (info.duration * SAMPLE_FPS)))
                    else:
                        progress(None)
                if partial and now - last_partial > 3.0:
                    res.samples = n
                    partial(res, n / float(SAMPLE_FPS))
                    last_partial = time.time()
    except Cancelled:
        _kill(proc)
        raise
    finally:
        if proc.poll() is None and (cancel and cancel()):
            _kill(proc)
        try:
            proc.stdout.close()
        except OSError:
            pass
        proc.wait()
        if feeder is not None:
            feeder.join(timeout=5)
    res.samples = n
    if n == 0 and hw and not (cancel and cancel()):
        # the hardware decoder gave nothing for the whole file: forget it and read it the ordinary way
        _hw_choice[(info.codec, info.width, info.height)] = ([], "hardware decoding gave nothing; switched off")
        errlog.close()
        return scan(path, opts, progress, cancel, ffmpeg, info, partial)
    if n == 0:
        errlog.seek(0)
        msg = errlog.read().decode("utf-8", "replace").strip().splitlines()
        res.error = "no pictures came out of this file" + (": " + msg[-1][-160:] if msg else "")
    errlog.close()
    if info.raw and res.index.frames:
        res.duration = res.index.frames / float(res.raw_fps)
    elif not res.duration:
        res.duration = n / float(SAMPLE_FPS)
    build_events(res, opts)
    return res


def busy_cells(res):
    """Patches that never stop moving in this recording (the clock, a tree),
    plus the patches touching them."""
    if res.samples < 40:
        return set()
    counts = {}
    for cells in res.frames.values():
        if cells:
            for c in cells:
                counts[c] = counts.get(c, 0) + 1
    need = max(8, res.samples * BUSY_SHARE)
    busy = {c for c, k in counts.items() if k > need}
    if not busy or len(busy) > CELLS * BUSY_MAX:
        return set()
    grown = set(busy)
    for c in busy:
        x, y = c % GRID_W, c // GRID_W
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                if 0 <= x + dx < GRID_W and 0 <= y + dy < GRID_H:
                    grown.add((y + dy) * GRID_W + x + dx)
    return grown


def blobs(cells, most=12):
    """Group moving patches that touch (or nearly touch) into separate things.
    Returns one box per thing, as fractions of the picture, biggest first."""
    left = set(cells)
    out = []
    while left:
        stack = [left.pop()]
        xs, ys = [], []
        while stack:
            c = stack.pop()
            x, y = c % GRID_W, c // GRID_W
            xs.append(x)
            ys.append(y)
            for dy in (-2, -1, 0, 1, 2):
                for dx in (-2, -1, 0, 1, 2):
                    nx, ny = x + dx, y + dy
                    if 0 <= nx < GRID_W and 0 <= ny < GRID_H:
                        n = ny * GRID_W + nx
                        if n in left:
                            left.remove(n)
                            stack.append(n)
        out.append((len(xs), (min(xs) / GRID_W, min(ys) / GRID_H, (max(xs) + 1) / GRID_W, (max(ys) + 1) / GRID_H)))
    out.sort(key=lambda b: -b[0])
    return [b for _, b in out[:most]]


def build_events(res, opts):
    """Turn the per-sample activity into events. Cheap, so the window calls it
    again when the grouping settings change - no second pass over the footage."""
    _, min_cells = SENSITIVITY[res.sensitivity]
    busy = busy_cells(res) if opts.get("ignore_busy", True) else set()
    order = sorted(res.frames)
    active = []                     # (sample, number of patches, patches or None)
    run = []
    for i in order:
        cells = res.frames[i]
        if run and i != run[-1] + 1:
            if len(run) >= GLOBAL_MIN_RUN:
                active.extend((j, CELLS, None) for j in run)
            run = []
        if cells is None:           # the whole picture changed
            run.append(i)
            continue
        if busy:
            cells = [c for c in cells if c not in busy]
        if len(cells) >= min_cells:
            active.append((i, len(cells), cells))
    if len(run) >= GLOBAL_MIN_RUN:
        active.extend((j, CELLS, None) for j in run)
    active.sort(key=lambda a: a[0])
    # movement is a run of changed pictures longer than one sudden change leaves behind
    kept, cluster = [], []
    for a in active + [None]:
        if a is not None and (not cluster or a[0] - cluster[-1][0] <= 3):
            cluster.append(a)
            continue
        if cluster and cluster[-1][0] - cluster[0][0] + 1 >= MIN_RUN:
            kept.extend(cluster)
        cluster = [a] if a is not None else []
    active = kept

    join = max(opts.get("gap", 5), opts.get("before", 3) + opts.get("after", 3)) * SAMPLE_FPS
    groups, cur = [], []
    for a in active:
        if cur and a[0] - cur[-1][0] > join:
            groups.append(cur)
            cur = []
        cur.append(a)
    if cur:
        groups.append(cur)

    events = []
    for g in groups:
        peak = max(g, key=lambda a: a[1])
        if peak[2] is None:
            bbox = None
        else:
            xs = [c % GRID_W for c in peak[2]]
            ys = [c // GRID_W for c in peak[2]]
            bbox = (min(xs) / GRID_W, min(ys) / GRID_H, (max(xs) + 1) / GRID_W, (max(ys) + 1) / GRID_H)
        end = max(g[0][0] + 1, g[-1][0] + 2 - LAG)          # the last LAG samples are only the comparison catching up
        ev = Event(res, g[0][0] / float(SAMPLE_FPS), end / float(SAMPLE_FPS),
                   peak[0] / float(SAMPLE_FPS), peak[1], bbox)
        if peak[2] is not None:
            ev.boxes = blobs(peak[2])
        if bbox is not None and all(a[2] is not None for a in g):
            xs = [c % GRID_W for a in g for c in a[2]]
            ys = [c // GRID_W for a in g for c in a[2]]
            ev.area = (min(xs) / GRID_W, min(ys) / GRID_H, (max(xs) + 1) / GRID_W, (max(ys) + 1) / GRID_H)
        else:
            ev.area = None
        ev.seen = res.seen.get(ev.key[1:])
        events.append(ev)
    res.events = events
    return events


# ---------------------------------------------------------------- export
def clip_range(ev, opts):
    start = max(0.0, ev.start - opts["before"])
    end = ev.end + opts["after"]
    if ev.scan.duration:
        end = min(end, ev.scan.duration)
    return start, max(end, start + 0.5)


def clip_name(ev, opts):
    stem = os.path.splitext(os.path.basename(ev.path))[0]
    return f"{stem} {clock(clip_range(ev, opts)[0], sep='hms')}.mp4"


def _safe_folder(path):
    stem = os.path.splitext(os.path.basename(path))[0]
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem).strip(" .")
    return stem or "recording"


def _run_ffmpeg(args, feed=None, cancel=None):
    """Run ffmpeg to the end. feed = (path, byte offset) to pipe a file in.
    Returns '' or the reason it failed."""
    errlog = tempfile.TemporaryFile()
    try:
        proc = _popen(args, stdin=subprocess.PIPE if feed else subprocess.DEVNULL,
                      stdout=subprocess.DEVNULL, stderr=errlog, bufsize=0)
    except OSError as e:
        errlog.close()
        return str(e)
    feeder = _Feeder(proc, feed[0], feed[1]) if feed else None
    while proc.poll() is None:
        if cancel and cancel():
            _kill(proc)
            proc.wait()
            errlog.close()
            raise Cancelled()
        time.sleep(0.05)
    if feeder is not None:
        feeder.join(timeout=5)
    errlog.seek(0)
    msg = errlog.read().decode("utf-8", "replace").strip()
    errlog.close()
    if proc.returncode != 0:
        lines = msg.splitlines()
        return lines[-1][-200:] if lines else f"ffmpeg stopped with code {proc.returncode}"
    return ""


def _cut_args(ffmpeg, scan_res, start, length, copy):
    """(args before the output name, feed) for cutting start..start+length."""
    info = scan_res.info
    head = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
    video = (["-c:v", "copy"] if copy else
             ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
              "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"])
    tail = ["-movflags", "+faststart"]
    if info.raw:
        fps = float(scan_res.raw_fps)
        kf_frame, offset = scan_res.index.keyframe_before(int(start * fps)) if scan_res.index else (0, 0)
        lead = max(0.0, start - kf_frame / fps)         # footage between the keyframe and the wanted start
        args = head + _input_args(info, scan_res.raw_fps)
        if copy:                                        # cannot start mid-group without re-encoding: keep the lead
            args += ["-t", f"{length + lead:.3f}"]
        else:
            args += ["-ss", f"{lead:.3f}", "-t", f"{length:.3f}"]
        return args + ["-map", "0:v:0", "-an"] + video + tail, (info.path, offset)
    if copy:
        args = head + ["-nostdin", "-ss", f"{start:.3f}", "-i", info.path, "-t", f"{length:.3f}"]
    else:
        # jump to half a minute before the clip and decode up to it: some files
        # (TS, anything with keyframes far apart) cannot be landed on exactly
        lead = min(start, PREROLL)
        args = head + ["-nostdin", "-ss", f"{start - lead:.3f}", "-i", info.path,
                       "-ss", f"{lead:.3f}", "-t", f"{length:.3f}"]
    args += ["-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn"] + video
    args += ["-c:a", "aac", "-b:a", "96k"] + (["-avoid_negative_ts", "make_zero"] if copy else []) + tail
    return args, None


def export_clip(ev, opts, out_path, ffmpeg=None, cancel=None):
    """Cut one event out of its recording. Returns '' or the reason it failed."""
    ffmpeg = ffmpeg or find_ffmpeg()
    if not ffmpeg:
        return NO_FFMPEG
    start, end = clip_range(ev, opts)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    want = end - start
    copy = bool(opts.get("copy")) and ev.scan.info.codec in COPYABLE

    def good(err):
        if err or not os.path.isfile(out_path) or os.path.getsize(out_path) <= 1024:
            return False
        got = probe(out_path, ffmpeg).duration          # a jump that landed badly gives a short clip
        return got is not None and got >= min(want * 0.6, want - 1.5)

    args, feed = _cut_args(ffmpeg, ev.scan, start, want, copy)
    err = _run_ffmpeg(args + [out_path], feed, cancel)
    ok = good(err)
    if not ok and copy:
        # the copy did not come out right: re-encode this one instead
        args, feed = _cut_args(ffmpeg, ev.scan, start, want, False)
        err = _run_ffmpeg(args + [out_path], feed, cancel)
        ok = good(err)
    if not ok and not ev.scan.info.raw:
        # a file that cannot be jumped in at all: read up to the clip instead (slow but sure)
        args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-nostdin", "-i", ev.path,
                "-ss", f"{start:.3f}", "-t", f"{want:.3f}", "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
                "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"]
        err = _run_ffmpeg(args + ["-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", out_path], None, cancel)
        ok = good(err)
    if not ok:
        try:
            os.remove(out_path)
        except OSError:
            pass
        return err or "ffmpeg wrote nothing for this clip"
    return ""


def join_clips(paths, out_path, ffmpeg=None, cancel=None):
    """One video from clips cut with the same settings. Returns '' or why not."""
    ffmpeg = ffmpeg or find_ffmpeg()
    fd, lst = tempfile.mkstemp(suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for p in paths:
                fh.write("file '" + p.replace("\\", "/").replace("'", "'\\''") + "'\n")
        return _run_ffmpeg([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-nostdin", "-f", "concat",
                            "-safe", "0", "-i", lst, "-c", "copy", "-movflags", "+faststart", out_path],
                           None, cancel)
    finally:
        try:
            os.remove(lst)
        except OSError:
            pass


def export_events(events, opts, out_root, progress=None, cancel=None, ffmpeg=None):
    """Cut every event given. progress(done, total, name). Returns (written paths, [(name, reason)])."""
    ffmpeg = ffmpeg or find_ffmpeg()
    written, failed, by_rec = [], [], {}
    for k, ev in enumerate(events):
        if cancel and cancel():
            raise Cancelled()
        name = clip_name(ev, opts)
        if progress:
            progress(k, len(events), name)
        out = os.path.join(out_root, _safe_folder(ev.path), name)
        err = export_clip(ev, opts, out, ffmpeg, cancel)
        if err:
            failed.append((name, err))
        else:
            written.append(out)
            by_rec.setdefault(ev.path, []).append(out)
    if opts.get("join"):
        for rec, clips in by_rec.items():
            if len(clips) < 2:
                continue
            out = os.path.join(out_root, _safe_folder(rec), _safe_folder(rec) + " - all motion.mp4")
            if progress:
                progress(len(events), len(events), os.path.basename(out))
            err = join_clips(clips, out, ffmpeg, cancel)
            if err:
                failed.append((os.path.basename(out), err))
            else:
                written.append(out)
    if progress:
        progress(len(events), len(events), "")
    return written, failed


def preview_png(ev, width=480, ffmpeg=None, at=None, height=None):
    """A PNG (bytes) of the recording at the event's busiest moment, fitted
    inside width x height (height left out = whatever the shape gives), or b''."""
    ffmpeg = ffmpeg or find_ffmpeg()
    if not ffmpeg:
        return b""
    t = ev.peak if at is None else at
    res = ev.scan
    head = [ffmpeg, "-hide_banner", "-loglevel", "fatal"]
    fit = f"scale={width}:{height}:force_original_aspect_ratio=decrease" if height else f"scale={width}:-2"
    tail = ["-map", "0:v:0", "-frames:v", "1", "-vf", fit, "-f", "image2pipe", "-c:v", "png", "-"]
    try:
        if res.info.raw:
            fps = float(res.raw_fps)
            kf, offset = res.index.keyframe_before(int(t * fps)) if res.index else (0, 0)
            proc = _popen(head + _input_args(res.info, res.raw_fps) + ["-ss", f"{max(0.0, t - kf / fps):.3f}"] + tail,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
            _Feeder(proc, res.path, offset)
        else:
            proc = _popen(head + ["-nostdin", "-ss", f"{t:.3f}", "-i", res.path] + tail,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        chunks = []
        while True:
            b = proc.stdout.read(1 << 16)
            if not b:
                break
            chunks.append(b)
        proc.stdout.close()
        _kill(proc)
        proc.wait()
        return b"".join(chunks)
    except OSError:
        return b""


def event_frames(ev, size, count=8, ffmpeg=None):
    """Up to `count` pictures spread through an event, cropped to where the
    movement was (never tighter than 40% of the picture) and fitted into a
    size x size square with grey bars. Returns raw BGR bytes, size*size*3 each."""
    ffmpeg = ffmpeg or find_ffmpeg()
    res, info = ev.scan, ev.scan.info
    length = max(0.5, ev.length)
    w, h = info.width or 0, info.height or 0
    crop = ""
    if ev.area and w and h:
        x0, y0, x1, y1 = ev.area
        cw, ch = max(x1 - x0 + 0.10, 0.40), max(y1 - y0 + 0.10, 0.40)
        cw, ch = min(cw, 1.0), min(ch, 1.0)
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        left = min(max(cx - cw / 2.0, 0.0), 1.0 - cw)
        top = min(max(cy - ch / 2.0, 0.0), 1.0 - ch)
        crop = f"crop={max(16, int(cw * w))}:{max(16, int(ch * h))}:{int(left * w)}:{int(top * h)},"
    rate = min(2.0, count / length)
    vf = (f"fps={rate:.4f},{crop}scale={size}:{size}:force_original_aspect_ratio=decrease,"
          f"pad={size}:{size}:0:0:color=0x727272,format=bgr24")
    head = [ffmpeg, "-hide_banner", "-loglevel", "fatal"]
    tail = ["-t", f"{length:.3f}", "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", vf,
            "-frames:v", str(count), "-f", "rawvideo", "-"]
    try:
        if info.raw:
            fps = float(res.raw_fps)
            kf, offset = res.index.keyframe_before(int(ev.start * fps)) if res.index else (0, 0)
            proc = _popen(head + _input_args(info, res.raw_fps) + ["-ss", f"{max(0.0, ev.start - kf / fps):.3f}"] + tail,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
            _Feeder(proc, res.path, offset)
        else:
            lead = min(ev.start, PREROLL)
            proc = _popen(head + ["-nostdin", "-ss", f"{ev.start - lead:.3f}", "-i", res.path, "-ss", f"{lead:.3f}"] + tail,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        chunks = []
        while True:
            b = proc.stdout.read(1 << 18)
            if not b:
                break
            chunks.append(b)
        proc.stdout.close()
        _kill(proc)
        proc.wait()
        return b"".join(chunks)
    except OSError:
        return b""


def event_stills(ev, count=6, ffmpeg=None, max_width=1920):
    """Up to `count` whole pictures spread through an event, at the recording's
    own size (brought down to max_width if wider). Returns (width, height,
    pictures), where pictures gives (seconds into the recording, raw BGR bytes)
    one at a time and stops ffmpeg as soon as no more are asked for;
    (0, 0, []) if it cannot."""
    ffmpeg = ffmpeg or find_ffmpeg()
    res, info = ev.scan, ev.scan.info
    w, h = info.width or 0, info.height or 0
    if not (ffmpeg and w >= 16 and h >= 16):
        return 0, 0, []
    if w > max_width:
        h = max(2, int(round(h * max_width / float(w) / 2.0)) * 2)
        w = max_width
    length = max(0.5, ev.length)
    rate = min(2.0, count / length)
    vf = f"fps={rate:.4f},scale={w}:{h}:flags=area,format=bgr24"
    head = [ffmpeg, "-hide_banner", "-loglevel", "fatal"]
    tail = ["-t", f"{length:.3f}", "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", vf,
            "-frames:v", str(count), "-f", "rawvideo", "-"]
    size = w * h * 3

    def pictures():
        proc = None
        try:
            if info.raw:
                fps = float(res.raw_fps)
                kf, offset = res.index.keyframe_before(int(ev.start * fps)) if res.index else (0, 0)
                proc = _popen(head + _input_args(info, res.raw_fps) + ["-ss", f"{max(0.0, ev.start - kf / fps):.3f}"] + tail,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
                _Feeder(proc, res.path, offset)
            else:
                lead = min(ev.start, PREROLL)
                proc = _popen(head + ["-nostdin", "-ss", f"{ev.start - lead:.3f}", "-i", res.path, "-ss", f"{lead:.3f}"] + tail,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
            for k in range(count):
                buf = bytearray()
                while len(buf) < size:
                    b = proc.stdout.read(size - len(buf))
                    if not b:
                        break
                    buf += b
                if len(buf) < size:
                    break
                yield ev.start + k / rate, bytes(buf)
        except OSError:
            pass
        finally:                    # also reached when the caller stops asking part way through
            if proc is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
                _kill(proc)
                proc.wait()

    return w, h, pictures()


def moving_at(ev, seconds, most=3):
    """Boxes (fractions of the picture) round the things moving at one moment
    of an event. A patch counts as moving when it differs from a second before;
    that marks where a thing is and where it was, so where it is now is taken
    from the patches that also differ a second later, when there are any."""
    res = ev.scan
    kept = getattr(res, "_busy", None)
    if kept is None or kept[0] != res.samples:
        kept = res._busy = (res.samples, busy_cells(res))
    busy = kept[1]
    i = int(round(seconds * SAMPLE_FPS))
    now = set()
    for j in (i - 1, i, i + 1):
        now.update(c for c in (res.frames.get(j) or ()) if c not in busy)
    later = set()
    for j in (i + LAG - 1, i + LAG, i + LAG + 1):
        later.update(res.frames.get(j) or ())
    both = now & later
    return blobs(both if both else now, most)


def open_path(path):
    """Show a file or folder with whatever the computer uses for it."""
    try:
        if os.name == "nt":
            os.startfile(path)                                      # noqa: only exists on Windows
        elif sys.platform == "darwin":
            _popen(["/usr/bin/open", path], stdin=subprocess.DEVNULL)
        else:
            _popen([shutil.which("xdg-open") or "xdg-open", path], stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False


# -------------------------------------------------------------- self-test
def _make_sample(ffmpeg, out, fmt_args, seconds=40, fps=10):
    """Synthetic camera: a still, slightly noisy scene with a clock (one
    square that changes every second, one every ten) and a figure crossing
    between 15 s and 22 s."""
    graph = (f"color=c=0x404040:s=320x180:r={fps}:d={seconds},noise=alls=3:allf=t,"
             "drawbox=x=8:y=6:w=120:h=14:c=black:t=fill[bg];"
             f"color=c=white:s=8x10:r={fps}[dot];color=c=0xa0a0a0:s=18x44:r={fps}[fig];"
             f"color=c=white:s=8x10:r={fps}[ten];"
             "[bg][dot]overlay=enable='lt(mod(t,2),1)':x=110:y=8:shortest=1[b];"
             "[b][ten]overlay=enable='lt(mod(t,20),10)':x=98:y=8:shortest=1[a];"
             "[a][fig]overlay=enable='between(t,15,22)':x='20+(t-15)*36':y=90:shortest=1,format=yuv420p[v]")
    r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-filter_complex", graph, "-map", "[v]",
                        "-c:v", "libx264", "-preset", "ultrafast", "-g", str(fps * 2), "-bf", "0"]
                       + fmt_args + [out],
                       **_spawn_kw(dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)))
    return r.returncode == 0 and os.path.isfile(out)


def selftest(with_gui=True):
    lines, ok = [], True

    def check(name, good, extra=""):
        nonlocal ok
        ok = ok and bool(good)
        lines.append(f"{'ok  ' if good else 'FAIL'} {name}{(' - ' + extra) if extra else ''}")

    lines.append(f"{APP_NAME} {VERSION} self-test  (Python {sys.version.split()[0]}, {sys.platform})")
    check("settings folder writable", writable(HERE), HERE)
    check("downloads folder", os.path.isdir(downloads_dir()), downloads_dir())

    # the grouping rules, on made-up activity (no ffmpeg needed)
    info = Info("x.264")
    opts = options(dict(DEFAULTS))
    res = Scan(info, opts)
    res.samples = 4000
    for i in range(1, 4000):
        res.frames[i] = (70, 71)                                # the clock: always changing
    for i in range(400, 440):
        res.frames[i] = res.frames[i] + (900, 901, 902, 964)    # someone walks through
    for i in range(2001, 2001 + LAG):
        res.frames[i] = res.frames[i] + (1500, 1501, 1502)      # one sudden change (a minute digit)
    for i in range(3000, 3000 + LAG):
        res.frames[i] = None                                    # lights switched
    ev = build_events(res, opts)
    check("grouping: clock ignored, blip and light switch dropped, one event kept",
          len(ev) == 1 and abs(ev[0].start - 100.0) < 0.01 and abs(ev[0].end - 109.25) < 0.01,
          f"{[(e.start, e.end) for e in ev]}")
    ev2 = build_events(res, dict(opts, ignore_busy=False))
    check("grouping: with the clock left in, it is all one event", len(ev2) == 1 and ev2[0].length > 900)

    two = blobs([5 * GRID_W + 5, 5 * GRID_W + 6, 6 * GRID_W + 6, 20 * GRID_W + 40, 21 * GRID_W + 41, 21 * GRID_W + 40, 20 * GRID_W + 42])
    check("boxes: two separate things get a box each, biggest first",
          len(two) == 2 and two[0] == (40 / GRID_W, 20 / GRID_H, 43 / GRID_W, 22 / GRID_H)
          and two[1] == (5 / GRID_W, 5 / GRID_H, 7 / GRID_W, 7 / GRID_H), str(two))

    idx = RawIndex("h264")
    sps, pps = b"\x00\x00\x00\x01\x67\x42\x00\x1e", b"\x00\x00\x00\x01\x68\xce\x3c\x80"
    idr, p = b"\x00\x00\x00\x01\x65\x88\x80\x40", b"\x00\x00\x01\x41\x9a\x24\x6c"
    stream = (sps + pps + idr + p * 4) * 3
    for k in range(0, len(stream), 7):                          # fed in awkward pieces
        idx.feed(stream[k:k + 7])
    idx.feed(b"\x00" * 8)
    check("raw index: frames counted and keyframes placed",
          idx.frames == 15 and [k for k, _ in idx.keyframes] == [0, 5, 10]
          and [o for _, o in idx.keyframes] == [0, len(stream) // 3, 2 * len(stream) // 3]
          and idx.keyframe_before(7) == idx.keyframes[1],
          f"{idx.frames} frames, keyframes {idx.keyframes}")

    ff = find_ffmpeg()
    if not ff:
        check("ffmpeg (skipped - none on this machine)", True)
    else:
        work = tempfile.mkdtemp(prefix="vigil-selftest-")
        try:
            for label, name, fmt_args, fps in (("raw .264", "cam raw.264", ["-f", "h264"], 10),
                                               ("mp4", "cam.mp4", [], 10)):
                src = os.path.join(work, name)
                if not _make_sample(ff, src, fmt_args):
                    check(f"{label}: sample made", False)
                    continue
                o = dict(opts, raw_fps=fps)
                res = scan(src, o, ffmpeg=ff)
                good = (not res.error and len(res.events) == 1
                        and 14.0 <= res.events[0].start <= 15.6 and 21.4 <= res.events[0].end <= 23.0)
                check(f"{label}: one event found where the figure walks (15 s to 22 s)", good,
                      res.error or f"{[(e.start, e.end) for e in res.events]}, {res.samples} samples")
                if label.startswith("raw"):
                    check("raw .264: read as raw, frames and length counted",
                          res.info.raw and res.index.frames == 400 and abs(res.duration - 40.0) < 0.01,
                          f"raw={res.info.raw} frames={res.index.frames if res.index else None}")
                if not res.events:
                    continue
                for copy in (False, True):
                    out = os.path.join(work, "out", f"{label[:3]}-{'copy' if copy else 'exact'}.mp4")
                    err = export_clip(res.events[0], dict(o, copy=copy), out, ff)
                    got = probe(out, ff) if not err else None
                    want = clip_range(res.events[0], o)
                    want = want[1] - want[0]
                    # an exact cut is the length asked for; a copy starts on the keyframe before
                    span = (want - 0.6, want + 0.6) if not copy else (want - 0.6, want + 2.6)
                    check(f"{label}: clip exported ({'copy' if copy else 're-encoded'})",
                          not err and got and got.duration and span[0] <= got.duration <= span[1],
                          err or f"{got.duration if got else None} s, wanted about {want:.1f} s")
                png = preview_png(res.events[0], 240, ff)
                check(f"{label}: preview picture", png[:8] == b"\x89PNG\r\n\x1a\n", f"{len(png)} bytes")
        finally:
            shutil.rmtree(work, ignore_errors=True)

    try:
        import vigil_people as people
        why = people.unavailable()
        if why:
            check(f"people detector (skipped - {why})", True)
        else:
            det = people.Detector()
            seen = det.look(bytes([114]) * (people.SIZE * people.SIZE * 3))
            check("people detector loads, and sees nobody in a blank picture",
                  seen.get("person", 1) < 0.2, str({k: round(v, 3) for k, v in seen.items()}))
            check(f"people detector runs on the {det.device}", True, det.device_why)
            if det.device != "processor":
                cpu = people.Detector(device="cpu")
                import numpy
                pic = numpy.random.default_rng(3).integers(0, 255, (people.SIZE, people.SIZE, 3)).astype(numpy.uint8)
                a, b = det.score(pic), cpu.score(pic)
                check(f"people detector: the {det.device} and the processor agree",
                      max(abs(a[g] - b[g]) for g in a) < 0.02, str({g: round(a[g] - b[g], 5) for g in a}))
            import numpy
            pic = numpy.zeros((270, 480, 3), numpy.uint8)
            pic[:, 240:] = 200
            small = people._fit(numpy, pic)
            big = people._fit(numpy, numpy.repeat(numpy.repeat(pic, 4, 0), 4, 1))
            cut = people._square(numpy, pic, 470, 10, 96)
            check("people detector: pictures are fitted to the model's square",
                  small.shape == big.shape == (people.SIZE, people.SIZE, 3) and int(small[100, 100, 0]) == 0
                  and int(small[100, 300, 0]) == 200 and int(big[100, 300, 0]) == 200 and int(small[400, 100, 0]) == 114
                  and cut.shape == (96, 96, 3))
    except Exception as e:
        check("people detector", False, repr(e))

    if with_gui:
        try:
            import tkinter as tk
            import theme
            import vigil_gui
            root = tk.Tk()
            root.withdraw()
            app = vigil_gui.App(root, settings=dict(DEFAULTS), autostart=False)
            for name in theme.ORDER:
                app.set_theme(name, save=False)
                root.update_idletasks()
            root.destroy()
            check("window builds in every theme", True)
        except Exception as e:                                  # no display counts as a skip, not a failure
            if "display" in str(e).lower() or "DISPLAY" in str(e):
                check("window (skipped - no display)", True)
            else:
                check("window builds in every theme", False, repr(e))

    lines.append("RESULT: OK" if ok else "RESULT: PROBLEMS FOUND")
    return ok, "\n".join(lines)


# -------------------------------------------------------------------- cli
def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if argv[0] == "selftest":
        ok, text = selftest(with_gui="--no-gui" not in argv)
        print(text)
        return 0 if ok else 1
    if argv[0] != "scan":
        print("unknown command: " + argv[0])
        return 2
    s = dict(DEFAULTS)
    files, do_export, i = [], False, 1
    while i < len(argv):
        a = argv[i]
        if a == "--sensitivity" and i + 1 < len(argv):
            s["sensitivity"] = argv[i + 1]
            i += 1
        elif a == "--fps" and i + 1 < len(argv):
            s["raw_fps"] = argv[i + 1]
            i += 1
        elif a == "--export":
            do_export = True
        elif a == "--copy":
            s["copy"] = True
        elif a == "--join":
            s["join"] = True
        elif os.path.isdir(a):
            files += find_videos(a)
        else:
            files.append(a)
        i += 1
    opts = options(s)
    ff = find_ffmpeg()
    if not ff:
        print(NO_FFMPEG)
        return 1
    every = []
    for f in files:
        t0 = time.time()
        res = scan(f, opts, ffmpeg=ff)
        if res.error:
            print(f"{f}: {res.error}")
            continue
        print(f"{f}: {clock(res.duration)} of footage, {len(res.events)} event(s), scanned in {time.time() - t0:.1f} s")
        for e in res.events:
            print(f"   {clock(e.start)}  for {e.length:.1f} s  ({e.share * 100:.1f}% of the picture)")
        every += res.events
    if do_export and every:
        root = output_dir(load_settings())
        written, failed = export_events(every, opts, root, ffmpeg=ff)
        print(f"{len(written)} file(s) written to {root}")
        for name, err in failed:
            print(f"   FAILED {name}: {err}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
