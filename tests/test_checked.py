"""What a file from a mail really is (#986): by its first bytes, and by its name only where both agree."""

import pytest

from klepa_core.processing.checked import Unwanted, kind_of

PDF = b"%PDF-1.7\n..."
ZIP = b"PK\x03\x04...."
OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 600
RTF = b"{\\rtf1 hello}"
JPEG, PNG = b"\xff\xd8\xff\xe0....", b"\x89PNG\r\n\x1a\n...."
HEIC, WEBP, TIFF = b"\0\0\0\x18ftypheic....", b"RIFF\0\0\0\0WEBPVP8 ", b"II*\0...."


def kind(tmp_path, data, name):
    (tmp_path / "taken").write_bytes(data)
    return kind_of(tmp_path / "taken", name)


@pytest.mark.parametrize(
    ("data", "name", "found"),
    [
        (PDF, "offer.pdf", ("pdf", ".pdf")),
        (PDF, "OFFER.PDF", ("pdf", ".pdf")),
        (b"\r\n" * 100 + PDF, "offer.pdf", ("pdf", ".pdf")),  # some programs write something before it
        (PDF, "offer", ("pdf", ".pdf")),
        (PDF, "invoice 12.2026", ("pdf", ".pdf")),
        (PDF, "", ("pdf", ".pdf")),
        (ZIP, "a.docx", ("document", ".docx")),
        (ZIP, "a.odt", ("document", ".odt")),
        (ZIP, "a.xlsx", ("sheet", ".xlsx")),
        (ZIP, "a.ods", ("sheet", ".ods")),
        (OLE, "a.doc", ("document", ".doc")),
        (RTF, "a.rtf", ("document", ".rtf")),
        (RTF, "a.doc", ("document", ".doc")),
        (ZIP, "a.doc", ("document", ".docx")),  # the reader finds out whether it is one
        (RTF, "letter", ("document", ".rtf")),
        (b"\n<html><body>x", "a.doc", ("document", ".doc")),
        (b"<!DOCTYPE html><p>x", "a.doc", ("document", ".doc")),
        (b"one;two\r\n", "a.csv", ("text", ".csv")),
        (b"", "a.txt", ("text", ".txt")),
        (b"see %PDF for this", "a.txt", ("text", ".txt")),
        (b"MZ is a sign", "a.txt", ("text", ".txt")),
        ("one".encode("utf-16"), "a.txt", ("text", ".txt")),
        (JPEG, "a.jpg", ("image", ".jpg")),
        (PNG, "scan", ("image", ".png")),
        (HEIC, "a.heic", ("image", ".heic")),
        (WEBP, "a.webp", ("image", ".webp")),
        (TIFF, "a.tif", ("image", ".tif")),
        (PNG, "a.jpg", ("image", ".jpg")),  # a picture is a picture
    ],
)
def test_what_is_opened(tmp_path, data, name, found):
    assert kind(tmp_path, data, name) == found


@pytest.mark.parametrize(
    ("data", "name", "why"),
    [
        (PDF, "a.docx", "mismatch"),
        (PDF, "a.txt", "mismatch"),
        (PDF, "a.jpg", "mismatch"),
        (ZIP, "a.pdf", "mismatch"),
        (JPEG, "a.pdf", "mismatch"),
        (b"plain words", "a.pdf", "mismatch"),
        (b"plain words", "a.docx", "mismatch"),
        (b"plain words", "a.jpg", "mismatch"),
        (b"a\0b\0c", "a.txt", "mismatch"),
        (b"", "a.pdf", "mismatch"),
        (b"MZ\x90\0\x03\0\0\0", "a.pdf", "program"),
        (b"MZ\x90\0\x03\0\0\0", "a.txt", "program"),
        (b"\xcf\xfa\xed\xfe\x07\0\0\x01", "a.docx", "program"),
        (b"\xca\xfe\xba\xbe\0\0\0\x02", "a", "program"),
        (b"\x7fELF\x02", "a.pdf", "program"),
        (b"#!/bin/sh\n", "a.txt", "program"),
        (b"@echo off", "a.bat", "program"),
        (b"alert(1)", "a.JS", "program"),
        (ZIP, "a.jar", "program"),
        (ZIP, "a.zip", "archive"),
        (ZIP, "a", "archive"),
        (b"Rar!\x1a\x07\x01\0", "a.rar", "archive"),
        (b"\x1f\x8b\x08\0", "a.csv", "archive"),
        (b"7z\xbc\xaf\x27\x1c", "a.7z", "archive"),
        (OLE, "a.docx", "password_or_old"),
        (OLE, "a.xlsx", "password_or_old"),
        (OLE, "a.xls", "unknown"),
        (b'<?xml version="1.0"?><w:wordDocument>', "a.doc", "unknown"),
        (b"MIME-Version: 1.0\r\n", "a.doc", "unknown"),
        (b"plain words", "a.doc", "mismatch"),
        (OLE, "a.msg", "unknown"),
        (ZIP, "a.docm", "unknown"),
        (ZIP, "a.xlsm", "unknown"),
        (ZIP, "a.pptx", "unknown"),
        (ZIP, "a.pkpass", "unknown"),
        (b"<html>", "a.html", "unknown"),
        (b"<svg>", "a.svg", "unknown"),
        (b"BEGIN:VCALENDAR", "a.ics", "unknown"),
        (b"From: x", "a.eml", "unknown"),
        (b"plain words", "a", "unknown"),
        (b"ID3\x04", "a.mp3", "recording"),
        (b"\0\0\0\x18ftypmp42", "a.mp4", "recording"),
    ],
)
def test_what_is_not(tmp_path, data, name, why):
    with pytest.raises(Unwanted) as refused:
        kind(tmp_path, data, name)
    assert refused.value.why == why
