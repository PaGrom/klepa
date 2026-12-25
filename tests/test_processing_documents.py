"""A docx or odt made anew of its text alone, by a program of Core's own in the sandbox, before textutil reads it."""

import struct
import subprocess
import sys
import tracemalloc
import zipfile
import zlib
from pathlib import Path

import pytest

from klepa_core.processing import documents

BODY = "<w:document xmlns:w='urn:w'><w:body>the lease</w:body></w:document>"
TYPES = "<Types xmlns='urn:t'/>"
DOCTYPE = "<!DOCTYPE d [<!ENTITY a 'aaaa'>]>"


def docx(path, body=BODY, **members):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", TYPES)
        archive.writestr("word/document.xml", body)
        for name, data in members.items():
            archive.writestr(name, data)
    return path


def remade(source, tmp_path):
    target = tmp_path / "made.docx"
    code = documents.main([str(source), str(target)])
    if code:
        return code
    with zipfile.ZipFile(target) as archive:
        return {name: archive.read(name).decode() for name in archive.namelist()}


def test_only_the_text_goes_on(tmp_path):
    more = {
        "word/_rels/document.xml.rels": "<Relationships/>",
        "word/vbaProject.bin": b"macro",
        "word/media/image1.png": b"picture",
        "word/embeddings/oleObject1.bin": b"object",
        "word/embeddings/Sheet.xlsx": b"PK",
    }
    assert remade(docx(tmp_path / "a.docx", **more), tmp_path) == {
        "[Content_Types].xml": TYPES,
        "word/document.xml": BODY,
        "word/_rels/document.xml.rels": "<Relationships/>",
    }


@pytest.mark.parametrize("extra", [f"{DOCTYPE}<d>&a;</d>", "<broken", ""])
def test_a_part_with_a_doctype_or_broken_is_left_out(tmp_path, extra):
    """The list of files in an odt that macOS writes declares one."""
    made = remade(docx(tmp_path / "a.docx", **{"META-INF/manifest.xml": extra}), tmp_path)
    assert set(made) == {"[Content_Types].xml", "word/document.xml"}


def test_a_text_with_a_doctype_does_not_go_on(tmp_path):
    assert set(remade(docx(tmp_path / "a.docx", body=f"{DOCTYPE}<d>&a;</d>"), tmp_path)) == {"[Content_Types].xml"}


def test_a_damaged_part_does_not_take_the_text_with_it(tmp_path):
    path = docx(tmp_path / "a.docx")
    with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/styles.xml", "<s>" + "style " * 500 + "</s>")
        at = archive.getinfo("word/styles.xml").header_offset + 30 + len("word/styles.xml")
    data = bytearray(path.read_bytes())
    data[at : at + 12] = b"\xff" * 12
    path.write_bytes(data)
    assert set(remade(path, tmp_path)) == {"[Content_Types].xml", "word/document.xml"}


@pytest.mark.parametrize("name", ["word/styles.xml", "mimetype"])
@pytest.mark.parametrize("packing", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_a_part_packed_as_no_office_packs_stays_out(tmp_path, packing, name):
    """Python unpacks these two without a limit, whatever number of bytes is asked for."""
    path = docx(tmp_path / "a.docx")
    with zipfile.ZipFile(path, "a", packing) as archive:
        archive.writestr(name, "<s/>")
    assert set(remade(path, tmp_path)) == {"[Content_Types].xml", "word/document.xml"}


def test_the_text_may_have_another_name_and_a_path_out_stays_out(tmp_path):
    with zipfile.ZipFile(tmp_path / "a.docx", "w") as archive:
        for name in ("[Content_Types].xml", "_rels/.rels", "Word/Main.XML", "../../out.xml", "/tmp/out.xml"):
            archive.writestr(name, "<d/>")
    assert set(remade(tmp_path / "a.docx", tmp_path)) == {"[Content_Types].xml", "_rels/.rels", "Word/Main.XML"}


def test_what_unpacks_into_too_much_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(documents, "MAX_TOTAL_BYTES", 10_000)
    big = "<d>" + " " * 20_000 + "</d>"
    assert remade(docx(tmp_path / "a.docx", body=big), tmp_path) == documents.TOO_LARGE
    assert remade(docx(tmp_path / "b.docx", **{"word/media/big.png": big}), tmp_path)["word/document.xml"] == BODY
    monkeypatch.setattr(documents, "MAX_MEMBERS", 5)
    many = {f"word/x{n}.xml": "<d/>" for n in range(9)}
    assert remade(docx(tmp_path / "c.docx", **many), tmp_path) == documents.TOO_LARGE


@pytest.mark.parametrize("name", ["word/document.xml", "mimetype"])
def test_a_zip_that_lies_about_a_size_costs_no_memory(tmp_path, name):
    """The size and the checksum stand in the zip in the sender's hand: here both are of the first 100 bytes, and the
    member goes on for 100 MB."""
    real = b"<d>" + b" " * (100 << 20)
    path = tmp_path / "a.docx"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", TYPES)
        archive.writestr(name, real)
        told = archive.getinfo(name)
    lie = struct.pack("<I", zlib.crc32(real[:100])), struct.pack("<I", 100)
    data = path.read_bytes()
    for true, false in zip((struct.pack("<I", told.CRC), struct.pack("<I", len(real))), lie, strict=True):
        assert data.count(true) == 2  # beside the member, and in the list
        data = data.replace(true, false)
    path.write_bytes(data)
    tracemalloc.start()
    try:
        made = remade(path, tmp_path)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(made.get(name, "")) <= 100
    assert peak < 10 << 20


def test_what_is_no_document(tmp_path):
    (tmp_path / "text.docx").write_text("PK, but no zip")
    with zipfile.ZipFile(tmp_path / "other.docx", "w") as archive:
        archive.writestr("holiday/photo.xml", "<d/>")
    for name in ("text.docx", "other.docx"):
        assert remade(tmp_path / name, tmp_path) == documents.NOT_A_DOCUMENT


@pytest.mark.skipif(sys.platform != "darwin", reason="textutil is macOS's")
@pytest.mark.parametrize("kind", ["docx", "odt"])
def test_textutil_reads_the_same_text_from_it(tmp_path, kind):
    text = "Lease of the flat\nRent 400 EUR, \u0430\u0440\u0435\u043d\u0434\u0430\n"
    (tmp_path / "a.txt").write_text(text, encoding="utf-8")
    source, made, back = tmp_path / f"a.{kind}", tmp_path / f"made.{kind}", tmp_path / "back.txt"

    def textutil(to, output, given):
        run = ["/usr/bin/textutil", "-convert", to, "-inputencoding", "UTF-8", "-encoding", "UTF-8"]
        subprocess.run([*run, "-output", output, given], check=True)

    textutil(kind, source, tmp_path / "a.txt")
    assert documents.main([str(source), str(made)]) == 0
    textutil("txt", back, made)
    assert Path(back).read_text(encoding="utf-8") == text
