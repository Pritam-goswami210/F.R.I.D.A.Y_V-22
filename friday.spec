# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for F.R.I.D.A.Y. — builds windowed onefile executables.
#
# Build from the project root:
#   .venv/Scripts/python.exe -m PyInstaller friday.spec --noconfirm
#
# Produces:
#   dist/friday.exe           — portable; asks for the Gemini API key on first
#                               run (in-app setup page; the key is saved to a
#                               local .env next to the exe and remembered).
#   dist/friday-embedded.exe  — embedded; carries a precompiled Gemini key in
#                               build/rthook_embedded.py (kept out of git),
#                               no setup page on boot. Optional: skipped when
#                               that file is absent.
#
# The portable build never compiles a key into the binary; it reads the key at
# runtime from the .env it creates during setup.

from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH)
BUILD_DIR = ROOT / "build"
BUILD_DIR.mkdir(exist_ok=True)

# ---------------------------------------------------------------
# Runtime hooks for the two variants:
#   portable — mark this build as portable (setup page on boot) and make sure
#              no ambient key leaks into the packaged app.
#   embedded — inject the precompiled key from build/rthook_embedded.py into
#              the frozen process environment at boot.
# ---------------------------------------------------------------
hook_portable = BUILD_DIR / "rthook_portable.py"
hook_portable.write_text(
    "import os\n"
    "os.environ['FRIDAY_PORTABLE'] = '1'\n"
    "os.environ.pop('GEMINI_API_KEY', None)\n",
    encoding="utf-8",
)

hook_embedded = BUILD_DIR / "rthook_embedded.py"
# The embedded-key variant is optional: without that file we still produce the
# portable friday.exe (which asks for a key on first run) instead of failing.
BUILD_EMBEDDED = hook_embedded.exists()
if not BUILD_EMBEDDED:
    print(
        "[friday.spec] build/rthook_embedded.py not found - skipping the "
        "embedded-key executable. dist/friday.exe will still be built."
    )

# ---------------------------------------------------------------
# Data files and hidden imports
# ---------------------------------------------------------------
datas = [
    (str(ROOT / "templates"), "templates"),
    (str(ROOT / "static"), "static"),
    (str(ROOT / "icon.ico"), "."),
]

# Neural engine web build (served at /neural by the BRAIN button). Built with
# `cd neural-network && npm install && npm run build`; skipped gracefully when
# the dist folder has not been compiled yet.
neural_dist = ROOT / "neural-network" / "dist"
if neural_dist.is_dir():
    datas += [(str(p), str(p.relative_to(ROOT).parent)) for p in neural_dist.rglob("*") if p.is_file()]
datas += collect_data_files("google_genai")
datas += collect_data_files("pydantic")

hiddenimports = []
hiddenimports += collect_submodules("google.genai")
hiddenimports += collect_submodules("pydantic")
hiddenimports += [
    "pycaw.pycaw",
    "comtypes",
    "psutil",
    "pyautogui",
    "pygetwindow",
    "webview",
    "PIL",
    "pynvml",
]

analysis = Analysis(
    [str(ROOT / "app.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[str(hook_portable)],
    excludes=["tkinter", "matplotlib", "numpy"],
    noarchive=False,
    optimize=1,
)

pyz = PYZ(analysis.pure)

# Portable exe: setup page on first run.
EXE(
    pyz,
    analysis.scripts,
    analysis.binaries,
    analysis.datas,
    [],
    name="friday",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,  # no terminal window
    icon=str(ROOT / "icon.ico"),
    uac_admin=True,  # requireAdministrator manifest: the app runs elevated
)

if BUILD_EMBEDDED:
    # Embedded-key exe: fresh Analysis so the portable hook never runs.
    analysis_embedded = Analysis(
        [str(ROOT / "app.py")],
        pathex=[str(ROOT)],
        binaries=[],
        datas=datas,
        hiddenimports=hiddenimports,
        hookspath=[],
        hooksconfig={},
        runtime_hooks=[str(hook_embedded)],
        excludes=["tkinter", "matplotlib", "numpy"],
        noarchive=False,
        optimize=1,
    )
    pyz_embedded = PYZ(analysis_embedded.pure)

    EXE(
        pyz_embedded,
        analysis_embedded.scripts,
        analysis_embedded.binaries,
        analysis_embedded.datas,
        [],
        name="friday-embedded",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=True,
        upx_exclude=[],
        runtime_tmpdir=None,
        console=False,  # no terminal window
        icon=str(ROOT / "icon.ico"),
        uac_admin=True,  # requireAdministrator manifest: the app runs elevated
    )
