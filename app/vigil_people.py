"""vigil_people.py - says what is in an event: a person, a vehicle, an animal.

Optional. Vigil finds movement without it; with it, "People only" can hide
the events that have no person in them.

The detector is YOLOX-Tiny (Megvii, Apache-2.0), a 20 MB ONNX file trained on
the COCO pictures, run on this computer through onnxruntime: on the graphics
processor where one is there and proves quicker (Core ML on a Mac, DirectML
on Windows, CUDA where that build is installed), otherwise on the processor.
Nothing is uploaded. It needs the onnxruntime and numpy packages and the
model file; the build scripts and launchers fetch all three, and the app
offers to fetch the model if it is missing.

How an event is judged: up to twelve whole pictures are taken through the
event. Each is looked at cropped to the part of the picture where the event
moved, and again cropped close round each thing moving at that moment, so a
small figure in a wide view is big enough for the detector to make out and a
parked car elsewhere in view does not count. The event has a person in it if
any one look scores a person at PERSON_SCORE or more.

    python vigil_people.py --fetch      download the model into ./models
    python vigil_people.py --check      say whether detection can run here
"""

import hashlib
import os
import sys
import time

import vigil as core

SIZE = 416                                  # the square the model takes
MODEL_FILE = "yolox_tiny.onnx"
MODEL_URL = "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_tiny.onnx"
MODEL_SHA256 = "427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7"
MODEL_BYTES = 20219662
PERSON_SCORE = 0.50
OTHER_SCORE = 0.45
SURE = 0.70                                 # a person this certain ends the look at an event early
STILLS = 12                                 # whole pictures taken through an event
BLOBS = 3                                   # moving things looked at closely in each picture
CLOSE = 1.6                                 # the close crop is this many times the moving thing's size...
CLOSE_MIN = 0.12                            # ...and never smaller than this share of the picture's height
MODE = "area+blob"
# COCO class numbers
GROUPS = {"person": (0,), "vehicle": (1, 2, 3, 5, 6, 7), "animal": tuple(range(14, 24))}


def packages_missing():
    """'' when onnxruntime and numpy can be loaded, else what is missing."""
    try:
        import numpy  # noqa: F401
        import onnxruntime  # noqa: F401
        return ""
    except Exception as e:
        return f"the detector's packages are not installed ({e})"


def _model_dirs():
    dirs = []
    base = getattr(sys, "_MEIPASS", None)
    if base:
        dirs.append(os.path.join(base, "models"))
    dirs.append(os.path.join(os.path.dirname(os.path.realpath(__file__)), "models"))
    dirs.append(os.path.join(core.HERE, "models"))
    dirs.append(os.path.join(core._user_data_dir(), "models"))
    return dirs


def model_path():
    """Where the model file is, or ''."""
    for d in _model_dirs():
        p = os.path.join(d, MODEL_FILE)
        if os.path.isfile(p) and os.path.getsize(p) == MODEL_BYTES:
            return p
    return ""


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_model(dest_dir=None, progress=None):
    """Download the model (20 MB, once) and check it is the file expected.
    Returns its path; raises VigilError with the reason if it cannot."""
    import urllib.request
    dest_dir = dest_dir or os.path.join(core._user_data_dir(), "models")
    if not core.writable(dest_dir):
        dest_dir = os.path.join(core.HERE, "models")
    os.makedirs(dest_dir, exist_ok=True)
    out = os.path.join(dest_dir, MODEL_FILE)
    tmp = out + ".part"
    try:
        ctx = None
        try:
            import ssl
            import certifi
            ctx = ssl.create_default_context(cafile=certifi.where())
        except Exception:
            ctx = None
        req = urllib.request.Request(MODEL_URL, headers={"User-Agent": "Vigil"})
        with urllib.request.urlopen(req, timeout=60, context=ctx) as r, open(tmp, "wb") as fh:
            done = 0
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                if progress:
                    progress(min(1.0, done / float(MODEL_BYTES)))
        if _sha256(tmp) != MODEL_SHA256:
            raise core.VigilError("the detector file that came down is not the one expected; it was not kept")
        os.replace(tmp, out)
        return out
    except core.VigilError:
        raise
    except Exception as e:
        raise core.VigilError(f"the detector could not be downloaded ({e})")
    finally:
        try:
            if os.path.isfile(tmp):
                os.remove(tmp)
        except OSError:
            pass


def unavailable():
    """'' when people detection can run now, else the reason in plain words."""
    return packages_missing() or ("" if model_path() else "the detector file has not been downloaded")


# Graphics back ends worth trying, best first, when this onnxruntime has them.
# Core ML is told to use the graphics processor: on an M1 it ran the detector
# three times as fast as the processor and gave the same scores, and it is
# ready sooner than with the Neural Engine also allowed.
ACCEL = (("CoreMLExecutionProvider", {"MLComputeUnits": "CPUAndGPU", "ModelFormat": "MLProgram"}, "graphics processor (Core ML)"),
         ("CUDAExecutionProvider", {}, "graphics processor (CUDA)"),
         ("DmlExecutionProvider", {}, "graphics processor (DirectML)"))
GAIN = 0.85                                 # a back end must take under this share of the processor's time


def _session(ort, path, accel=None):
    so = ort.SessionOptions()
    so.log_severity_level = 3
    if accel is None:
        return ort.InferenceSession(path, sess_options=so, providers=["CPUExecutionProvider"])
    name, opts, _label = accel
    if name == "DmlExecutionProvider":      # DirectML cannot run with these on
        so.enable_mem_pattern = False
        so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    return ort.InferenceSession(path, sess_options=so, providers=[(name, opts), "CPUExecutionProvider"])


def _timed(session, x, runs=4):
    name = session.get_inputs()[0].name
    out = session.run(None, {name: x})[0]   # the first run sets things up and is not counted
    t = time.perf_counter()
    for _ in range(runs):
        session.run(None, {name: x})
    return out, (time.perf_counter() - t) / runs


def choose_session(ort, np, path, want=None):
    """(session, label, why): the processor, or a graphics back end that is
    in this build, loads, gives the processor's answers and is clearly quicker.
    Every failure falls back to the processor, which always works.
    want: "cpu" to skip the trial (also VIGIL_DEVICE=cpu)."""
    cpu = _session(ort, path)
    want = (want or os.environ.get("VIGIL_DEVICE") or "").lower()
    have = set(ort.get_available_providers())
    tries = [a for a in ACCEL if a[0] in have]
    if want == "cpu" or not tries:
        return cpu, "processor", "asked for" if want == "cpu" else "no graphics back end in this build"
    x = np.random.default_rng(7).integers(0, 255, (1, 3, SIZE, SIZE)).astype(np.float32)
    ref, cpu_s = _timed(cpu, x)
    why = []
    for accel in tries:
        label = accel[2]
        try:
            s = _session(ort, path, accel)
            if s.get_providers()[0] != accel[0]:
                why.append(f"{label} would not load")
                continue
            got, s_s = _timed(s, x)
            if got.shape != ref.shape or float(abs(got[:, :, 4:] - ref[:, :, 4:]).max()) > 0.02:
                why.append(f"{label} gave different answers")
                continue
            if s_s >= GAIN * cpu_s:
                why.append(f"{label} not quicker ({s_s * 1000:.0f} ms against {cpu_s * 1000:.0f} ms a picture)")
                continue
            return s, label, f"{s_s * 1000:.0f} ms against {cpu_s * 1000:.0f} ms a picture on the processor"
        except Exception as e:              # a back end that is listed but cannot run here
            why.append(f"{label} failed ({e.__class__.__name__})")
    return cpu, "processor", "; ".join(why)


class Detector:
    def __init__(self, path=None, device=None):
        import numpy
        import onnxruntime
        self.np = numpy
        path = path or model_path()
        if not path:
            raise core.VigilError("the detector file has not been downloaded")
        self.session, self.device, self.device_why = choose_session(onnxruntime, numpy, path, device)
        self.input = self.session.get_inputs()[0].name
        try:
            core.log_line(f"people detector runs on the {self.device} ({self.device_why})")
        except Exception:                   # the log is a nicety
            pass

    def score(self, picture):
        """One SIZE x SIZE BGR picture (numpy, uint8) -> the best score for each group."""
        np = self.np
        x = picture.transpose(2, 0, 1)[None].astype(np.float32)
        out = self.session.run(None, {self.input: x})[0][0]
        scores = out[:, 4:5] * out[:, 5:]
        return {g: float(scores[:, list(classes)].max()) for g, classes in GROUPS.items()}

    def look(self, raw):
        """Raw BGR pictures (SIZE x SIZE each, end to end) -> the best score for each group over all of them."""
        np = self.np
        best = {g: 0.0 for g in GROUPS}
        n = len(raw) // (SIZE * SIZE * 3)
        if not n:
            return best
        frames = np.frombuffer(raw, np.uint8, count=n * SIZE * SIZE * 3).reshape(n, SIZE, SIZE, 3)
        for k in range(n):
            for g, v in self.score(frames[k]).items():
                best[g] = max(best[g], v)
        return best

    def look_event(self, ev, ffmpeg=None, mode=None):
        """Judge one event from whole pictures taken through it. Each picture is
        looked at once cropped to everywhere the event moved, and once more for
        each thing moving at that moment, cropped close round it: a figure 30
        pixels tall in a wide view is then big enough for the detector to make
        out. Stops early once a person is certain."""
        np = self.np
        mode = mode or MODE
        best = {g: 0.0 for g in GROUPS}
        w, h, stills = core.event_stills(ev, STILLS, ffmpeg)
        if not w:
            return self.look(core.event_frames(ev, SIZE, 8, ffmpeg))
        stills = iter(stills)
        for when, raw in stills:
            img = np.frombuffer(raw, np.uint8).reshape(h, w, 3)
            views = []
            if "area" in mode:
                views.append(_area_view(np, img, ev.area))
            if "blob" in mode:
                for x0, y0, x1, y1 in core.moving_at(ev, when, BLOBS):
                    side = max(CLOSE * max((x1 - x0) * w, (y1 - y0) * h), CLOSE_MIN * h, 64)
                    views.append(_square(np, img, (x0 + x1) / 2.0 * w, (y0 + y1) / 2.0 * h, side))
            for v in views:
                for g, s in self.score(_fit(np, v)).items():
                    best[g] = max(best[g], s)
            if best["person"] >= SURE:
                break
        if hasattr(stills, "close"):
            stills.close()
        return best


def _square(np, img, cx, cy, side):
    h, w = img.shape[:2]
    side = int(min(side, h, w))
    x = int(min(max(cx - side / 2.0, 0), w - side))
    y = int(min(max(cy - side / 2.0, 0), h - side))
    return img[y:y + side, x:x + side]


def _area_view(np, img, area):
    """The part of the picture the event moved in, never tighter than 40% of it."""
    if not area:
        return img
    h, w = img.shape[:2]
    x0, y0, x1, y1 = area
    cw, ch = min(max(x1 - x0 + 0.10, 0.40), 1.0), min(max(y1 - y0 + 0.10, 0.40), 1.0)
    left = min(max((x0 + x1) / 2.0 - cw / 2.0, 0.0), 1.0 - cw)
    top = min(max((y0 + y1) / 2.0 - ch / 2.0, 0.0), 1.0 - ch)
    return img[int(top * h):int(top * h) + max(16, int(ch * h)), int(left * w):int(left * w) + max(16, int(cw * w))]


def _fit(np, img):
    """Fit a picture into the SIZE x SIZE square the model takes, grey below and
    to the right. Shrinking averages whole blocks first; the rest is bilinear."""
    h, w = img.shape[:2]
    k = max(1, int(max(h, w) / float(SIZE)))
    if k > 1:
        hh, ww = h // k * k, w // k * k
        img = img[:hh, :ww].reshape(hh // k, k, ww // k, k, 3).mean(axis=(1, 3))
        h, w = img.shape[:2]
    r = min(SIZE / float(h), SIZE / float(w))
    nh, nw = max(1, min(SIZE, int(round(h * r)))), max(1, min(SIZE, int(round(w * r))))
    out = np.full((SIZE, SIZE, 3), 114, np.uint8)
    if (nh, nw) == (h, w):
        out[:nh, :nw] = img
        return out
    ys = np.clip((np.arange(nh) + 0.5) / r - 0.5, 0, h - 1)
    xs = np.clip((np.arange(nw) + 0.5) / r - 0.5, 0, w - 1)
    y0, x0 = np.floor(ys).astype(int), np.floor(xs).astype(int)
    y1, x1 = np.minimum(y0 + 1, h - 1), np.minimum(x0 + 1, w - 1)
    fy, fx = (ys - y0)[:, None, None], (xs - x0)[None, :, None]
    f = img.astype(np.float32)
    top = f[y0][:, x0] * (1 - fx) + f[y0][:, x1] * fx
    bot = f[y1][:, x0] * (1 - fx) + f[y1][:, x1] * fx
    out[:nh, :nw] = (top * (1 - fy) + bot * fy + 0.5).astype(np.uint8)
    return out


def label(seen):
    """What to call an event from what was seen in it."""
    if seen is None:
        return ""
    names = [g for g in ("person", "vehicle", "animal")
             if seen.get(g, 0) >= (PERSON_SCORE if g == "person" else OTHER_SCORE)]
    return " + ".join(names) if names else "nothing known"


def has_person(ev):
    """False only when the detector looked and saw no person."""
    return ev.seen is None or ev.seen.get("person", 0) >= PERSON_SCORE


def classify(events, detector, ffmpeg=None, progress=None, cancel=None):
    """Look at every event not yet looked at. progress(done, total)."""
    todo = [e for e in events if e.seen is None]
    for k, ev in enumerate(todo):
        if cancel and cancel():
            raise core.Cancelled()
        if progress:
            progress(k, len(todo))
        ev.seen = detector.look_event(ev, ffmpeg)
        ev.scan.seen[ev.key[1:]] = ev.seen
    if progress and todo:
        progress(len(todo), len(todo))
    return len(todo)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--fetch" in argv:
        here = os.path.join(os.path.dirname(os.path.realpath(__file__)), "models")
        if model_path():
            print("detector already here: " + model_path())
            return 0
        try:
            print("detector saved: " + fetch_model(here))
            return 0
        except core.VigilError as e:
            print(str(e))
            return 1
    why = unavailable()
    print("people detection: " + ("ready (" + model_path() + ")" if not why else "off - " + why))
    return 0 if not why else 1


if __name__ == "__main__":
    sys.exit(main())
