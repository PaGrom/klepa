"""A docx or odt made anew with nothing but its text, for textutil to read.

Core runs this module as a reader of its own, in the sandbox like any other:
`python -I -m klepa_core.processing.documents <input> <output>`. It needs nothing but the standard library.

Both formats are a zip of XML. textutil opens whatever such a file holds and unpacks it without a limit, so it never
gets the file itself: it gets a new one, of the XML members unpacked here. What a zip says of a member's size may be
false: the sizes it says are summed up first, and no member is unpacked further than its own. Pictures, macros, embedded
files and anything else that is no XML stay out: the text has none of them. So does a member that is broken, has a
password or declares a DOCTYPE, maybe with entities to expand (an odt's list of files may have one). Which member is the
text is textutil's to find: with that one left out it finds none, and fails.
"""

from __future__ import annotations

import sys
import zipfile

from .sheets import TooLarge, open_member, open_xml

MAX_TOTAL_BYTES = 64 << 20  # of XML; textutil holds all of it in memory, several times over
MAX_MEMBERS = 2000
NOT_A_DOCUMENT = 3  # exit codes
TOO_LARGE = 4
_MARKS = {"[content_types].xml", "_rels/.rels", "content.xml"}  # a docx has the first two, an odt the last


def _kept(name: str) -> bool:
    if name.startswith("/") or ".." in name.split("/"):
        return False
    return name == "mimetype" or name.lower().endswith((".xml", ".rels"))


def _read(archive: zipfile.ZipFile, member: zipfile.ZipInfo) -> bytes:
    """No more than its size was counted with: a read without a number unpacks all of it, however much it is."""
    if member.filename != "mimetype":
        with open_xml(archive, member.filename) as stream:
            return stream.read(member.file_size)
    with open_member(archive, member.filename) as stream:
        return stream.read(min(member.file_size, 200))


def rebuild(source: str, target: str) -> bool:
    """False when it is neither a docx nor an odt."""
    with zipfile.ZipFile(source) as archive:
        members = {member.filename: member for member in archive.infolist()}  # of two by one name, the last
        if not _MARKS & {name.lower() for name in members}:
            return False
        kept = [member for name, member in members.items() if _kept(name)]
        if len(kept) > MAX_MEMBERS or sum(member.file_size for member in kept) > MAX_TOTAL_BYTES:
            raise TooLarge
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as made:
            for member in kept:
                try:
                    data = _read(archive, member)
                except Exception:  # each way of packing breaks in its own way
                    continue
                made.writestr(member.filename, data)
    return True


def main(argv: list[str]) -> int:
    source, target = argv
    try:
        return 0 if rebuild(source, target) else NOT_A_DOCUMENT
    except TooLarge:
        return TOO_LARGE
    except Exception:  # a hostile file has many ways to break a zip
        return NOT_A_DOCUMENT


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
