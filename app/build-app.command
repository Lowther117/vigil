#!/bin/bash
# build-app.command - build dist/Vigil.app on macOS.  Double-click it.
# Installs whatever is missing itself (Homebrew, a bundle-able Python with Tk 8.6+).
# Full log: build-mac-log.txt beside this file.

cd "$(dirname "$0")" || exit 1
chmod +x build-app.command run.command 2>/dev/null
xattr -d com.apple.quarantine build-app.command run.command 2>/dev/null
APP="Vigil"
LOG="$PWD/build-mac-log.txt"
VENV="$PWD/.venv-build-mac"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
export HOMEBREW_NO_AUTO_UPDATE=1
: > "$LOG"
exec > >(tee -a "$LOG") 2>&1

echo "==== $APP macOS build  $(date) ===="

ensure_brew() {
    if command -v brew >/dev/null 2>&1; then return 0; fi
    echo "Homebrew not found - installing it (you will be asked for your password once)..."
    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)" < /dev/tty
    export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
    command -v brew >/dev/null 2>&1
}

brew_install() {
    ensure_brew || { echo "Homebrew unavailable - cannot install $*"; return 1; }
    echo "brew install $* ..."
    brew install "$@" < /dev/null
}

# A Python that can be bundled: NOT Apple's /usr/bin/python3 (Tk 8.5 - the app
# builds but never opens), 3.9+ with tkinter.TkVersion >= 8.6. Resolved with
# readlink, never by running "python3" (a fresh Mac pops the Xcode CLT installer).
pick_python() {
    local cands=()
    if [ -n "$VIGIL_BUILD_PYTHON" ]; then cands+=("$VIGIL_BUILD_PYTHON"); fi
    for v in 3.13 3.12 3.11 3.10 3.14 3.9; do
        cands+=("/opt/homebrew/opt/python@$v/bin/python$v" "/usr/local/opt/python@$v/bin/python$v"
                "/Library/Frameworks/Python.framework/Versions/$v/bin/python$v")
    done
    cands+=("/opt/homebrew/bin/python3" "/usr/local/bin/python3")
    for c in "${cands[@]}"; do
        [ -x "$c" ] || continue
        local real
        real="$(readlink -f "$c" 2>/dev/null || echo "$c")"
        case "$real" in /usr/bin/*|/System/*|/Library/Developer/CommandLineTools/*|/Applications/Xcode.app/*) continue;; esac
        local out
        out="$("$c" -c 'import sys, tkinter; print(sys.version_info[0], sys.version_info[1], tkinter.TkVersion)' 2>/dev/null)" || continue
        set -- $out
        if [ "$1" -eq 3 ] && [ "$2" -ge 9 ] && awk "BEGIN{exit !($3 >= 8.6)}"; then
            echo "$c"; return 0
        fi
    done
    return 1
}

echo "[1/6] Finding a bundle-able Python..."
PY="$(pick_python)"
if [ -z "$PY" ]; then
    echo "      none found - installing python + python-tk via Homebrew..."
    brew_install python python-tk
    PY="$(pick_python)"
fi
if [ -z "$PY" ]; then
    echo "PROBLEMS FOUND: no Python with Tk 8.6+ could be found or installed. See $LOG"
    read -r -p "Press Enter to close." < /dev/tty
    exit 1
fi
echo "      using $PY ($("$PY" -c 'import sys,tkinter;print(sys.version.split()[0],"Tk",tkinter.TkVersion)'))"

echo "[2/6] Creating build environment..."
if [ -x "$VENV/bin/python" ] && ! "$VENV/bin/python" -c 'import sys' >/dev/null 2>&1; then rm -rf "$VENV"; fi
[ -x "$VENV/bin/python" ] || "$PY" -m venv "$VENV" || exit 1
VPY="$VENV/bin/python"
"$VPY" -m pip install --upgrade pip --only-binary :all: >/dev/null 2>&1

echo "[3/6] Installing PyInstaller, ffmpeg (imageio-ffmpeg) and the people detector..."
# Every package gets a floor (oldest tested) and a ceiling at the next major
# version, so a new major is opted into after a test build rather than found
# by a routine rebuild.
"$VPY" -m pip install --only-binary :all: "imageio-ffmpeg>=0.8,<1" || {
    echo "PROBLEMS FOUND: imageio-ffmpeg (the ffmpeg Vigil reads footage with) did not install (see $LOG)"
    read -r -p "Press Enter to close." < /dev/tty; exit 1; }
"$VPY" -m pip install --only-binary :all: "pyinstaller>=6.11,<7" || {
    echo "PROBLEMS FOUND: PyInstaller install failed (see $LOG)"; read -r -p "Press Enter to close." < /dev/tty; exit 1; }
# People only: onnxruntime + numpy run the detector, a 20 MB file fetched once
# into app/models and baked into the app. All optional - without them the
# People only box says why it is off and everything else works.
PEOPLE=""
if "$VPY" -m pip install --only-binary :all: "numpy>=1.26,<3" "onnxruntime>=1.17,<2"; then
    if [ ! -s "models/yolox_tiny.onnx" ]; then
        echo "      fetching the people detector (20 MB, once)..."
        mkdir -p models
        curl -fL --retry 2 -o models/yolox_tiny.onnx.part "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_tiny.onnx" \
            && mv models/yolox_tiny.onnx.part models/yolox_tiny.onnx || rm -f models/yolox_tiny.onnx.part
    fi
    PEOPLE="--collect-all onnxruntime"
    if [ -s "models/yolox_tiny.onnx" ]; then
        PEOPLE="$PEOPLE --add-data models/yolox_tiny.onnx:models"
    else
        echo "      (the people detector did not download - the app will offer to fetch it itself)"
    fi
else
    echo "      (onnxruntime did not install - People only will be off; everything else works)"
fi

echo "[4/6] Building app/dist/$APP.app..."
rm -rf "dist/$APP.app" "dist/$APP"
"$VPY" -m PyInstaller --noconfirm --clean --windowed --name "$APP" \
    --hidden-import vigil --hidden-import vigil_gui --hidden-import vigil_people --hidden-import theme --hidden-import scrolling \
    --hidden-import tkinter --hidden-import tkinter.ttk --hidden-import tkinter.font \
    --collect-all imageio_ffmpeg $PEOPLE \
    --osx-bundle-identifier uk.lowther.vigil \
    vigil_app.py || {
    echo "PROBLEMS FOUND: PyInstaller failed (see $LOG)"; read -r -p "Press Enter to close." < /dev/tty; exit 1; }

echo "[5/6] Clearing quarantine + ad-hoc signing (needed on Apple silicon)..."
xattr -cr "dist/$APP.app" 2>/dev/null
codesign --force --deep --sign - "dist/$APP.app" 2>&1 | grep -v "replacing existing signature" || true

echo "[6/6] Self-test..."
rm -f "dist/vigil-selftest.txt"
"dist/$APP.app/Contents/MacOS/$APP" selftest
echo "selftest exit code: $?"
RC=1
if [ -f "dist/vigil-selftest.txt" ]; then
    cat "dist/vigil-selftest.txt"
    grep -q "RESULT: OK" "dist/vigil-selftest.txt" && RC=0
else
    echo "(no selftest output written)"
fi
echo
if [ "$RC" -ne 0 ]; then
    echo "PROBLEMS FOUND - see above and $LOG"
    read -r -p "Press Enter to close." < /dev/tty
    exit 1
fi
echo "Built: app/dist/$APP.app   (settings and the log are written in the folder next to the .app)"
read -r -p "Done. Press Enter to close." < /dev/tty
