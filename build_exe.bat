taskkill /F /IM SteamAutoLister.exe >nul 2>nul
@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ==========================================================
echo   Steam AutoLister - one-click Windows build pipeline
echo   Project: %cd%
echo ==========================================================
echo.

REM build_exe.py itself locates a tkinter-capable interpreter,
REM runs the headless self-test, then calls PyInstaller.
python build_exe.py %*
if errorlevel 1 (
    echo [*] "python" 不可用或执行失败，尝试 py launcher...
    py build_exe.py %*
)

if errorlevel 1 (
    echo.
    echo [!] 构建失败。请确认已安装官方 CPython 3.8+（含 tcl/tk），
    echo     或手工执行:  python build_exe.py --python C:\path\to\python.exe
    echo.
)

REM Pause only when the script was double-clicked (not run from a terminal).
echo %cmdcmdline% | find /i "%~nx0" >nul
if not errorlevel 1 pause
