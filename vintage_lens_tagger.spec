# PyInstaller build definition for Vintage Lens Tagger.
# Build with:  .\build.ps1   (or: pyinstaller --noconfirm vintage_lens_tagger.spec)
# Produces a folder build in dist\Vintage Lens Tagger\ (fast start-up, which
# matters when launching from the Explorer right-click menu).

a = Analysis(
    ["lens_tagger.py"],
    datas=[("assets/app.ico", "assets")],
    excludes=["unittest", "pydoc", "test"],
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Vintage Lens Tagger",
    icon="assets/app.ico",
    console=False,  # GUI app: no console window
    upx=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    name="Vintage Lens Tagger",
    upx=False,
)
