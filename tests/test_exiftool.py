"""Write and verify with the real exiftool, on small generated PNG files
(exiftool writes the same EXIF and XMP tags there as in CR3/DNG).
Skipped when exiftool isn't installed."""

import struct
import zlib

import pytest

import lens_core as core

EXIFTOOL = core.find_exiftool()
pytestmark = pytest.mark.skipif(not EXIFTOOL, reason="exiftool not found on PATH")


def make_png(path):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    header = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)  # 1x1, 8-bit greyscale
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"\x00\x00")) + chunk(b"IEND", b"")
    )
    return path


def write_and_check(files, plan):
    result = core.run_exiftool(EXIFTOOL, core.build_write_args(plan, keep_backup=False), files, timeout=600)
    read = core.run_exiftool(EXIFTOOL, core.verify_read_args(plan), files, timeout=600)
    return result, core.check_written(core.parse_exiftool_json(read.stdout), files, plan)


def test_non_ascii_names_and_values_round_trip(tmp_path):
    f = make_png(tmp_path / "Angénieux test.png")
    plan = {"focal_length": "28", "lens_maker": "Angénieux", "lens_model": "Angénieux Retrofocus f3.5"}
    result, checks = write_and_check([f], plan)
    assert result.returncode == 0, result.stderr
    assert checks == {f: []}
    (tags,) = core.read_existing_tags(EXIFTOOL, [f])
    assert tags["lens_maker"] == "Angénieux"


def test_clear_removes_tag(tmp_path):
    f = make_png(tmp_path / "a.png")
    write_and_check([f], {"lens_maker": "KMZ"})
    result, checks = write_and_check([f], {"lens_maker": ""})
    assert checks == {f: []}
    assert "lens_maker" not in core.read_existing_tags(EXIFTOOL, [f])[0]


def test_missing_file_fails_verification(tmp_path):
    good = make_png(tmp_path / "a.png")
    missing = tmp_path / "gone.png"
    result, checks = write_and_check([good, missing], {"lens_model": "Helios 44-2 f2"})
    assert result.returncode != 0
    assert checks[good] == []
    assert checks[missing] == ["could not be read back"]


def test_batch_longer_than_windows_command_line(tmp_path):
    # ~400 paths of ~100+ characters: over the 32,767-character limit that
    # passing files on the command line would hit.
    folder = tmp_path / ("long folder name " * 4).strip()
    folder.mkdir()
    files = [make_png(folder / f"IMG_{i:04d} {'x' * 20}.png") for i in range(400)]
    assert sum(len(str(f)) + 1 for f in files) > 32767
    result, checks = write_and_check(files, {"focal_length": "50"})
    assert result.returncode == 0, result.stderr
    assert all(problems == [] for problems in checks.values())
