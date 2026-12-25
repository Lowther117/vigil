@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"
set "APP=Vigil"
set "LOG=%~dp0build-win-log.txt"
set "VENV=%~dp0.venv-build"

echo ==== %APP% Windows build  %DATE% %TIME% ==== > "%LOG%"
echo.
echo  %APP% - Windows build
echo  (full log: app\build-win-log.txt)
echo.

echo [1/5] Finding or installing Python...
set "PY="
for /f "usebackq delims=" %%P in (`powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ensure_python.ps1"`) do if /i "%%~xP"==".exe" set "PY=%%P"
if not defined PY (
    echo Could not find or install Python. See app\build-win-log.txt.
    echo Could not find or install Python >> "%LOG%"
    goto :fail
)
echo       using %PY%
echo Python: %PY% >> "%LOG%"

echo [2/5] Creating build environment...
if exist "%VENV%\Scripts\python.exe" (
    "%VENV%\Scripts\python.exe" -c "import sys; sys.exit(0)" >nul 2>&1 || rmdir /s /q "%VENV%"
)
if not exist "%VENV%\Scripts\python.exe" (
    "%PY%" -m venv "%VENV%" >> "%LOG%" 2>&1 || goto :fail
)
set "VPY=%VENV%\Scripts\python.exe"
"%VPY%" -m pip install --upgrade pip --only-binary :all: >> "%LOG%" 2>&1

echo [3/5] Installing PyInstaller, ffmpeg (imageio-ffmpeg) and the people detector...
rem Every package gets a floor (oldest tested) and a ceiling at the next major
rem version, so a new major is opted into after a test build rather than found
rem by a routine rebuild.
"%VPY%" -m pip install --only-binary :all: "pyinstaller>=6.11,<7" >> "%LOG%" 2>&1 || goto :fail
"%VPY%" -m pip install --only-binary :all: "imageio-ffmpeg>=0.8,<1" >> "%LOG%" 2>&1 || goto :fail
rem People only: onnxruntime + numpy run the detector, a 20 MB file fetched once
rem into app\models and baked into the exe. All optional - without them the
rem People only box says why it is off and everything else works.
set "PEOPLE="
rem The DirectML build of onnxruntime runs the detector on any DirectX 12
rem graphics card (NVIDIA, AMD or Intel) and on the processor where there is
rem none; the app times both and keeps the quicker. Where it will not install,
rem the plain processor build is used instead.
"%VPY%" -m pip install --only-binary :all: "numpy>=1.26,<3" >> "%LOG%" 2>&1 || goto :nopeople
"%VPY%" -m pip show onnxruntime-directml >nul 2>&1 || "%VPY%" -m pip uninstall -y onnxruntime >> "%LOG%" 2>&1
"%VPY%" -m pip install --only-binary :all: "onnxruntime-directml>=1.17,<2" >> "%LOG%" 2>&1 && goto :ortok
"%VPY%" -m pip install --only-binary :all: "onnxruntime>=1.17,<2" >> "%LOG%" 2>&1 || goto :nopeople
:ortok
set "PEOPLE=--collect-all onnxruntime"
"%VPY%" vigil_people.py --fetch >> "%LOG%" 2>&1
if exist "models\yolox_tiny.onnx" (
    set "PEOPLE=--collect-all onnxruntime --add-data models\yolox_tiny.onnx;models"
) else (
    echo       ^(the people detector did not download - the app will offer to fetch it itself^)
)
goto :build
:nopeople
echo       (onnxruntime did not install - People only will be off; everything else works)
:build

echo [4/5] Building app\dist\%APP%.exe...
if exist "dist\%APP%.exe" del /q "dist\%APP%.exe"
"%VPY%" -m PyInstaller --noconfirm --clean --onefile --windowed --name "%APP%" ^
  --hidden-import vigil --hidden-import vigil_gui --hidden-import vigil_people --hidden-import theme --hidden-import scrolling ^
  --hidden-import tkinter --hidden-import tkinter.ttk --hidden-import tkinter.font ^
  --collect-all imageio_ffmpeg %PEOPLE% ^
  vigil_app.py >> "%LOG%" 2>&1 || goto :fail

echo [5/5] Self-test...
if exist "dist\vigil-selftest.txt" del /q "dist\vigil-selftest.txt"
start "selftest" /wait "dist\%APP%.exe" selftest
echo selftest exit code: %ERRORLEVEL% >> "%LOG%"
set "RC=1"
if exist "dist\vigil-selftest.txt" (
    type "dist\vigil-selftest.txt"
    type "dist\vigil-selftest.txt" >> "%LOG%"
    findstr /C:"RESULT: OK" "dist\vigil-selftest.txt" >nul && set "RC=0"
) else (
    echo ^(no selftest output written^)
)
echo.
if not "%RC%"=="0" (
    echo PROBLEMS FOUND - see above and app\build-win-log.txt
    pause
    exit /b 1
)
echo Built: app\dist\%APP%.exe   (settings and the log are written beside the exe)
echo Build OK >> "%LOG%"
pause
exit /b 0

:fail
echo.
echo BUILD FAILED. Last lines of the log:
echo ----------------------------------------
powershell -NoProfile -Command "Get-Content -LiteralPath '%LOG%' -Tail 40"
echo ----------------------------------------
pause
exit /b 1
