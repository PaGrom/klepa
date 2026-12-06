"""An archive's table of contents as text (part c of #137): a ZIP or tar archive, listed, never unpacked.

Core runs this module as a reader of its own, in the sandbox like any other:
`python -I -m klepa_core.processing.archives <input> <output>`. It needs nothing but the standard library.

Only the archive's own index is read: a ZIP's central directory, a tar's headers (a compressed tar is decompressed as a
stream to reach them). No member's bytes are ever read or written, so nothing in the archive can unpack into
gigabytes or land outside the job's folder. Page 1 sums the archive up (what kinds of files, how many, which dates,
which folders); the pages after it list its members, one a line, so that search finds a name inside. The listing stops
after MAX_ENTRIES members and before Core's limit of one original's text.
"""

from __future__ import annotations

import sys
import tarfile
import zipfile
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, date, datetime

MAX_ENTRIES = 10_000
MAX_OUTPUT_BYTES = 2_000_000  # what Core keeps of one original's text (readers.MAX_TEXT_BYTES)
LINES_PER_PAGE = 200
TOP_FOLDERS = 10
NOT_AN_ARCHIVE = 3  # exit codes
TOO_LARGE = 4
_KINDS = {
    "photo": {".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif", ".webp", ".tif", ".tiff", ".bmp", ".raw", ".dng"},
    "video": {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".3gp", ".webm"},
    "audio": {".mp3", ".m4a", ".ogg", ".wav", ".aac", ".flac", ".opus"},
    "document": {".pdf", ".doc", ".docx", ".rtf", ".odt", ".txt", ".md", ".xlsx", ".xls", ".ods", ".csv", ".pages"},
}
_PLURAL = {"photo": "photos", "video": "videos", "audio": "audio files", "document": "documents", "other": "others"}


class _Entry:
    __slots__ = ("name", "size", "when")

    def __init__(self, name: str, size: int, when: date | None) -> None:
        self.name, self.size, self.when = name, size, when


def _one_line(name: str) -> str:
    """A member's name as one line of text: no control character, no line or page break of any kind."""
    return "".join(" " if ch in "\t\f\v\x85\u2028\u2029" or ord(ch) < 32 or ord(ch) == 127 else ch for ch in name)


def _zip(path: str) -> tuple[str, Iterator[_Entry], bool]:
    archive = zipfile.ZipFile(path)  # closed by the entries it yields
    encrypted = any(info.flag_bits & 1 for info in archive.infolist())

    def entries() -> Iterator[_Entry]:
        with archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                try:
                    when: date | None = date(*info.date_time[:3])
                except ValueError:
                    when = None
                yield _Entry(info.filename, info.file_size, when)

    return "ZIP", entries(), encrypted


def _tar(path: str) -> tuple[str, Iterator[_Entry], bool]:
    archive = tarfile.open(path, mode="r:*")  # noqa: SIM115 (closed by the entries it yields)

    def entries() -> Iterator[_Entry]:
        with archive:
            for info in archive:  # headers only: the members' data is skipped, never extracted
                if not info.isfile():
                    continue
                when = datetime.fromtimestamp(info.mtime, UTC).date() if info.mtime > 0 else None
                yield _Entry(info.name, info.size, when)

    return "tar", entries(), False


def _kind(name: str) -> str:
    suffix = "." + name.rsplit(".", 1)[-1].lower() if "." in name.rsplit("/", 1)[-1] else ""
    return next((kind for kind, suffixes in _KINDS.items() if suffix in suffixes), "other")


def _size(n: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024  # type: ignore[assignment]
    return str(n)


def summarise(fmt: str, entries: list[_Entry], total: int, encrypted: bool) -> str:
    kinds = Counter(_kind(entry.name) for entry in entries)
    folders = Counter(entry.name.split("/", 1)[0] for entry in entries if "/" in entry.name)
    dates = sorted(entry.when for entry in entries if entry.when is not None)
    lines = [f"{fmt} archive: {total} file{'' if total == 1 else 's'}, {_size(sum(e.size for e in entries))} unpacked"]
    parts = [f"{count} {kind if count == 1 else _PLURAL[kind]}" for kind, count in kinds.most_common()]
    if parts:
        lines.append("Kinds: " + ", ".join(parts))
    if dates:
        lines.append(f"Dates: {dates[0].isoformat()} to {dates[-1].isoformat()}")
    if folders:
        top = ", ".join(f"{_one_line(name)} ({count})" for name, count in folders.most_common(TOP_FOLDERS))
        lines.append(f"Folders: {top}")
    if encrypted:
        lines.append("Its files are encrypted; their names are not.")
    if total > len(entries):
        lines.append(f"There are {total} files; only the first {len(entries)} are listed.")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    source, target = argv
    try:
        if zipfile.is_zipfile(source):
            fmt, found, encrypted = _zip(source)
        elif tarfile.is_tarfile(source):
            fmt, found, encrypted = _tar(source)
        else:
            return NOT_AN_ARCHIVE
        entries: list[_Entry] = []
        total = 0
        for entry in found:
            total += 1
            if len(entries) < MAX_ENTRIES:
                entries.append(entry)
    except (zipfile.BadZipFile, tarfile.TarError, OSError, EOFError, ValueError):
        return NOT_AN_ARCHIVE
    pages = [summarise(fmt, entries, total, encrypted)]
    lines = [f"{_one_line(e.name)}\t{e.size}\t{e.when.isoformat() if e.when else ''}".rstrip("\t") for e in entries]
    pages += ["\n".join(lines[at : at + LINES_PER_PAGE]) for at in range(0, len(lines), LINES_PER_PAGE)]
    data = "\f".join(pages).encode("utf-8")
    with open(target, "wb") as out:
        out.write(data[: MAX_OUTPUT_BYTES + 1])  # one byte past Core's limit: Core then says it was cut
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
