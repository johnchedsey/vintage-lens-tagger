# Vintage Lens Tagger

A small Windows GUI for batch-writing **Focal Length**, **Lens Maker**, and **Lens Model**
into Canon CR3 files shot with manual/vintage lenses that don't report this data
electronically.

## Setup (Windows)

1. **Install exiftool**
   - Go to https://exiftool.org and download the Windows Executable.
   - It downloads as `exiftool(-k).exe`. Rename it to `exiftool.exe`.
   - Move `exiftool.exe` somewhere permanent, e.g. `C:\Tools\exiftool\`, and
     add that folder to your PATH (Settings → search "environment variables"
     → Edit the `Path` variable → New → paste the folder path).
   - Alternatively, skip the PATH step entirely — the app has a
     **"Locate exiftool..."** button to point directly at the `.exe`.

2. **Install the app** — either build and install the executable (below), or
   run it from source.

   **Executable (recommended).** Needs Python 3.10+ only to build. In
   PowerShell, from this folder:
   ```
   .\build.ps1      # builds dist\Vintage Lens Tagger\ with PyInstaller
   .\install.ps1    # installs it (see below)
   ```
   `install.ps1` copies the build to
   `%LOCALAPPDATA%\Programs\Vintage Lens Tagger\`, adds a Start Menu shortcut,
   and adds the Explorer right-click menu. No admin rights needed. After
   making changes, run both scripts again to update the installed copy.
   `.\uninstall.ps1` removes everything except your presets and settings.
   If PowerShell blocks the scripts, run
   `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once.

   **From source.** Install Python 3.10+ (python.org) with "Add python.exe
   to PATH" checked. Tkinter ships with the standard Windows installer, so
   no extra packages are needed. Then:
   - Double-click **`Lens Tagger.pyw`** — it opens the app without a console
     window. Right-click it → *Send to → Desktop (create shortcut)* for a
     desktop icon, or right-click the shortcut → *Pin to Start*.
   - Or from a terminal (shows log output live):
     ```
     python lens_tagger.py
     ```

## Version

The current version is shown in the window title and in the exe's
Properties → Details tab. You can also get it with `--version`. The number
lives in `__version__` in `lens_tagger.py`. See [CHANGELOG.md](CHANGELOG.md)
for what changed in each version and how to make a release.

## Explorer right-click menu

Right-click in Explorer and choose **Vintage Lens Tagger** to open the app with
those files already loaded:

- **Empty space inside a folder** — loads that folder's CR3/DNG files.
- **A folder's icon** — loads the CR3/DNG files in that folder.
- **Selected CR3/DNG files** — loads just those files.

On Windows 11 the entry is under **Show more options** (or press Shift+F10).
Windows 11 only puts apps in the short top-level menu if they ship as a
signed app package.

If the app is already open, the files are added to that window instead of
opening a new one. Subfolders aren't included.

`install.ps1` turns the menu on. You can also turn it on or off with the **Show
in Explorer right-click menu** checkbox at the top of the app. It points the
menu at whichever copy of the app you tick it in, so tick it in the installed
app, not in a copy run from source. The entries are per-user registry keys
under `HKEY_CURRENT_USER\Software\Classes`. They can also be set with
`"Vintage Lens Tagger.exe" --register` / `--unregister`.

## Using it

1. **Add Files... / Add Folder...** — select the CR3s from one shoot (Add
   Folder grabs every `.CR3` in that folder, non-recursive).
2. Optionally pick a **saved lens preset** to auto-fill the fields, or type
   in Focal Length / Lens Maker / Lens Model directly.
   - Or click **Load CSV...** to load a list of the lenses you own (columns:
     Lens Maker, Lens Model, Focal Length, Aperture; extra columns are shown
     as notes). **Pick lens from CSV...** opens a searchable list; choosing
     a row fills Focal Length, Lens Maker, and a Lens Model built from maker,
     model, and aperture (e.g. `Fuji Fujinon f1.8`). All fields stay
     editable. The CSV location is remembered between sessions.
   - **Edit CSV** opens the lens list in your Windows default app for `.csv`
     files, or in a program you choose (e.g. Excel or Notepad++; the choice
     is remembered). Save your changes there, and they load automatically
     when you switch back to the tagger.
3. **Save current as preset** stores whatever's in the fields for reuse next
   time you shoot with that lens (presets persist between sessions, stored in
   `%APPDATA%\CR3LensTagger\presets.json`).
4. **Apply to all selected files** runs exiftool once against the whole
   batch and writes the standard EXIF tags `FocalLength`, `LensMake`, and
   `LensModel`.
5. By default exiftool keeps a `filename.CR3_original` backup of every file
   it touches. Uncheck **"Keep original backup files"** if you don't want
   those (they're a safety net — recommended to leave this on until you
   trust the workflow).

## Notes

- These are the same standard EXIF tags Canon writes automatically for
  electronic RF/EF lenses, so the values will show up normally in Lightroom,
  Capture One, DigiKam, etc.
- exiftool batches all files in a single process call rather than looping,
  which is both much faster and the officially recommended approach for
  large batches.
- If a shoot mixes multiple vintage lenses, just run the tool once per lens
  — select only the files shot with that lens each time.
