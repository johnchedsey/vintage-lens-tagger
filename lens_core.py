"""
Non-GUI logic for Vintage Lens Tagger: settings files, exiftool calls, the
lens list (CSV, or rows from a Google Sheet), and checking what was written.

Nothing here imports tkinter or touches the disk on import, so it can be
tested on its own (see tests/).
"""

import csv
import json
import logging
import math
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

log = logging.getLogger("cr3_lens_tagger")

# Shown in a field when the selected files have different existing values
# for that tag. Applying with this value left in place skips writing that
# tag entirely, so each file keeps whatever it already had.
KEEP_PLACEHOLDER = "<keep>"

# Offered in the dropdown whenever some selected file has a value for a tag.
# Unlike <keep>, choosing this clears the tag on every selected file.
BLANK_PLACEHOLDER = "<blank>"

PLACEHOLDERS = (KEEP_PLACEHOLDER, BLANK_PLACEHOLDER)

FIELDS = ("focal_length", "lens_maker", "lens_model")
FIELD_LABELS = {
    "focal_length": "Focal Length",
    "lens_maker": "Lens Maker",
    "lens_model": "Lens Model",
}

# Where each field is written. Group-qualified on purpose: CR3 files have
# BOTH a standard EXIF LensMake/LensModel tag and a separate (non-writable)
# Canon MakerNotes copy of the same name. Leaving the group unspecified lets
# exiftool pick either one, which is why LensMake/LensModel writes could
# silently no-op while FocalLength (only one location) succeeded. Targeting
# "EXIF:" explicitly, plus mirroring into XMP for apps that read lens info
# from there instead, fixes it.
WRITE_TARGETS = {
    "focal_length": ("EXIF:FocalLength",),
    "lens_maker": ("EXIF:LensMake", "XMP-exifEX:LensMake"),
    "lens_model": ("EXIF:LensModel", "XMP-exifEX:LensModel", "XMP-aux:Lens"),
}

# Tags read to pre-fill the fields from what the files already contain.
READ_TAG_ARGS = (
    "-EXIF:FocalLength", "-EXIF:LensMake", "-EXIF:LensModel",
    "-XMP:LensMake", "-XMP:LensModel",
)

# Largest focal length accepted (the longest photographic lenses are ~5200mm).
MAX_FOCAL_LENGTH = 10000


# --------------------------------------------------------------------------
# Settings files (presets.json, config.json)
# --------------------------------------------------------------------------

def read_json(path: Path) -> tuple[dict, Path | None]:
    """Read a settings file. Returns (data, moved_to).

    A missing file gives {}. A damaged file (truncated, not JSON, not UTF-8,
    or not a JSON object) is renamed to `<name>.bad-<timestamp>` so the next
    save can't make the loss permanent, and {} is returned along with the
    new name. Raises OSError if the file exists but can't be read (e.g.
    locked), so callers never mistake that for "no settings".
    """
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}, None
    try:
        data = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
        return data, None
    except ValueError as exc:  # includes JSONDecodeError and UnicodeDecodeError
        moved_to = path.with_name(f"{path.name}.bad-{datetime.now():%Y%m%d-%H%M%S}")
        os.replace(path, moved_to)  # if this fails, let it raise: don't save over it
        log.warning("%s was damaged (%s); moved it to %s", path, exc, moved_to)
        return {}, moved_to


def write_json(path: Path, data: dict) -> None:
    """Write atomically: a crash or full disk mid-write can't leave a
    truncated file behind, because the old file is only replaced once the
    new one is complete."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            # Windows refuses the replace while another process (antivirus,
            # the other copy of the app) has the file open; retry briefly.
            if attempt == 4:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.1)


def update_json(path: Path, change) -> dict:
    """Re-read `path`, call change(data) to modify it in place, and save it.

    Re-reading first keeps whatever another copy of the app (dev and
    installed copies share these files) saved in the meantime, instead of
    overwriting it with this copy's older snapshot. Returns the saved data.
    """
    data, _ = read_json(path)
    change(data)
    write_json(path, data)
    return data


# --------------------------------------------------------------------------
# exiftool
# --------------------------------------------------------------------------

def find_exiftool() -> str | None:
    """Find exiftool on PATH. Skips `exiftool(-k).exe`, the name the Windows
    download comes with: that build waits for a key press before exiting."""
    for name in ("exiftool", "exiftool.exe"):
        path = shutil.which(name)
        if path:
            return path
    return None


def is_pausing_exiftool(path: str) -> bool:
    """True for the `exiftool(-k).exe` build, which pauses before exiting."""
    return "(-k)" in Path(path).name.lower()


@dataclass
class ExiftoolResult:
    returncode: int
    stdout: str
    stderr: str


def exiftool_command(exiftool_path: str) -> list[str]:
    """The fixed command line. Everything else goes through stdin."""
    # -@ - : read arguments from stdin, one per line. This avoids Windows'
    #        32,767-character command-line limit (a few hundred files), and
    #        lets us send them as UTF-8 regardless of the Windows code page.
    # -charset filename=utf8 : treat those file names as UTF-8, so names
    #        with accents or other non-ASCII characters can be opened.
    return [exiftool_path, "-charset", "filename=utf8", "-@", "-"]


def run_exiftool(exiftool_path: str, args: list[str], files=(), timeout: float | None = None) -> ExiftoolResult:
    """Run exiftool with `args` followed by `files`.

    Output is decoded as UTF-8 (what exiftool writes), not the Windows code
    page, so non-ASCII lens names read back correctly. Raises OSError if
    exiftool can't be started and subprocess.TimeoutExpired if it runs past
    `timeout` seconds (the process is killed).
    """
    file_args = [os.path.abspath(str(f)) for f in files]  # never mistaken for an option
    lines = [*args, *file_args]
    for line in lines:
        if "\n" in line or "\r" in line:
            raise ValueError(f"exiftool arguments can't contain line breaks: {line!r}")
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    # Options only: logging every file path would bloat the log file.
    log.debug("Running exiftool %s on %d file(s)", args, len(file_args))
    proc = subprocess.run(
        exiftool_command(exiftool_path),
        input=("\n".join(lines) + "\n").encode("utf-8"),
        capture_output=True,
        timeout=timeout,
        creationflags=creationflags,
    )
    return ExiftoolResult(
        proc.returncode,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
    )


def parse_exiftool_json(text: str) -> list[dict]:
    """Parse `exiftool -j` output, keeping numbers exactly as exiftool
    printed them ("1.40" stays "1.40"), since lens models can look numeric."""
    if not text.strip():
        return []
    records = json.loads(text, parse_float=str, parse_int=str)
    return [r for r in records if isinstance(r, dict)] if isinstance(records, list) else []


def read_timeout(file_count: int) -> float:
    return 60 + 1.0 * file_count


def write_timeout(file_count: int) -> float:
    # Rewriting a CR3 copies the whole file (~50 MB), slower on network or
    # OneDrive folders; generous, since it only guards against a hang.
    return 120 + 10.0 * file_count


def extract_leading_number(value: str) -> str:
    """'28.0 mm' -> '28.0'. Falls back to the original string if no number found."""
    match = re.match(r"\s*([\d.]+)", value)
    return match.group(1) if match else value


def extract_tags_from_record(rec: dict) -> dict:
    """Pull FocalLength/LensMake/LensModel out of one `exiftool -j -G1`
    record, preferring EXIF over XMP, and normalize focal length to a
    plain number."""
    focal = maker = model = None
    for key, value in rec.items():
        if key in ("SourceFile", "ExifTool") or not value:
            continue
        if "FocalLength" in key and focal is None:
            focal = value
        elif "LensMake" in key and maker is None:
            maker = value
        elif "LensModel" in key and model is None:
            model = value

    found = {}
    if focal:
        found["focal_length"] = extract_leading_number(str(focal))
    if maker:
        found["lens_maker"] = str(maker)
    if model:
        found["lens_model"] = str(model)
    return found


def read_existing_tags(exiftool_path: str, files: list[Path]) -> list[dict]:
    """Read existing Focal Length / Lens Make / Lens Model (EXIF and XMP)
    from every given file in one exiftool call. Raises on failure."""
    result = run_exiftool(
        exiftool_path, ["-j", "-G1", *READ_TAG_ARGS], files, timeout=read_timeout(len(files))
    )
    return [extract_tags_from_record(rec) for rec in parse_exiftool_json(result.stdout)]


# --------------------------------------------------------------------------
# Field values -> what to write
# --------------------------------------------------------------------------

def resolve_field(raw_value: str) -> tuple[str, str | None]:
    """What to do with one field's text:
    ('keep', None)  left on <keep>: don't touch the tag
    ('empty', None) left empty: don't touch the tag
    ('clear', '')   <blank>: remove the tag
    ('write', text) write this value
    """
    value = raw_value.strip()
    if value == KEEP_PLACEHOLDER:
        return "keep", None
    if value == BLANK_PLACEHOLDER:
        return "clear", ""
    if not value:
        return "empty", None
    return "write", value


def validate_focal_length(value: str) -> str | None:
    """Error message for an unusable focal length, or None if it's fine."""
    if not re.fullmatch(r"\d+(?:\.\d*)?|\.\d+", value):
        return "Focal Length must be a number (e.g. 50 or 58.0)."
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        return "Focal Length must be greater than 0."
    if number > MAX_FOCAL_LENGTH:
        return f"Focal Length must be {MAX_FOCAL_LENGTH} mm or less."
    return None


def build_write_args(plan: dict[str, str], keep_backup: bool) -> list[str]:
    """exiftool options that write `plan` ({field: value}, "" to clear).
    Fields not in the plan are left untouched."""
    args = ["-m"]  # ignore minor warnings that would otherwise block the write
    for field, value in plan.items():
        for tag in WRITE_TARGETS[field]:
            args.append(f"-{tag}={value}")
    if not keep_backup:
        args.append("-overwrite_original")
    return args


def verify_read_args(plan: dict[str, str]) -> list[str]:
    """exiftool options that read back every tag `plan` writes."""
    tags = [tag for field in plan for tag in WRITE_TARGETS[field]]
    # -n: plain numbers (FocalLength "50" rather than "50.0 mm")
    return ["-j", "-G1", "-n", *(f"-{tag}" for tag in tags)]


def _path_key(path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _tag_matches(field: str, expected: str, actual) -> bool:
    if expected == "":
        return actual is None or str(actual).strip() == ""
    if actual is None:
        return False
    actual = str(actual)
    if field == "focal_length":
        try:
            return abs(float(actual) - float(expected)) < 0.05
        except ValueError:
            return False
    return actual == expected


def check_written(records: list[dict], files: list[Path], plan: dict[str, str]) -> dict[Path, list[str]]:
    """Compare a read-back (`exiftool -j -G1 -n`, see verify_read_args)
    with what `plan` should have written. Returns {file: problems}, where
    an empty list means every tag in that file is as expected."""
    by_path = {_path_key(rec.get("SourceFile", "")): rec for rec in records}
    results = {}
    for f in files:
        rec = by_path.get(_path_key(f))
        if rec is None:
            results[f] = ["could not be read back"]
            continue
        # "ExifIFD:LensModel" -> "EXIF:LensModel"; XMP keys stay as they are
        actual = {}
        for key, value in rec.items():
            group, sep, tag = key.partition(":")
            if sep:
                actual[f"{group if group.startswith('XMP') else 'EXIF'}:{tag}"] = value
        problems = []
        for field, expected in plan.items():
            for tag in WRITE_TARGETS[field]:
                got = actual.get(tag)
                if not _tag_matches(field, expected, got):
                    want = "empty" if expected == "" else repr(expected)
                    found = "missing" if got is None else repr(str(got))
                    problems.append(f"{tag} is {found}, expected {want}")
        results[f] = problems
    return results


# --------------------------------------------------------------------------
# Presets
# --------------------------------------------------------------------------

def focal_key(value: str) -> str:
    """'50', '50.0' and '50 ' all compare equal."""
    try:
        return f"{float(value):g}"
    except ValueError:
        return value.strip()


def preset_match_key(focal: str, maker: str, model: str) -> tuple[str, str, str]:
    """Key used to tell whether a lens is already saved as a preset."""
    return focal_key(focal or ""), (maker or "").strip(), (model or "").strip()


def placeholder_fields(values: dict[str, str]) -> list[str]:
    """Labels of the fields still showing <keep> or <blank>."""
    return [FIELD_LABELS[k] for k, v in values.items() if v.strip() in PLACEHOLDERS]


# --------------------------------------------------------------------------
# Lens list (CSV)
# --------------------------------------------------------------------------

def _format_aperture_number(number: str) -> str:
    return "0" + number if number.startswith(".") else number


def normalize_aperture(value: str) -> str:
    """Tidy hand-typed apertures to 'f<number>':
    'f.2.8' -> 'f2.8', 'f3.5.' -> 'f3.5', 'F4.5-7.1' -> 'f4.5-7.1',
    '1:2.8' (as engraved on many lenses) -> 'f2.8', 'f/.95' -> 'f0.95',
    '2,8' -> 'f2.8'. Returns the original text if no number is found."""
    text = value.strip()
    text = re.sub(r"(?<=\d),(?=\d)", ".", text)        # decimal comma: 2,8
    text = re.sub(r"^1\s*:\s*", "", text)               # engraved ratio: 1:2.8
    text = re.sub(r"^[fF]\s*/?\s*", "", text)           # f/2.8, F2.8
    if re.match(r"\.\d+\.\d", text):                     # typo: f.2.8
        text = text[1:]
    number = r"(?:\d+(?:\.\d+)?|\.\d+)"
    match = re.search(rf"{number}(?:\s*-\s*{number})?", text)
    if not match:
        return value.strip()
    parts = [_format_aperture_number(p.strip()) for p in match.group(0).split("-")]
    return "f" + "-".join(parts)


def parse_lens_csv(text: str) -> list[dict]:
    """Parse a lens list CSV (see parse_lens_rows)."""
    return parse_lens_rows(csv.reader(text.splitlines()))


def parse_lens_rows(rows) -> list[dict]:
    """Parse a lens list (rows of cell text, from a CSV or a Google Sheet)
    with columns: Maker, Model, Focal Length, Aperture, Mount. Any further
    columns are the user's own and are ignored. Rows may be short. The first
    non-empty row is skipped as a header if its focal length has no digits."""
    lenses = []
    seen_first_row = False
    for row in rows:
        cells = [str(c).strip() for c in row] + [""] * 5
        maker, model, focal, aperture, mount = cells[:5]
        if not maker and not model:
            continue
        is_first_row = not seen_first_row
        seen_first_row = True
        if is_first_row and not re.search(r"\d", focal):
            continue  # header row
        aperture = normalize_aperture(aperture) if aperture else ""
        lenses.append({
            "maker": maker,
            "model": model,
            "focal": focal,
            "aperture": aperture,
            "mount": mount,  # only shown in the picker, never written
            # Lens Model tag: maker + model + aperture, e.g. "Fuji Fujinon f1.8"
            "lens_model": " ".join(p for p in (maker, model, aperture) if p),
            # Wide end for zooms ("35-105mm" -> "35"); the tag must be a number
            "focal_length": extract_leading_number(focal) if re.search(r"\d", focal) else "",
            "is_zoom": bool(re.search(r"\d\s*-\s*\d", focal)),
        })
    return lenses


def load_lens_csv(path: Path) -> list[dict]:
    """Read a lens list CSV (UTF-8, or the Windows code page Excel often uses)."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        text = path.read_text(encoding="cp1252")
    return parse_lens_csv(text)


def load_sheet_cache(path: Path, spreadsheet_id: str, gid) -> dict | None:
    """The last copy of a Google Sheet lens list saved by write_sheet_cache,
    if it is for this sheet and tab; None otherwise. Lets the list show at
    once on startup and when Google can't be reached."""
    try:
        data, _ = read_json(path)
    except OSError as exc:
        log.warning("Could not read lens sheet cache %s: %s", path, exc)
        return None
    if data.get("spreadsheet_id") != spreadsheet_id or data.get("gid") != gid:
        return None
    rows = data.get("rows")
    if not isinstance(rows, list) or not all(isinstance(r, list) for r in rows):
        return None
    return data


def write_sheet_cache(path: Path, spreadsheet_id: str, gid: int, name: str,
                      rows: list[list[str]]) -> None:
    write_json(path, {
        "spreadsheet_id": spreadsheet_id,
        "gid": gid,
        "name": name,
        "rows": rows,
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
    })
