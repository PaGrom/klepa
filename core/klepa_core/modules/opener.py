"""The text of a file from a mail (#986, step 1). The mail module fetches the file and hands it over (`files.py`), Core
looks at what it really is (`processing/checked.py`), and the readers read it in their sandbox, which has no network.
The file is gone as soon as it is read. Its text stays in Core's memory a while, so that a long one is given in parts
without a second fetch; what comes of it is a stranger's words, and the hub gives and counts them as such."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..processing.checked import Unwanted, kind_of
from ..processing.readers import Pages, ReaderFailed, ReaderMissing, Readers
from ..processing.removal import remove
from ..processing.sandbox import ProcessingStopped
from .process import Answer

FILES_A_TURN = 5
PART_CHARS = 10_000
NAME_CHARS = 80
KEPT_SECONDS = 900.0
MOST_KEPT = 20
LEFT = " It is still in the mail."
PICTURE = "It is a picture, or a scan without text: Klepa cannot read these from a mail yet." + LEFT
NO_READER = "Klepa cannot read this kind of file on this Mac." + LEFT
TOO_LONG = "It took too long to read." + LEFT
TOO_MANY = f"{FILES_A_TURN} files are the most for one answer. Say which are left."
WHY = {
    "archive": "It is an archive: Klepa does not open these.",
    "program": "It is a program, or passes for a file it is not: Klepa does not open it. Say that it may be harmful.",
    "password": "It has a password, so it cannot be read.",
    "password_or_old": "It has a password, or is an old Office file under a new name, so it cannot be read.",
    "mismatch": "What is in it is not what its name says, so Klepa does not open it. Say that it may be harmful.",
    "recording": "It is a recording: Klepa does not listen to these from a mail.",
    "unknown": "Klepa does not open this kind of file.",
}

Fetch = Callable[[Path], Awaitable[Answer]]


@dataclass
class _Text:
    parts: list[str]
    head: str
    at: float


class Opener:
    def __init__(self, readers: Readers, jobs_dir: Path, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.readers, self.jobs_dir, self.clock = readers, jobs_dir, clock
        self._texts: dict[tuple[str, str, str, int], _Text] = {}
        self._fetched: dict[tuple[str, str], tuple[float, set[tuple[str, int]]]] = {}

    async def open(
        self, person_id: str, attempt: str, args: Mapping[str, Any], fetch: Fetch, deadline: float
    ) -> Answer:
        """One part of the file's text, or why there is none. `fetch` has the module bring the file to the path it is
        given; `deadline`, by the event loop's clock, is for all of it."""
        self.forget()
        mail, number, part = str(args["id"]).strip(), int(args["number"]), int(args.get("part", 1))
        key = (person_id, attempt, mail, number)
        text = self._texts.get(key)
        if text is None:
            if not self.admits(person_id, attempt, mail, number):
                return _no(TOO_MANY)

            async def counted(target: Path) -> Answer:
                answer = await fetch(target)
                if answer.error:
                    self.gives_back(person_id, attempt, mail, number)
                return answer

            got = await self._read(counted, deadline)
            if isinstance(got, Answer):
                return got
            while len(self._texts) >= MOST_KEPT:
                del self._texts[next(iter(self._texts))]
            text = self._texts[key] = got
        count = len(text.parts)
        if not 1 <= part <= count:
            return _no(f"The file has {count} part{'s' if count > 1 else ''}.")
        where = f"\nThis is part {part} of {count}." if count > 1 else ""
        return Answer(f"{text.head}{where}\n\n{text.parts[part - 1]}", error=False)

    def admits(self, person_id: str, attempt: str, mail: str, number: int) -> bool:
        """Counts the file among those of this turn, once however often it is asked for."""
        _, fetched = self._fetched.setdefault((person_id, attempt), (self.clock(), set()))
        if (mail, number) not in fetched and len(fetched) >= FILES_A_TURN:
            return False
        fetched.add((mail, number))
        return True

    def gives_back(self, person_id: str, attempt: str, mail: str, number: int) -> None:
        """None came."""
        if (turn := self._fetched.get((person_id, attempt))) is not None:
            turn[1].discard((mail, number))

    @contextlib.asynccontextmanager
    async def folder(self) -> AsyncIterator[Path]:
        """For one file, and gone with it."""
        job = self.jobs_dir / f"mail-{secrets.token_hex(8)}"
        job.mkdir(mode=0o700)
        try:
            yield job
        finally:
            await asyncio.shield(asyncio.to_thread(_removed, job))

    def forget(self) -> None:
        """What is older than KEPT_SECONDS. The hub calls it with every look, so that it goes with no later call too."""
        now = self.clock()
        for key in [key for key, text in self._texts.items() if now - text.at > KEPT_SECONDS]:
            del self._texts[key]
        for turn in [turn for turn, (at, _) in self._fetched.items() if now - at > KEPT_SECONDS]:
            del self._fetched[turn]

    async def _read(self, fetch: Fetch, deadline: float) -> _Text | Answer:
        async with self.folder() as job:
            answer = await fetch(job / "taken")
            if answer.error or answer.file is None:
                return answer if answer.error else _no("The file could not be fetched." + LEFT)
            name = answer.file.get("name", "")
            try:
                kind, ending = await asyncio.to_thread(kind_of, job / "taken", name)
                if kind == "image":
                    return _no(PICTURE)
                if kind in self.readers.unavailable():
                    return _no(NO_READER)
                source = (job / "taken").rename(job / f"original{ending}")
                (job / "read").mkdir(mode=0o700)
                async with asyncio.timeout_at(deadline):
                    pages = await self.readers.read(kind, source, job / "read")
            except Unwanted as unwanted:
                return _no(WHY[unwanted.why] + LEFT)
            except ReaderFailed as failed:
                return _no((WHY["password"] if failed.reason == "password" else "It cannot be read.") + LEFT)
            except ReaderMissing:
                return _no(NO_READER)
            except (TimeoutError, ProcessingStopped):
                return _no(TOO_LONG)
            return self._text(name, pages)

    def _text(self, name: str, pages: Pages) -> _Text | Answer:
        text = "\n\n".join(page for page in (page.strip() for page in pages.texts) if page)
        if not text:
            return _no(PICTURE if pages.scan_pages else "There is no text in it." + LEFT)
        shown = " ".join("".join(char if char.isprintable() else " " for char in name).split())[:NAME_CHARS]
        head = f"File: {shown or 'no name'}"
        if pages.scan_pages:
            pictures = _pages(pages.scan_pages)
            head += f"\nNot read, or not all of it, as they are pictures: {pictures} of {len(pages.texts)}."
        if pages.note and not pages.scan_pages:
            head += f"\nNote: {pages.note}."
        parts = [text[at : at + PART_CHARS] for at in range(0, len(text), PART_CHARS)]
        return _Text(parts, head, self.clock())


def _pages(numbers: Collection[int], most: int = 10) -> str:
    shown = sorted(numbers)[:most]
    more = f" and {len(numbers) - most} more" if len(numbers) > most else ""
    return f"page{'s' if len(numbers) > 1 else ''} {', '.join(map(str, shown))}{more}"


def _no(text: str) -> Answer:
    return Answer(text, error=True)


def _removed(job: Path) -> None:
    """What cannot be removed now goes at Core's next start (`Worker.sweep`)."""
    with contextlib.suppress(OSError):
        remove(job)
