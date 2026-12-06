"""An archive's table of contents (part c of #137, 2026-12-06): what is in it, never unpacked."""

import io
import tarfile
import zipfile

from klepa_core.processing import archives


def run(tmp_path, source):
    target = tmp_path / "out.txt"
    code = archives.main([str(source), str(target)])
    return code, target.read_text(encoding="utf-8") if target.exists() else ""


def zip_of(tmp_path, members, name="a.zip"):
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as archive:
        for member, data, when in members:
            info = zipfile.ZipInfo(member, date_time=when)
            archive.writestr(info, data)
    return path


def test_a_zip_of_photos_is_summed_up_and_listed(tmp_path):
    members = [(f"Holiday 2019/IMG_{n:04}.JPG", b"x" * 10, (2019, 6, n + 1, 10, 0, 0)) for n in range(3)]
    members += [("Garden/clip.mp4", b"v" * 20, (2021, 8, 2, 9, 0, 0)), ("notes.pdf", b"%PDF", (2020, 1, 1, 0, 0, 0))]
    code, text = run(tmp_path, zip_of(tmp_path, members))
    assert code == 0
    summary, *pages = text.split("\f")
    assert "ZIP archive: 5 files" in summary
    assert "3 photos" in summary
    assert "1 video" in summary
    assert "1 document" in summary
    assert "2019-06-01 to 2021-08-02" in summary
    assert "Holiday 2019 (3)" in summary
    assert "Garden (1)" in summary
    listed = "\n".join(pages)
    assert "Holiday 2019/IMG_0000.JPG\t10\t2019-06-01" in listed
    assert "notes.pdf\t4\t2020-01-01" in listed


def test_a_tar_gz_is_listed(tmp_path):
    path = tmp_path / "b.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        info = tarfile.TarInfo("Dacha/photo.heic")
        info.size, info.mtime = 3, 1_700_000_000
        archive.addfile(info, io.BytesIO(b"abc"))
    code, text = run(tmp_path, path)
    assert code == 0
    assert "tar archive: 1 file" in text
    assert "Dacha/photo.heic\t3\t2023-11-14" in text


def test_a_broken_archive_fails_cleanly(tmp_path):
    path = tmp_path / "broken.zip"
    path.write_bytes(b"PK\x03\x04 not really a zip")
    assert run(tmp_path, path)[0] == archives.NOT_AN_ARCHIVE


def test_an_encrypted_zip_lists_its_names(tmp_path):
    path = zip_of(tmp_path, [("secret/a.jpg", b"x", (2020, 1, 1, 0, 0, 0))])
    raw = bytearray(path.read_bytes())
    for marker in (b"PK\x03\x04", b"PK\x01\x02"):  # set the "encrypted" flag on the member's headers
        at = raw.find(marker)
        flag_at = at + (6 if marker == b"PK\x03\x04" else 8)
        raw[flag_at] |= 1
    path.write_bytes(bytes(raw))
    code, text = run(tmp_path, path)
    assert code == 0
    assert "secret/a.jpg" in text
    assert "encrypted" in text


def test_member_names_stay_one_line(tmp_path):
    members = [("evil\nname\u2028x\x85y.jpg", b"x", (2020, 1, 1, 0, 0, 0))]
    code, text = run(tmp_path, zip_of(tmp_path, members))
    assert code == 0
    lines = [line for line in text.split("\f")[1].splitlines() if line]
    assert len(lines) == 1


def test_a_listing_is_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(archives, "MAX_ENTRIES", 5)
    members = [(f"f{n}.jpg", b"", (2020, 1, 1, 0, 0, 0)) for n in range(8)]
    code, text = run(tmp_path, zip_of(tmp_path, members))
    assert code == 0
    assert "8 files" in text
    assert "only the first 5 are listed" in text
    assert text.count(".jpg\t") == 5
