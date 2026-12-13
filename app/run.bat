@echo off
setlocal EnableExtensions
cd /d "%~dp0"
rem run.bat - run Vigil from source on Windows. Double-click it.
rem First run finds (or installs) Python, makes .venv-win and installs
rem imageio-ffmpeg (the ffmpeg that reads the footage) and, for People only,
rem onnxruntime + numpy and the detector file (20 MB, fetched once).
set "VENV=%~dp0.venv-win"

if exist "%VENV%\Scripts\pythonw.exe" goto :run

echo First run - setting up (finds/installs Python, creates .venv-win, installs ffmpeg)...
set "PY="
for /f "usebackq delims=" %%P in (`powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ensure_python.ps1"`) do if /i "%%~xP"==".exe" set "PY=%%P"
if not defined PY (
    echo Could not find or install Python.
    pause
    exit /b 1
)
"%PY%" -m venv "%VENV%" || (pause & exit /b 1)
"%VENV%\Scripts\python.exe" -m pip install --upgrade pip --only-binary :all: >nul 2>&1
"%VENV%\Scripts\python.exe" -m pip install --only-binary :all: "imageio-ffmpeg>=0.8,<1" || echo (imageio-ffmpeg did not install - Vigil will look for an ffmpeg already on this PC)
rem onnxruntime's DirectML build uses a graphics card where there is one; the plain build where it will not install
"%VENV%\Scripts\python.exe" -m pip install --only-binary :all: "numpy>=1.26,<3" || echo (numpy did not install - People only will be off; everything else works)
"%VENV%\Scripts\python.exe" -m pip show onnxruntime-directml >nul 2>&1 || "%VENV%\Scripts\python.exe" -m pip uninstall -y onnxruntime >nul 2>&1
"%VENV%\Scripts\python.exe" -m pip install --only-binary :all: "onnxruntime-directml>=1.17,<2" || "%VENV%\Scripts\python.exe" -m pip install --only-binary :all: "onnxruntime>=1.17,<2" || echo (onnxruntime did not install - People only will be off; everything else works)
"%VENV%\Scripts\python.exe" "%~dp0vigil_people.py" --fetch || echo (could not fetch the people detector - the app offers again when People only is ticked)

:run
start "" "%VENV%\Scripts\pythonw.exe" "%~dp0vigil_app.py" %*
exit /b 0
