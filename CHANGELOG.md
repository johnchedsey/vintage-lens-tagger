# Changelog

Versions follow [Semantic Versioning](https://semver.org): bump the patch
number for fixes, the minor number for new features, and the major number
for changes that break existing presets or settings.

To release: update `__version__` in `lens_tagger.py`, add a section here,
commit, then tag it (`git tag v0.2.0`). The window title and the exe's file
properties pick up the new number when you rebuild.

## [Unreleased]

## [0.3.0] - 2026-12-22

- The lens list can come from a Google Sheet instead of a CSV file
  (**Google Sheet...**): choose the sheet in Google's file picker, then the
  tab. The app can open only the sheets you choose. The sheet is re-read
  when you switch back to the app, and the last copy is kept for when
  you're offline. Needs a `google_client.json` from Google Cloud Console at
  build time; see the README.
- "Pick lens from CSV..." is now **Pick lens...** and "Edit CSV" is now
  **Edit list**, since they work for both kinds of list. The lens list's
  status has its own line.
- The lens picker shows the mount (fifth column) instead of combining all
  extra columns as notes. Columns after the mount are ignored.

## [0.2.0] - 2026-12-20

- Backups (`_original` files) are on by default, as the README says, and the
  choice is remembered.
- After a lens is applied, selecting other files shows their own tags
  instead of carrying the last lens over (and writing it to them on the
  next Apply). Preset and CSV values otherwise stay put like typed ones,
  and the preset name stays shown while its values are in the fields.
- Every Apply reads the files back and compares each with what was written.
  "Written successfully" only appears if all of them match; otherwise the
  files that don't are listed. The check also runs when exiftool reports an
  error, so a partly failed batch shows which files were written.
- Lens names and file names with accents or other non-ASCII characters are
  read and written correctly (they were garbled through the Windows code
  page).
- Batches of any size work: files are passed to exiftool through stdin
  instead of the command line, which Windows limits to ~400 files.
- exiftool runs in the background, so the window no longer freezes, and a
  hung exiftool is stopped after a timeout. `exiftool(-k).exe` isn't used.
- A saved exiftool location that no longer exists falls back to the one on
  PATH.
- Presets and settings are saved atomically and re-read before each change,
  so the dev and installed copies no longer overwrite each other's presets.
  A damaged file is set aside (`presets.json.bad-<date>`) instead of being
  replaced, and no longer stops the app starting.
- Files sent from Explorer could stop appearing after a settings-save error.
- Apertures: `1:2.8` (engraved style), `f/.95` and `2,8` are read correctly.
- The lens picker's "Saved preset" column matches on focal length too.
- `<keep>`/`<blank>` can't be saved into a preset. Focal Length rejects
  `0`, negative numbers, `nan` and `inf`.
- `<blank>` is offered even when all selected files agree, and the log no
  longer blames "differing values" for a field left empty.
- A blank line above the CSV header no longer imports the header as a lens.
- The log file is rotated (at most ~4 MB) and no longer lists every file
  path on each exiftool call.
- Tests (`python -m pytest`); the non-GUI logic moved to `lens_core.py`.

- Right-clicking empty space in a folder no longer loads every file in it.
  It opens the app with Add Files / Add Folder starting in that folder.

- Running from source is a "(dev)" copy that runs alongside the installed app
  instead of handing its files to it, with its own taskbar entry. The
  right-click menu checkbox is hidden in dev copies.

## [0.1.0] - 2026-11-08

First versioned release.

- Batch-write Focal Length, Lens Maker, and Lens Model into CR3/DNG files
  with exiftool, with auto-fill from tags already in the files
- Saved lens presets
- Lens list CSV: pick a lens to fill the fields, and edit the CSV in an
  external program
- Windows executable build (`build.ps1`) and per-user install
  (`install.ps1` / `uninstall.ps1`)
- Explorer right-click menu for folders and CR3/DNG files, with a single
  window that collects files from repeated launches
