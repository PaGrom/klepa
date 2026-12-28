"""`mail_keep` (#986): a file of a person's mail becomes a paper of theirs. The mail module fetches it, Core looks at
what it really is, and keeps it when a person may open it without harm. Whose it is they say themselves (`whose.py`).
What the model hears of it is in Core's words alone, with nothing of the mail in them."""

from __future__ import annotations

import asyncio
import re
import sqlite3
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .. import papers
from ..called import says_for_all
from ..durable import sha256_of
from ..evidence import EvidenceStore
from ..links.desk import Said
from ..processing.checked import Unwanted
from ..processing.jobs import Jobs
from ..processing.sandbox import ProcessingStopped
from .hub import FILE_SECONDS, ModuleHub
from .opener import LEFT, TOO_LONG, TOO_MANY, WHY, Opener
from .sender import letter
from .whose import Whose, unlinked

KEEPS = True  # everybody with Klepa's mail module has it (#986)
A_DAY = 20
DAY = 86_400.0
NAME_CHARS = 80
GIVEN_CHARS = 40
MESSAGES_KEPT = 200  # which file "for everyone" was of; far more messages than have a turn at a time

MINE = "Kept: it is theirs alone."
ALL = "Kept for all in the family."
ASKED = (
    "Kept. Klepa's own message with two buttons asks them whose it is, so do not ask too. What is in it, its dates "
    "among them, counts once they chose. If they say it in words instead, call mail_keep again with the same id and "
    "number."
)
RECEIPT = " Klepa reads it and asks in a message of her own about a bill that it pays, so do not ask that now."
DEBITED = (
    " Its money is taken by itself: tell them that, with the sum and the day when you know them. Nobody has to pay it, "
    "so no reminder either."
)
BILL = (
    "Kept. Klepa's own message asks them with buttons whether this bill is theirs, so do not ask too. Only a press "
    "counts, no words. Until then do not plan it or remind of it."
)
MUTED = (
    "Not kept: they said that bills of this sender are not theirs. If they ask for it, call mail_keep again with "
    "whose: mine."
)
HERE = "It is here already: "
DAY_FULL = f"{A_DAY} files a day are the most Klepa keeps from a mail." + LEFT
NOT_FETCHED = "The file could not be fetched." + LEFT
REFUSED = {
    **WHY,
    "active": "It holds something that does something by itself when it is opened, so Klepa does not keep it.",
    "unreadable": "It cannot be looked into, so Klepa does not keep it.",
    "old_format": "It is in an old format that Klepa cannot look into, so she does not keep it.",
}
_OFFICE = "application/vnd.openxmlformats-officedocument"
MIMES = {
    ".pdf": "application/pdf",
    ".docx": f"{_OFFICE}.wordprocessingml.document",
    ".xlsx": f"{_OFFICE}.spreadsheetml.sheet",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".jpg": "image/jpeg",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".webp": "image/webp",
}


class Keeper:
    def __init__(
        self,
        hub: ModuleHub,
        opener: Opener,
        evidence: EvidenceStore,
        jobs: Jobs,
        whose: Whose,
        said: Callable[[str, int, int], str | None],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """`said`: what a person surely wrote themselves in the message of that chat and ledger row."""
        self.hub, self.opener, self.evidence, self.jobs, self.whose = hub, opener, evidence, jobs, whose
        self.said, self.clock = said, clock
        self._shared: OrderedDict[int, tuple[str, int]] = OrderedDict()  # message -> the one file its words gave to all
        self._keeping = asyncio.Lock()  # what is decided about one file holds until it is kept

    async def ask(self, person: str, chat_id: int, row_id: int, attempt: str, args: dict[str, Any]) -> Said:
        mail, number = str(args["id"]).strip(), int(args["number"])
        if self._today(person) >= A_DAY:
            return Said(DAY_FULL)
        if not self.opener.admits(person, attempt, mail, number):
            return Said(TOO_MANY)
        deadline = asyncio.get_running_loop().time() + FILE_SECONDS
        async with self.opener.folder() as job:
            taken = job / "taken"
            answer = await self.hub.fetched(person, {"id": mail, "number": number}, taken, deadline)
            if answer.error or answer.file is None:
                self.opener.gives_back(person, attempt, mail, number)
                return Said(NOT_FETCHED)
            try:
                async with asyncio.timeout_at(deadline):
                    (job / "read").mkdir(mode=0o700)
                    name = answer.file.get("name", "")
                    found = await self.opener.readers.keepable(taken, name, job / "read")
            except Unwanted as unwanted:
                return Said(REFUSED[unwanted.why] + LEFT)
            except (TimeoutError, ProcessingStopped):
                return Said(TOO_LONG)
            async with self._keeping:
                return await self._keep(person, chat_id, row_id, (mail, number), args, answer.file, taken, found)

    async def _keep(
        self,
        person: str,
        chat_id: int,
        row_id: int,
        file: tuple[str, int],
        args: Mapping[str, Any],
        told: Mapping[str, str],
        taken: Path,
        found: tuple[str, str],
    ) -> Said:
        reader, ending = found
        says, called = str(args["whose"]), str(args["kind"])
        kind = "other" if called == papers.DEBITED else called
        words = self.said(person, chat_id, row_id) if says == "everyone" else None
        by_word = words is not None and says_for_all(words) and self._shared.get(row_id, file) == file
        digest = await asyncio.to_thread(sha256_of, taken)
        have = papers.already(self.evidence.conn, person, digest)
        if have is not None and papers.waits(self.evidence.conn, str(have["id"])):
            return self._answered(have, says, by_word, row_id, file)
        if have is not None and (have["space_id"] == "shared" or not by_word):
            return Said(HERE + _whose(have))  # what they kept to themselves goes to all by their own words alone
        if self._today(person) >= A_DAY:  # another call kept one meanwhile
            return Said(DAY_FULL)
        written = letter(told.get("headers", ""), self.hub.mail_server(person, file[0]))
        if (
            called in ("bill", papers.DEBITED)
            and says not in ("mine", "everyone")
            and self.whose.muted(person, written.sender)
        ):
            return Said(MUTED)
        shared = None if kind == "bill" else self.whose.decide(person, written.sender, kind, says, by_word)
        space = "shared" if shared else f"personal:{person}"
        row, new = await self.evidence.ingest_mail(
            papers.key_of(person, space, written.message_id, file[1], digest),
            person_id=person,
            space_id=space,
            name=_name(told.get("name", ""), ending),
            mime=MIMES[ending],
            source=taken,
            paper=papers.Paper(
                written.sender, written.display or written.address, written.subject, kind, *_of_a_bill(args)
            ),
            waits=shared is None,
        )
        if not new:
            return Said(HERE + _whose(row))
        self.jobs.add(str(row["id"]), reader)
        if kind == "bill":  # asked about when it is read (bills.py)
            return Said(BILL)
        if shared is None:
            self.whose.ask(str(row["id"]))
        elif shared and by_word:
            self._gave(row_id, file)
        kept = ASKED if shared is None else ALL if shared else MINE
        return Said(kept + _after(called))

    def _answered(self, row: sqlite3.Row, says: str, by_word: bool, row_id: int, file: tuple[str, int]) -> Said:
        """One that waits: only the person's words settle it, whatever the model takes it for this time."""
        evidence_id = str(row["id"])
        paper = self.evidence.conn.execute(
            "SELECT person_id, sender, kind FROM mail_paper WHERE evidence_id = ?", (evidence_id,)
        ).fetchone()
        if paper["kind"] == "bill":
            return Said(BILL)
        if says != "mine" and not by_word:
            self.whose.ask(evidence_id)
            return Said(ASKED + _after(paper["kind"]))
        self.whose.decide(str(paper["person_id"]), paper["sender"], str(paper["kind"]), says, by_word)
        self.whose.settle(evidence_id, by_word, "words")
        if by_word:
            self._gave(row_id, file)
        return Said((ALL if by_word else MINE) + _after(paper["kind"]))

    def _gave(self, row_id: int, file: tuple[str, int]) -> None:
        self._shared[row_id] = file
        while len(self._shared) > MESSAGES_KEPT:
            self._shared.popitem(last=False)

    def _today(self, person: str) -> int:
        found = self.evidence.conn.execute(
            "SELECT COUNT(*) FROM mail_paper WHERE person_id = ? AND created_at > ?", (person, self.clock() - DAY)
        ).fetchone()
        return int(found[0])


def _whose(row: sqlite3.Row) -> str:
    return "for all in the family." if row["space_id"] == "shared" else "it is theirs alone."


def _of_a_bill(args: Mapping[str, Any]) -> tuple[str | None, str | None]:
    if args["kind"] != "bill":
        return None, None
    given = [str(args.get(one) or "").strip()[:GIVEN_CHARS] for one in ("sum", "due")]
    return given[0] or None, given[1] or None


def _name(name: str, ending: str) -> str:
    """The file's name with the ending of what it is; a stranger wrote it, so it is one short line without a link."""
    stem = unlinked(re.sub(r"\.\w{1,5}$", "", name.strip()))
    return stem[:NAME_CHARS].strip() + ending


def _after(kind: str) -> str:
    return {"receipt": RECEIPT, papers.DEBITED: DEBITED}.get(kind, "")
