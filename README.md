# Vintage Lens Tagger

A small Windows GUI for batch-writing **Focal Length**, **Lens Maker**, and **Lens Model**
into Canon CR3 files shot with manual/vintage lenses that don't report this data
electronically.

## Setup (Windows)

1. **Install exiftool**
   - Go to https://exiftool.org and download the Windows Executable.
   - It downloads as `exiftool(-k).exe`. Rename it to `exiftool.exe`: the
     `(-k)` version waits for a key press before exiting, so the app won't
     use it.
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

Right-click in Explorer and choose **Vintage Lens Tagger**:

- **Empty space inside a folder** — opens the app without loading anything.
  **Add Files...** and **Add Folder...** start in that folder, so you can
  pick the files you want.
- **A folder's icon** — loads the CR3/DNG files in that folder.
- **Selected CR3/DNG files** — loads just those files.

On Windows 11 the entry is under **Show more options** (or press Shift+F10).
Windows 11 only puts apps in the short top-level menu if they ship as a
signed app package.

If the app is already open, it uses that window instead of opening a new one.
Files are added to the list, and an empty-space right-click just moves the
start folder. Subfolders aren't included.

`install.ps1` turns the menu on. You can also turn it on or off in the
installed app with the **Show in Explorer right-click menu** checkbox at the
top. The entries are per-user registry keys under
`HKEY_CURRENT_USER\Software\Classes`. They can also be set with
`"Vintage Lens Tagger.exe" --register` / `--unregister`.

## Testing changes (dev copy)

Running from source (`python lens_tagger.py` or `Lens Tagger.pyw`) gives you a
**dev copy**, titled "Vintage Lens Tagger v0.1.0 (dev)". It runs your current
code, so you don't need to rebuild to try a change. It also runs alongside the
installed app instead of handing its files to it, so the installed app can
stay open.

- Dev copies only hand files to other dev copies, never to the installed app,
  and the installed app never hands files to a dev copy.
- Both copies share the same presets, settings, and log file. Startup lines
  in the log are marked "(dev)" for the dev copy.
- The right-click menu always opens the installed app. The dev copy hides the
  menu checkbox so you can't repoint the menu at your source code by
  accident. To try the menu with the dev copy anyway, run
  `python lens_tagger.py --register`, then run `.\install.ps1` again to put it
  back.

When a change is ready, run `.\build.ps1` then `.\install.ps1` to update the
installed app.

### Tests

The logic that doesn't need a window (CSV parsing, apertures, settings files,
building and checking exiftool writes) lives in `lens_core.py`. To run the
tests:
```
python -m pip install pytest
python -m pytest
```
`tests/test_exiftool.py` writes to small generated PNG files with the real
exiftool and is skipped if exiftool isn't on PATH. `tests/test_gui.py` opens
the real window with exiftool replaced by a fake.

## Using it

1. **Add Files... / Add Folder...** — select the CR3s from one shoot (Add
   Folder grabs every `.CR3` in that folder, non-recursive).
2. Optionally pick a **saved lens preset** to auto-fill the fields, or type
   in Focal Length / Lens Maker / Lens Model directly.
   - Or click **Load CSV...** to load a list of the lenses you own (columns:
     Lens Maker, Lens Model, Focal Length, Aperture; extra columns are shown
     as notes). **Pick lens from CSV...** opens a searchable list; choosing
     a row fills Focal Length, Lens Maker, and a Lens Model built from maker,
     model, and aperture (e.g. `Fuji Fujinon f1.8`). Apertures are tidied
     to `f<number>`: `f/2.8`, `1:2.8` (as engraved on the lens), `2,8` and
     `f.2.8` all become `f2.8`, and `f/.95` becomes `f0.95`. All fields stay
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
   `LensModel` (lens maker and model are mirrored into XMP too). It then
   reads every file back and compares it with what was written: the
   success message only appears if every file checks out, otherwise you
   get the list of files that didn't, and the Log shows what each contains.
5. By default exiftool keeps a `filename.CR3_original` backup of every file
   it touches. Uncheck **"Keep original backup files"** if you don't want
   those (they're a safety net — recommended to leave this on until you
   trust the workflow). The setting is remembered.

### What the fields show

- When you add or select files, the fields show the tags those files already
  have. If the files disagree, the field shows `<keep>`: applying leaves
  that tag as it is in each file. The dropdown lists the existing values.
- Choose `<blank>` from a field's dropdown to remove that tag from the
  selected files. An empty field leaves the tag unchanged.
- Values you type, or fill from a preset or the CSV, stay put when you
  change the selection, so you can pick a lens first and the files second.
  The preset dropdown keeps showing the preset's name for as long as the
  fields hold its values.
- After a successful apply, the fields follow the selection again: select
  the next set of files and their own tags show, so a lens can't carry over
  to files you didn't mean it for.
- Presets can't hold `<keep>` or `<blank>`; enter a value or leave the field
  empty.

## Notes

- These are the same standard EXIF tags Canon writes automatically for
  electronic RF/EF lenses, so the values will show up normally in Lightroom,
  Capture One, DigiKam, etc.
- exiftool batches all files in a single process call rather than looping,
  which is both much faster and the officially recommended approach for
  large batches.
- If a shoot mixes multiple vintage lenses, just run the tool once per lens
  — select only the files shot with that lens each time.
