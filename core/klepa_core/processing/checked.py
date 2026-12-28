"""What a file from a mail really is (#986): by its first bytes. A stranger chose its name, so the name alone decides
nothing, and a file whose bytes and name disagree is not opened. Core looks at the first bytes only, and unpacks and
parses nothing: that is for the readers, in their sandbox. This is no search for viruses, and says so nowhere."""

from __future__ import annotations

import re
from pathlib import Path

LOOKED_AT = 4096
_PDF_WITHIN = 1024  # as poppler has it: some programs write something before it
_ZIP, _OLE, _RTF = b"PK\x03\x04", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", b"{\\rtf"
_IN_A_ZIP = {".docx": "document", ".odt": "document", ".xlsx": "sheet", ".ods": "sheet"}
_TEXTS = frozenset({".txt", ".csv"})
_PICTURES = frozenset({".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".gif", ".webp", ".heic", ".heif"})


def _endings(names: str) -> frozenset[str]:
    return frozenset(names.split())


_PROGRAMS = _endings(
    ".app .bat .bin .cmd .com .command .cpl .deb .dll .dmg .exe .hta .iso .jar .js .jse .lnk .msi .pkg .ps1 "
    ".py .reg .rpm .scpt .scr .sh .vbe .vbs .workflow .wsf .apk"
)
_RECORDINGS = _endings(".aac .avi .flac .m4a .m4v .mkv .mov .mp3 .mp4 .oga .ogg .opus .wav .webm .wma .wmv")
_ARCHIVES = _endings(".zip .rar .7z .tar .gz .tgz .bz2 .tbz2 .xz .txz .zst")
# names that say what the file is, and that nothing here opens
_OTHERS = _endings(
    ".docm .dotm .eml .htm .html .ics .key .mht .mhtml .msg .numbers .odp .p7m .p7s .pages .pkpass .pps .ppsx "
    ".ppt .pptm .pptx .svg .vcf .xls .xlsb .xlsm .xltm .xml"
)
_MACH_O = (
    b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf",
)  # fmt: skip
_PACKED = (b"Rar!\x1a\x07", b"7z\xbc\xaf\x27\x1c", b"\x1f\x8b", b"BZh", b"\xfd7zXZ\0", b"\x28\xb5\x2f\xfd")
_HTML = re.compile(rb"\s*(?:\xef\xbb\xbf)?\s*<(?:!doctype\s+html|html|head|body|meta)\b", re.IGNORECASE)
_XML = re.compile(rb"(?:\xef\xbb\xbf)?\s*(?:<\?xml\b|mime-version:)", re.IGNORECASE)
_HEIF = (b"heic", b"heix", b"heim", b"heis", b"hevc", b"mif1", b"msf1")


class Unwanted(Exception):
    """It is not opened. `why`: archive, program, password, password_or_old, mismatch, recording or unknown;
    of a file that would be kept also old_format, active or unreadable (`Readers.keepable`)."""

    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


def kind_of(path: Path, name: str) -> tuple[str, str]:
    """Which reader reads it (pdf, document, sheet, text, or image, which none reads yet), and the ending the reader is
    to have it by. Unwanted otherwise."""
    with path.open("rb") as file:
        head = file.read(LOOKED_AT)
    ending = Path(name).suffix.lower()
    if ending in _PROGRAMS or _program(head):
        raise Unwanted("program")
    if ending in _RECORDINGS:
        raise Unwanted("recording")
    if ending in _ARCHIVES or head.startswith(_PACKED):
        raise Unwanted("archive")
    if ending in _OTHERS:
        raise Unwanted("unknown")
    named = ending if ending in {".pdf", ".doc", ".rtf"} | _IN_A_ZIP.keys() | _TEXTS | _PICTURES else ""
    if (found := _fits(head, named) if named else _by_bytes(head)) is None:
        raise Unwanted("mismatch" if named else "unknown")
    return found


def _fits(head: bytes, ending: str) -> tuple[str, str] | None:
    """What it is, when its bytes are what its name says."""
    if ending in _IN_A_ZIP:
        if head.startswith(_OLE):  # a password makes it one of these, and so does an old file under a new name
            raise Unwanted("password_or_old")
        return (_IN_A_ZIP[ending], ending) if head.startswith(_ZIP) else None
    if ending in _PICTURES:
        return None if _picture(head) is None else ("image", ending)
    if ending in _TEXTS:
        other = head.startswith((b"%PDF-", _ZIP, _OLE, _RTF)) or _picture(head) is not None
        wide = head.startswith((b"\xff\xfe", b"\xfe\xff"))
        return None if other or (b"\0" in head and not wide) else ("text", ending)
    if ending == ".pdf":
        return ("pdf", ending) if b"%PDF-" in head[:_PDF_WITHIN] else None
    # Word opens all of these under the name .doc, and so does textutil, which goes by the bytes
    if ending == ".doc" and head.startswith(_ZIP):  # a newer one under the old name, most likely: its reader finds out
        return "document", ".docx"
    if ending == ".doc" and _XML.match(head):  # Word writes these too, and nothing here reads them
        raise Unwanted("unknown")
    good = head.startswith(_RTF) or (ending == ".doc" and (head.startswith(_OLE) or _HTML.match(head) is not None))
    return ("document", ending) if good else None


def _by_bytes(head: bytes) -> tuple[str, str] | None:
    """A file whose name says nothing."""
    if head.startswith(b"%PDF-"):
        return "pdf", ".pdf"
    if head.startswith(_RTF):
        return "document", ".rtf"
    if (picture := _picture(head)) is not None:
        return "image", picture
    if head.startswith(_ZIP):
        raise Unwanted("archive")
    return None


def _program(head: bytes) -> bool:
    return (head.startswith(b"MZ") and b"\0" in head[:64]) or head.startswith((b"#!", b"\x7fELF", *_MACH_O))


def _picture(head: bytes) -> str | None:
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if head.startswith((b"II*\0", b"MM\0*")):
        return ".tif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[4:8] == b"ftyp" and head[8:12] in _HEIF:
        return ".heic"
    return ".bmp" if head.startswith(b"BM") and b"\0" in head[2:14] else None
