"""Whether an Office file of a mail does something of its own when it is opened (#986): `python -I -m
klepa_core.processing.office_look <file>`, run by Core in the readers' sandbox. It says "still" or "active". A file with
a macro, an object of another program inside, or a part that comes from elsewhere (a template, a picture, a workbook) is
active; a link that a person may click is none of these. What cannot be looked through ends with an error."""

from __future__ import annotations

import sys
import zipfile
from xml.etree import ElementTree

from .documents import MAX_MEMBERS, MAX_TOTAL_BYTES
from .sheets import TooLarge, open_xml

_ACTIVE_FOLDERS = {"embeddings", "activex"}
# relationships to something with a program of its own, or that another reader opens, wherever in the file it lies
_ACTIVE_RELATIONS = {"oleobject", "package", "afchunk", "control", "vbaproject", "subdocument"}
_ODF_MACROS = {"basic", "scripts"}


def active(path: str) -> bool:
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        read = [one for one in members if one.filename.lower().endswith((".rels", "[content_types].xml"))]
        if len(members) > MAX_MEMBERS or sum(one.file_size for one in read) > MAX_TOTAL_BYTES:
            raise TooLarge
        if len({one.filename.lower() for one in members}) < len(members):
            raise ValueError("two members of one name: each program may take another of them")
        for member in members:
            folders = member.filename.lower().replace("\\", "/").split("/")
            if folders[-1].startswith("vbaproject") or _ACTIVE_FOLDERS & set(folders) or folders[0] in _ODF_MACROS:
                return True
        return any(_says_so(archive, member) for member in read)


def _says_so(archive: zipfile.ZipFile, member: zipfile.ZipInfo) -> bool:
    with open_xml(archive, member.filename) as stream:
        for element in ElementTree.fromstring(stream.read(member.file_size)).iter():
            if "macroenabled" in element.get("ContentType", "").lower():
                return True
            relation = element.get("Type", "").rpartition("/")[2].lower()
            outside = element.get("TargetMode", "").lower() == "external"
            if relation in _ACTIVE_RELATIONS or (outside and relation != "hyperlink"):
                return True
    return False


def main(argv: list[str]) -> int:
    try:
        print("active" if active(argv[0]) else "still")
    except Exception:  # a hostile file has many ways to break a zip
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
