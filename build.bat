@echo off
setlocal enabledelayedexpansion
REM ============================================================
REM  F.R.I.D.A.Y. one-command build + sign pipeline
REM
REM  Usage - from the project root, or just double-click:
REM    build.bat                  build app exes + installers, sign everything
REM    build.bat --no-installers  build only the two app exes, then sign
REM    build.bat --selftest       ...and smoke-test the signed portable exe
REM
REM  Steps:
REM    1. Verify the venv and PyInstaller are available
REM    2. Build dist\friday.exe (+ dist\friday-embedded.exe when a key hook
REM       exists) via friday.spec
REM    3. Build the installer exes via build\build_installers.py
REM    4. Sign every dist\*.exe via build\sign_installers.ps1
REM       - self-signed cert reuse, per-user trust, DigiCert timestamp
REM       - non-fatal: a signing failure does not fail the build
REM    5. Optional - run the packaged self-test on the portable exe
REM
REM  NOTE: inside parenthesized if/for blocks, literal parentheses in
REM  echo text must be escaped with ^ or cmd misparses the block.
REM ============================================================

set "SKIP_INSTALLERS=0"
set "RUN_SELFTEST=0"
for %%a in (%*) do (
    if /i "%%a"=="--no-installers" set "SKIP_INSTALLERS=1"
    if /i "%%a"=="--selftest" set "RUN_SELFTEST=1"
)

cd /d "%~dp0"
echo ============================================================
echo  F.R.I.D.A.Y. build + sign
echo ============================================================

REM ---- 1. Environment checks -------------------------------------------
if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] .venv\Scripts\python.exe not found.
    echo         Create the venv and install requirements.txt first.
    exit /b 1
)
set "PY=.venv\Scripts\python.exe"
"!PY!" -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] PyInstaller is not installed in the venv.
    echo         Install it with: .venv\Scripts\python.exe -m pip install pyinstaller
    exit /b 1
)
for /f "delims=" %%v in ('""!PY!" -m PyInstaller --version 2^>nul"') do echo [1/4] PyInstaller %%v found.

REM ---- 2. App executables ----------------------------------------------
echo [2/4] Building app executables - friday.spec ...
"!PY!" -m PyInstaller friday.spec --noconfirm
if errorlevel 1 (
    echo [ERROR] App build failed - see the PyInstaller output above.
    exit /b 1
)
if not exist "dist\friday.exe" (
    echo [ERROR] dist\friday.exe was not produced.
    exit /b 1
)

REM ---- 3. Installers ----------------------------------------------------
if "!SKIP_INSTALLERS!"=="1" (
    echo [3/4] Skipping installers per --no-installers.
) else (
    echo [3/4] Building installers...
    "!PY!" build\build_installers.py
    if errorlevel 1 (
        echo [ERROR] Installer build failed.
        exit /b 1
    )
)

REM ---- 4. Signing -------------------------------------------------------
REM Signing is cosmetic for local use (it needs internet for the DigiCert
REM timestamp). A failure here must not discard an otherwise good build.
echo [4/4] Signing executables...
powershell -NoProfile -ExecutionPolicy Bypass -File "build\sign_installers.ps1"
if errorlevel 1 (
    echo [WARNING] Signing failed - the executables were still built.
    echo          See the PowerShell output above; run the build again
    echo          once online if you need a trusted signature.
)

REM ---- Optional self-test of the signed portable exe --------------------
if "!RUN_SELFTEST!"=="1" (
    echo.
    echo Running packaged self-test on the signed dist\friday.exe...
    if not exist "workspace" mkdir "workspace"
    REM The exe is built with console=False, so its stdout cannot be captured.
    REM The app therefore writes its report to workspace\selftest-exe.log itself.
    del /q "workspace\selftest-exe.log" >nul 2>&1
    powershell -NoProfile -Command "$env:FRIDAY_SELFTEST='1'; $env:FRIDAY_QUIET='1'; $p = Start-Process -FilePath 'dist\friday.exe' -Wait -PassThru; exit $p.ExitCode"
    if errorlevel 1 (
        echo [ERROR] Packaged self-test exited with an error - see friday.log
        exit /b 1
    )
    if not exist "workspace\selftest-exe.log" (
        echo [ERROR] Self-test report was not produced - see friday.log
        exit /b 1
    )
    type "workspace\selftest-exe.log"
)

echo.
echo ============================================================
echo  Build + sign complete. Outputs:
for %%f in (dist\*.exe) do echo    %%f  ^[%%~zf bytes^]
echo ============================================================
endlocal
exit /b 0
