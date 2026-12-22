"""#126: pages cut out of a large PDF into a PDF of their own ("the ticket from the package").

A lossless copy by poppler's pdfseparate and pdfunite, in the readers' sandbox. The cut is a record Core made from its
source (`derived_from`), so it takes the source's space and withholding and follows it as the source's space changes.
Its twin key names the source and the pages, so the same cut asked again is the record already made. Its pages'
texts are copied from the source's; a page the model has not read yet is queued for reading on the cut too. Like
every record Core makes, it is never queued for extraction: its facts stay on the source.
"""

from __future__ import annotations

import asyncio
import re
import shutil
import sqlite3
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ..evidence import DerivedRefused, EvidenceStore
from ..gatekeeper.outbox import UPLOAD_MAX_BYTES
from ..processing.readers import ReaderFailed, ReaderMissing, TooLarge
from ..processing.sandbox import ProcessingStopped
from .pictures import Pictures

MAX_PAGES = 50
CUTTERS = 2  # cuts made at once: each is up to 51 runs of the sandbox, and another waits within its own time
CUT_SECONDS = 25.0  # the whole copy, while the model waits: under the MCP shim's 30 s, as pictures.VIEW_SECONDS
SEND_MAX_BYTES = UPLOAD_MAX_BYTES  # what the outbox sends at all
_RANGE = re.compile(r"\s*(\d+)\s*(?:-\s*(\d+)\s*)?")


class CutRefused(Exception):
    """Why no cut was made; its text goes back to the model and never carries a record's content."""


@dataclass(frozen=True)
class CutResult:
    evidence_id: str
    pages: int
    size: int
    existing: bool


def parse_pages(raw: str, total: int) -> list[int]:
    """The pages asked, in the order asked: "3, 5-6, 1", numbers and ranges, each existing and asked once, at most
    50."""
    pages: list[int] = []
    for item in [part for part in str(raw).split(",") if part.strip()]:
        found = _RANGE.fullmatch(item)
        if found is None:
            raise CutRefused(f"pages: {item.strip()} is no page number or range like 3-5")
        first = int(found[1])
        last = first if found[2] is None else int(found[2])
        if last < first:
            raise CutRefused(f"pages: {item.strip()} runs backwards")
        if len(pages) + last - first + 1 > MAX_PAGES:
            raise CutRefused(f"pages: at most {MAX_PAGES} in a cut")
        for page in range(first, last + 1):
            if page < 1 or page > total:
                raise CutRefused(f"pages: no page {page}: the PDF has {total}")
            if page in pages:
                raise CutRefused(f"pages: page {page} twice")
            pages.append(page)
    if not pages:
        raise CutRefused("pages: at least one")
    return pages


def cut_key(source: str, pages: Sequence[int]) -> str:
    return f"cut:{source}:{','.join(map(str, pages))}"


async def _turn(waited: asyncio.Lock | asyncio.Semaphore, deadline: float) -> None:
    """Take it before the deadline, or refuse the cut."""
    try:
        async with asyncio.timeout(deadline - time.monotonic()):
            await waited.acquire()
    except TimeoutError:
        raise CutRefused("other PDFs are being cut: try again in a moment") from None


class Cutter:
    def __init__(self, conn: sqlite3.Connection, store: EvidenceStore, pictures: Pictures) -> None:
        self.conn = conn
        self.store = store
        self.pictures = pictures
        self._making: dict[str, asyncio.Lock] = {}  # the same cut asked twice at once is made once
        self._slots = asyncio.Semaphore(CUTTERS)

    async def cut(
        self,
        source: sqlite3.Row,
        pages: Sequence[int],
        title: str,
        *,
        person_id: str,
        chat_id: int,
        message_id: int,
    ) -> CutResult:
        """The cut of `source`'s `pages`, made once. The caller has checked that the person may see the source."""
        key = cut_key(str(source["id"]), pages)
        existing = self.store.by_ingest_key(key)
        if existing is not None and existing["space_id"] not in ("shared", f"personal:{person_id}"):
            key = f"{key}:{person_id}"  # another's, not in the family's space yet: its title is theirs (#470)
        deadline = time.monotonic() + CUT_SECONDS  # both waits and the cut itself: the shim waits no longer
        making = self._making.setdefault(key, asyncio.Lock())  # kept: a key is a few bytes per cut made
        await _turn(making, deadline)
        try:
            return await self._cut(key, source, pages, title, person_id, chat_id, message_id, deadline)
        finally:
            making.release()

    async def _cut(
        self, key: str, source: sqlite3.Row, pages: Sequence[int], title: str, person_id: str, chat_id: int,
        message_id: int, deadline: float,
    ) -> CutResult:  # fmt: skip
        existing = self.store.by_ingest_key(key)
        if existing is not None:
            self._queue_unread(str(existing["id"]), str(source["id"]), pages)  # a stop may have cut it off before
            return CutResult(str(existing["id"]), len(pages), int(existing["size"] or 0), True)
        original = self.store.incoming_dir / str(source["incoming_path"])
        folder = self.pictures.jobs_dir / f"cut-{uuid.uuid4().hex}"
        await _turn(self._slots, deadline)
        try:
            folder.mkdir(mode=0o700, parents=True)
            data = await self.pictures.readers.cut(  # type: ignore[attr-defined]
                original, list(pages), folder, max_bytes=SEND_MAX_BYTES, deadline=deadline
            )
        except TooLarge as exc:
            raise CutRefused(
                f"the cut is {exc.size} bytes; at most {SEND_MAX_BYTES} can be sent: take fewer pages"
            ) from None
        except ProcessingStopped:  # past its time or its folder's limits: a huge PDF
            raise CutRefused("the cut took too long: take fewer pages") from None
        except ReaderFailed:
            if time.monotonic() >= deadline:  # "had no time left" between two steps: no broken PDF
                raise CutRefused("the cut took too long: take fewer pages") from None
            raise CutRefused("that PDF is locked or broken: its pages cannot be copied") from None
        except (ReaderMissing, OSError):  # poppler gone (an upgrade), or the original's file unreadable
            raise CutRefused("PDFs cannot be cut right now") from None
        finally:
            self._slots.release()
            shutil.rmtree(folder, ignore_errors=True)
        texts = [self._text(str(source["id"]), page) for page in pages]
        try:
            row = await self.store.ingest_derived(
                key,
                space_id=str(source["space_id"]),
                person_id=person_id,
                chat_id=chat_id,
                message_id=message_id,
                name=_name(title, source),
                mime="application/pdf",
                data=data,
                sources=[str(source["id"])],
                texts=texts,
                album_quiet=self.pictures.album_quiet,
            )
        except DerivedRefused:  # it moved to another's space while it was cut
            raise CutRefused("no such record") from None
        self._queue_unread(str(row["id"]), str(source["id"]), pages)
        return CutResult(str(row["id"]), len(pages), len(data), False)

    def _queue_unread(self, made: str, source: str, pages: Sequence[int]) -> None:
        """A page the model has not read on the source is read on the cut too (the reader queues `scan_page`). A
        scan's own few letters (a page number) are no reading: unread is no text the model saved."""
        unread = {
            int(found[0])
            for found in self.conn.execute(
                "SELECT s.page FROM scan_page s WHERE s.evidence_id = ? AND NOT EXISTS (SELECT 1 FROM evidence_text t "
                "WHERE t.evidence_id = s.evidence_id AND t.page = s.page AND t.saved_by_reading IS NOT NULL)",
                (source,),
            )
        }
        self.conn.executemany(
            "INSERT OR IGNORE INTO scan_page(evidence_id, page) VALUES (?, ?)",
            [(made, n) for n, page in enumerate(pages, 1) if page in unread],
        )

    def _text(self, source: str, page: int) -> str:
        found = self.conn.execute(
            "SELECT text FROM evidence_text WHERE evidence_id = ? AND page = ?", (source, page)
        ).fetchone()
        return "" if found is None else str(found["text"])


def _name(title: str, source: sqlite3.Row) -> str:
    """The cut's file name: the model's title, else the source's name with "(part)"."""
    base = " ".join(title.split())[:80].strip(" .")
    if not base:
        original = Path(str(source["original_name"] or source["disk_name"] or "document")).stem
        base = f"{original} (part)"
    return base if base.lower().endswith(".pdf") else f"{base}.pdf"
