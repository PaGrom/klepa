"""What may be kept of a mail (#986): stricter than what is opened for one answer, for a person may open the copy."""

import asyncio
import dataclasses
import io
import shutil
import zipfile
from pathlib import Path

import pytest

from fakereaders import PlainRunner, processing_config
from klepa_core.processing.checked import Unwanted
from klepa_core.processing.readers import Readers
from klepa_core.processing.sandbox import Sandbox, sandbox_available, sandbox_for

JPEG, PNG, HEIC = b"\xff\xd8\xff\xe0 photo", b"\x89PNG\r\n\x1a\n photo", b"\0\0\0\x18ftypheic photo"
TYPES = '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">{}</Types>'
RELATION = '<Relationship Id="r1" Type="http://schemas.example/2006/relationships/{}" Target="{}"{}/>'
RELATIONS = '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{}</Relationships>'
OUTSIDE = ' TargetMode="External"'


def office(members=(), types="", relations=""):
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", TYPES.format(types))
        archive.writestr("_rels/.rels", RELATIONS.format(""))
        archive.writestr("word/_rels/document.xml.rels", RELATIONS.format(relations))
        archive.writestr("word/document.xml", "<w:document xmlns:w='w'/>")
        for name in members:
            archive.writestr(name, b"data")
    return packed.getvalue()


def odf(*members):
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        archive.writestr("content.xml", "<office:document-content xmlns:office='o'/>")
        for name in members:
            archive.writestr(name, b"data")
    return packed.getvalue()


@pytest.fixture(params=["plain", "sandbox"])
def look(request, tmp_path):
    if request.param == "sandbox" and not sandbox_available():
        pytest.skip("sandbox-exec exists on macOS only")
    runner = PlainRunner() if request.param == "plain" else Sandbox(hidden=(tmp_path / "home",))
    return looker(Readers(processing_config(tmp_path), runner), tmp_path)


def looker(readers, tmp_path):
    def look(name, content):
        job = tmp_path / "job"
        shutil.rmtree(job, ignore_errors=True)
        job.mkdir()
        (tmp_path / "taken").write_bytes(content)
        try:
            return asyncio.run(readers.keepable(tmp_path / "taken", name, job))
        except Unwanted as unwanted:
            return unwanted.why

    look.readers = readers
    return look


@pytest.mark.parametrize(
    ("name", "content", "found"),
    [
        ("a.pdf", b"%PDF-1.7 a ticket", ("pdf", ".pdf")),
        ("a.docx", office(), ("document", ".docx")),
        ("a.doc", office(), ("document", ".docx")),
        ("a.xlsx", office(), ("sheet", ".xlsx")),
        ("a.odt", odf(), ("document", ".odt")),
        ("a.ods", odf("Object 1/content.xml"), ("sheet", ".ods")),
        ("a.txt", b"words", ("text", ".txt")),
        ("a.csv", b"a;b", ("text", ".csv")),
        ("a.jpg", JPEG, ("image", ".jpg")),
        ("a.png", PNG, ("image", ".png")),
        ("a.heic", HEIC, ("image", ".heic")),
    ],
)
def test_what_is_kept(look, name, content, found):
    assert look(name, content) == found


@pytest.mark.parametrize(
    ("name", "content", "why"),
    [
        ("a.rtf", b"{\\rtf1 words}", "old_format"),
        ("a.doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1 words", "old_format"),
        ("a.gif", b"GIF89a photo", "unknown"),
        ("a.exe", b"MZ\0", "program"),
        ("a.zip", b"PK\x03\x04", "archive"),
        ("a.pdf", b"PK\x03\x04", "mismatch"),
    ],
)
def test_what_is_opened_at_most(look, name, content, why):
    assert look(name, content) == why


@pytest.mark.parametrize(
    ("content", "why"),
    [
        (b"%PDF-1.7 SCRIPT", "active"),
        (b"%PDF-1.7 a page PAGEBREAK SCRIPT", "active"),
        (b"%PDF-1.7 LOCKED", "password"),
        (b"%PDF-1.7 BROKEN", "unreadable"),
        (b"%PDF-1.7 OTHERWISE", "unreadable"),
        (b"%PDF-1.7 NOPRINT", ("pdf", ".pdf")),
    ],
)
def test_a_pdf_is_looked_into(look, content, why):
    assert look("a.pdf", content) == why


@pytest.mark.parametrize(
    "content",
    [
        office(["word/vbaProject.bin"]),
        office(["word/VBAPROJECT.BIN"]),
        office(["word/embeddings/oleObject1.bin"]),
        office(["xl/activeX/activeX1.xml"]),
        office(types='<Override PartName="/a" ContentType="application/vnd.ms-word.document.macroEnabled.main+xml"/>'),
        office(relations=RELATION.format("attachedTemplate", "http://192.0.2.1/a.dotm", OUTSIDE)),
        office(relations=RELATION.format("oleObject", "file://192.0.2.1/a", OUTSIDE)),
        office(relations=RELATION.format("image", "http://192.0.2.1/seen.png", OUTSIDE)),
        office(relations=RELATION.format("attachedTemplate", "http://a.example", ' TargetMode="external"')),
        *(
            office(["word/media/o1.bin"], relations=RELATION.format(kind, "media/o1.bin", ""))
            for kind in ("oleObject", "package", "aFChunk", "control", "vbaProject", "subDocument")
        ),
        odf("Basic/Standard/Module1.xml"),
        odf("Scripts/python/a.py"),
    ],
)
def test_an_office_file_that_does_something(look, content):
    assert look("a.docx" if b"mimetype" not in content else "a.odt", content) == "active"


def test_links_in_it_are_no_reason(look):
    link = RELATION.format("hyperlink", "https://a.example", OUTSIDE) + RELATION.format("styles", "styles.xml", "")
    assert look("a.docx", office(["word/media/image1.png"], relations=link)) == ("document", ".docx")


def test_an_office_file_that_cannot_be_looked_through(look):
    much = io.BytesIO()
    with zipfile.ZipFile(much, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", b" " * (70 << 20))
    assert look("a.docx", much.getvalue()) == "unreadable"
    assert look("a.docx", b"PK\x03\x04 cut off") == "unreadable"
    twice = io.BytesIO(office())
    with pytest.warns(UserWarning, match="Duplicate"), zipfile.ZipFile(twice, "a") as archive:
        archive.writestr("word/_rels/document.xml.rels", RELATIONS.format(""))
    assert look("a.docx", twice.getvalue()) == "unreadable"
    assert look("a.docx", odf()[:-30]) == "unreadable"
    entities = office().replace(b"nothing", b"")
    broken = io.BytesIO(entities)
    with zipfile.ZipFile(broken, "a") as archive:
        archive.writestr("word/_rels/footer.xml.rels", "<!DOCTYPE a [<!ENTITY b 'c'>]><a>&b;</a>")
    assert look("a.docx", broken.getvalue()) == "unreadable"


def test_without_the_program_no_pdf_is_kept(look, tmp_path):
    readers = look.readers
    readers.processing = dataclasses.replace(readers.processing, pdfinfo=tmp_path / "none")
    assert look("a.pdf", b"%PDF-1.7 a ticket") == "unreadable"


SECOND_PAGE_SCRIPT = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R 4 0 R]/Count 2>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 9 9]>>endobj\n"
    b"4 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 9 9]/AA<</O<</S/JavaScript/JS(app.alert\\(1\\))>>>>>>endobj\n"
    b"trailer<</Root 1 0 R/Size 5>>\n%%EOF"
)


@pytest.mark.skipif(
    not (sandbox_available() and shutil.which("pdfinfo")), reason="the real pdfinfo, in the readers' sandbox"
)
def test_the_real_pdfinfo_looks_at_every_page(tmp_path):
    processing = dataclasses.replace(processing_config(tmp_path), pdfinfo=Path(str(shutil.which("pdfinfo"))))
    look = looker(Readers(processing, sandbox_for(processing, ())), tmp_path)
    assert look("a.pdf", SECOND_PAGE_SCRIPT) == "active"
    assert look("a.pdf", SECOND_PAGE_SCRIPT.replace(b"/JavaScript/JS", b"/Named/N/Print/X")) == ("pdf", ".pdf")
