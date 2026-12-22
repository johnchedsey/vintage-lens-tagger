# PyInstaller build definition for Vintage Lens Tagger.
# Build with:  .\build.ps1   (or: pyinstaller --noconfirm vintage_lens_tagger.spec)
# Produces a folder build in dist\Vintage Lens Tagger\ (fast start-up, which
# matters when launching from the Explorer right-click menu).

import re
from pathlib import Path

from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo,
    VarStruct, VSVersionInfo,
)

APP_NAME = "Vintage Lens Tagger"

# Read the version from lens_tagger.py (the single source of truth) without
# importing it, since that would need tkinter. lens_core.py and
# google_sheets.py are picked up automatically as imports of lens_tagger.py.
VERSION = re.search(
    r'^__version__\s*=\s*"([^"]+)"',
    Path("lens_tagger.py").read_text(encoding="utf-8"),
    re.MULTILINE,
).group(1)
_nums = tuple(int(n) for n in re.findall(r"\d+", VERSION)[:4])
_nums += (0,) * (4 - len(_nums))

version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=_nums, prodvers=_nums),
    kids=[
        StringFileInfo([StringTable("040904B0", [
            StringStruct("ProductName", APP_NAME),
            StringStruct("FileDescription", APP_NAME),
            StringStruct("FileVersion", VERSION),
            StringStruct("ProductVersion", VERSION),
            StringStruct("InternalName", "VintageLensTagger"),
            StringStruct("OriginalFilename", f"{APP_NAME}.exe"),
        ])]),
        VarFileInfo([VarStruct("Translation", [0x0409, 1200])]),
    ],
)

# Google sign-in for the Google Sheets lens list needs an OAuth client file
# from Google Cloud Console (see README). It isn't in the repo, so it's
# bundled only when present; without it the app works but can't use Sheets.
datas = [("assets/app.ico", "assets")]
if Path("google_client.json").is_file():
    datas.append(("google_client.json", "."))
else:
    print("NOTE: google_client.json not found; building without Google Sheets support.")

a = Analysis(
    ["lens_tagger.py"],
    datas=datas,
    excludes=["unittest", "pydoc", "test"],
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    icon="assets/app.ico",
    version=version_info,
    console=False,  # GUI app: no console window
    upx=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    name=APP_NAME,
    upx=False,
)
