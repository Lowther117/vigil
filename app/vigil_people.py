"""vigil_people.py - says what is in an event: a person, a vehicle, an animal.

Optional. Vigil finds movement without it; with it, "People only" can hide
the events that have no person in them.

The detector is YOLOX-Tiny (Megvii, Apache-2.0), a 20 MB ONNX file trained on
the COCO pictures, run on the computer's own processor through onnxruntime.
Nothing is uploaded. It needs the onnxruntime and numpy packages and the
model file; the build scripts and launchers fetch all three, and the app
offers to fetch the model if it is missing.

How an event is judged: up to eight pictures are taken through the event,
each cropped to the part of the picture where the movement was, so a small
figure in a wide view fills more of what the detector sees and a parked car
elsewhere in view does not count. The event has a person in it if any one
picture scores a person at PERSON_SCORE or more.

    python vigil_people.py --fetch      download the model into ./models
    python vigil_people.py --check      say whether detection can run here
"""

import hashlib
import os
import sys

import vigil as core

SIZE = 416                                  # the square the model takes
MODEL_FILE = "yolox_tiny.onnx"
MODEL_URL = "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_tiny.onnx"
MODEL_SHA256 = "427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7"
MODEL_BYTES = 20219662
PERSON_SCORE = 0.50
OTHER_SCORE = 0.45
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


class Detector:
    def __init__(self, path=None):
        import numpy
        import onnxruntime
        self.np = numpy
        path = path or model_path()
        if not path:
            raise core.VigilError("the detector file has not been downloaded")
        so = onnxruntime.SessionOptions()
        so.log_severity_level = 3
        self.session = onnxruntime.InferenceSession(path, sess_options=so, providers=["CPUExecutionProvider"])
        self.input = self.session.get_inputs()[0].name

    def look(self, raw):
        """Raw BGR pictures (SIZE x SIZE each, end to end) -> the best score for each group over all of them."""
        np = self.np
        best = {g: 0.0 for g in GROUPS}
        n = len(raw) // (SIZE * SIZE * 3)
        if not n:
            return best
        frames = np.frombuffer(raw, np.uint8, count=n * SIZE * SIZE * 3).reshape(n, SIZE, SIZE, 3)
        for k in range(n):
            x = frames[k].transpose(2, 0, 1)[None].astype(np.float32)
            out = self.session.run(None, {self.input: x})[0][0]
            scores = out[:, 4:5] * out[:, 5:]
            for g, classes in GROUPS.items():
                best[g] = max(best[g], float(scores[:, list(classes)].max()))
        return best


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
        ev.seen = detector.look(core.event_frames(ev, SIZE, 8, ffmpeg))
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
