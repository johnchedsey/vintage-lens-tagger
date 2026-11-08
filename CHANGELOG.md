# Changelog

Versions follow [Semantic Versioning](https://semver.org): bump the patch
number for fixes, the minor number for new features, and the major number
for changes that break existing presets or settings.

To release: update `__version__` in `lens_tagger.py`, add a section here,
commit, then tag it (`git tag v0.2.0`). The window title and the exe's file
properties pick up the new number when you rebuild.

## [Unreleased]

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
