"""Tests for lens_core (no GUI, no exiftool needed)."""

import json
from pathlib import Path

import pytest

import lens_core as core


# ---- apertures ------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ("f2.8", "f2.8"),
    ("F2.8", "f2.8"),
    ("f/2.8", "f2.8"),
    ("2.8", "f2.8"),
    ("f.2.8", "f2.8"),          # typo with a stray dot
    ("f3.5.", "f3.5"),
    ("F4.5-7.1", "f4.5-7.1"),
    ("f4.5 - 7.1", "f4.5-7.1"),
    ("1:2.8", "f2.8"),          # as engraved on many vintage lenses
    ("1 : 1.4", "f1.4"),
    ("1:3.5-4.5", "f3.5-4.5"),
    ("f/.95", "f0.95"),
    (".95", "f0.95"),
    ("f0.95", "f0.95"),
    ("2,8", "f2.8"),            # decimal comma
    ("1:2,8", "f2.8"),
    ("f16", "f16"),
    ("unknown", "unknown"),
])
def test_normalize_aperture(raw, expected):
    assert core.normalize_aperture(raw) == expected


# ---- lens list CSV --------------------------------------------------------

def test_csv_header_skipped():
    lenses = core.parse_lens_csv("Maker,Model,Focal Length,Aperture\nPentax,Super-Takumar,28mm,f3.5\n")
    assert [lens["lens_model"] for lens in lenses] == ["Pentax Super-Takumar f3.5"]


def test_csv_header_after_blank_lines_skipped():
    text = "\n,,,\nMaker,Model,Focal Length,Aperture\nPentax,Super-Takumar,28mm,f3.5\n"
    lenses = core.parse_lens_csv(text)
    assert [lens["maker"] for lens in lenses] == ["Pentax"]


def test_csv_without_header_keeps_first_row():
    lenses = core.parse_lens_csv("Pentax,Super-Takumar,28mm,f3.5\nHelios,44-2,58mm,f2\n")
    assert len(lenses) == 2


def test_csv_zoom_and_mount():
    (lens,) = core.parse_lens_csv("Canon,,100-500mm,F4.5-7.1,RF,my note,Reviewed,Shoot\n")
    assert lens["focal_length"] == "100"
    assert lens["is_zoom"]
    assert lens["lens_model"] == "Canon f4.5-7.1"
    assert lens["mount"] == "RF"
    assert not any("Reviewed" in str(v) or "my note" in str(v) for v in lens.values())


def test_csv_engraved_aperture():
    (lens,) = core.parse_lens_csv("Helios,44-2,58mm,1:2\n")
    assert lens["lens_model"] == "Helios 44-2 f2"


# ---- field values ---------------------------------------------------------

@pytest.mark.parametrize("value", ["50", "58.0", "58.", ".5", "1000"])
def test_focal_length_valid(value):
    assert core.validate_focal_length(value) is None


@pytest.mark.parametrize("value", ["nan", "inf", "-50", "0", "0.0", "50mm", "1_0", "", "99999"])
def test_focal_length_invalid(value):
    assert core.validate_focal_length(value) is not None


def test_resolve_field():
    assert core.resolve_field(" <keep> ") == ("keep", None)
    assert core.resolve_field("<blank>") == ("clear", "")
    assert core.resolve_field("  ") == ("empty", None)
    assert core.resolve_field(" Helios ") == ("write", "Helios")


def test_build_write_args():
    args = core.build_write_args({"focal_length": "58", "lens_model": ""}, keep_backup=False)
    assert args == [
        "-m", "-EXIF:FocalLength=58",
        "-EXIF:LensModel=", "-XMP-exifEX:LensModel=", "-XMP-aux:Lens=",
        "-overwrite_original",
    ]
    assert "-overwrite_original" not in core.build_write_args({"focal_length": "58"}, keep_backup=True)


def test_placeholder_fields():
    values = {"focal_length": "50", "lens_maker": "<blank>", "lens_model": "<keep>"}
    assert core.placeholder_fields(values) == ["Lens Maker", "Lens Model"]


def test_preset_match_key_includes_focal_length():
    assert core.preset_match_key("28", "Pentax", "Super-Takumar f3.5") != \
        core.preset_match_key("35", "Pentax", "Super-Takumar f3.5")
    assert core.preset_match_key("50", "Nikon", "Nikkor-H f2") == \
        core.preset_match_key("50.0", "Nikon ", "Nikkor-H f2")


# ---- verification ---------------------------------------------------------

PLAN = {"focal_length": "58", "lens_maker": "KMZ", "lens_model": "Helios 44-2 f2"}


def record(path, **tags):
    return {"SourceFile": str(path).replace("\\", "/"), **tags}


def good_record(path):
    return record(
        path,
        **{
            "ExifIFD:FocalLength": "58",
            "ExifIFD:LensMake": "KMZ",
            "XMP-exifEX:LensMake": "KMZ",
            "ExifIFD:LensModel": "Helios 44-2 f2",
            "XMP-exifEX:LensModel": "Helios 44-2 f2",
            "XMP-aux:Lens": "Helios 44-2 f2",
        },
    )


def test_check_written_all_good(tmp_path):
    files = [tmp_path / "a.CR3", tmp_path / "b.CR3"]
    results = core.check_written([good_record(f) for f in files], files, PLAN)
    assert results == {f: [] for f in files}


def test_check_written_wrong_value_is_reported(tmp_path):
    f = tmp_path / "a.CR3"
    rec = good_record(f)
    rec["ExifIFD:LensModel"] = "Super-Takumar f3.5"
    problems = core.check_written([rec], [f], PLAN)[f]
    assert problems == ["EXIF:LensModel is 'Super-Takumar f3.5', expected 'Helios 44-2 f2'"]


def test_check_written_missing_file_and_tag(tmp_path):
    a, b = tmp_path / "a.CR3", tmp_path / "b.CR3"
    rec = good_record(a)
    del rec["XMP-aux:Lens"]
    results = core.check_written([rec], [a, b], PLAN)
    assert results[a] == ["XMP-aux:Lens is missing, expected 'Helios 44-2 f2'"]
    assert results[b] == ["could not be read back"]


def test_check_written_focal_length_tolerance(tmp_path):
    f = tmp_path / "a.CR3"
    plan = {"focal_length": "58.0"}
    assert core.check_written([record(f, **{"ExifIFD:FocalLength": "58"})], [f], plan)[f] == []
    assert core.check_written([record(f, **{"ExifIFD:FocalLength": "50"})], [f], plan)[f]


def test_check_written_cleared(tmp_path):
    f = tmp_path / "a.CR3"
    plan = {"lens_maker": ""}
    assert core.check_written([record(f)], [f], plan)[f] == []
    assert core.check_written([record(f, **{"ExifIFD:LensMake": "KMZ"})], [f], plan)[f]


def test_parse_exiftool_json_keeps_numbers_as_text():
    (rec,) = core.parse_exiftool_json('[{"SourceFile": "a", "EXIF:LensModel": 1.40}]')
    assert rec["EXIF:LensModel"] == "1.40"


def test_extract_tags_prefers_first_and_strips_units():
    rec = {"SourceFile": "x", "ExifIFD:FocalLength": "58.0 mm", "ExifIFD:LensModel": "Helios",
           "XMP-exifEX:LensModel": "Other"}
    assert core.extract_tags_from_record(rec) == {"focal_length": "58.0", "lens_model": "Helios"}


# ---- settings files -------------------------------------------------------

def test_read_json_missing(tmp_path):
    assert core.read_json(tmp_path / "presets.json") == ({}, None)


@pytest.mark.parametrize("content", [b"", b'{"a": {"focal', b"\xff\xfe\x00junk", b"[1, 2]"])
def test_read_json_damaged_file_is_set_aside(tmp_path, content):
    path = tmp_path / "presets.json"
    path.write_bytes(content)
    data, moved_to = core.read_json(path)
    assert data == {}
    assert not path.exists()
    assert moved_to.read_bytes() == content


def test_update_json_keeps_other_writers_changes(tmp_path):
    path = tmp_path / "presets.json"
    core.write_json(path, {"A": 1})
    # Another copy of the app adds "B" after this one loaded its snapshot.
    core.update_json(path, lambda d: d.__setitem__("B", 2))
    core.update_json(path, lambda d: d.__setitem__("C", 3))
    assert json.loads(path.read_text(encoding="utf-8")) == {"A": 1, "B": 2, "C": 3}
    assert [p.name for p in tmp_path.iterdir()] == ["presets.json"]  # no temp files left


def test_find_exiftool_skips_pausing_build(monkeypatch):
    seen = []
    monkeypatch.setattr(core.shutil, "which", lambda name: seen.append(name))
    assert core.find_exiftool() is None
    assert not any("(-k)" in name for name in seen)
    assert core.is_pausing_exiftool(str(Path("C:/x/exiftool(-k).exe")))
