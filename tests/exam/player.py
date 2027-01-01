"""Plays a dialogue into the chat with its timing, and waits for Klepa as a person does."""

from __future__ import annotations

import asyncio
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from typing import Any

from klepa_core.db import transaction
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.modules.desk import leave_request
from klepa_core.rounds.ask_town import SORT as TOWN

from . import papers
from .budget import Budget
from .checks import Played
from .dialogue import Dialogue, Step, filled
from .stand import Stand
from .telegram import Shown

ANSWER_SECONDS = 300.0  # the longest wait for an answer; what is missing then the checks say
QUIET_SECONDS = 8.0  # she wrote nothing more for this long, and owes nobody an answer
END_SECONDS = 25.0  # and at the end, for a message nobody waits for
FILED_SECONDS = 420.0  # the longest wait for the papers to be read, their facts found and filed
SETTLED_SECONDS = 15.0  # nothing of theirs waits or runs for this long: one job queues the next within seconds
AT_WORK = "SELECT " + " + ".join(
    f"(SELECT COUNT(*) FROM {table} WHERE state IN ('queued', 'running'))"
    for table in ("job", "reading", "extraction", "filing")
)
OWED = (
    "SELECT COUNT(*) FROM host_message WHERE kind IN ('text', 'attachment') AND answered_at IS NULL "
    "AND cancelled_at IS NULL AND missed_at IS NULL AND joined_to IS NULL"
)


ROUNDS = '\n[reader]\nday_notes = ["first", "second"]\n'  # what the looks need of the config
WATCHED = "reactions = true\n" + ROUNDS  # the stand's config ends in [host]


def due_now(conn: sqlite3.Connection, now: datetime) -> bool:
    """The newest reminder of today comes at this moment. False when there is none yet."""
    row = conn.execute(  # `start_date` is the reminder's own day, not its thing's
        "SELECT id FROM reminder WHERE state = 'active' AND start_date = ? ORDER BY id DESC LIMIT 1",
        (now.date().isoformat(),),
    ).fetchone()
    if row is None:
        return False
    minute = now.replace(second=0, microsecond=0).timestamp()
    conn.execute(
        "UPDATE reminder SET at_time = ?, next_due = ?, fired_until = ? WHERE id = ?",
        (f"{now:%H:%M}", now.timestamp(), minute - 1, row[0]),
    )
    return True


class Player:
    def __init__(self, dialogue: Dialogue, stand: Stand, budget: Budget) -> None:
        self.dialogue, self.stand, self.budget = dialogue, stand, budget
        self.sent: list[float] = []
        self.lines: list[tuple[float, str, str, str]] = []  # when, who, where, what: the people's side
        self._group = 0
        self._second = 0

    def shown(self) -> list[Shown]:
        return [one for one in self.stand.telegram.shown if one.chat in self.stand.ids]

    def _now(self) -> datetime:
        return datetime.now(self.stand.zone)

    async def play(self) -> Played:
        if self.dialogue.rounds:
            await self._writes_first()
        if self.dialogue.watched:
            await self._until("SELECT 1 FROM outbound WHERE idempotency_key LIKE 'reactions_told:first:%' "
                              "AND state = 'CONFIRMED'")  # fmt: skip
        begun = self._now()
        for number, step in enumerate(self.dialogue.steps):
            if number and step.after is None:
                await self._answered(since=self.sent[-1], quiet=QUIET_SECONDS)
                await asyncio.sleep(step.pause)
            elif step.after:
                await self._sleep(step.after - (time.time() - self.sent[-1]))
            if step.wait == "filed":
                await self._filed()
            if step.hasten:
                await self._hasten()
            else:
                self._send(step, together=bool(number) and step.after == 0)
        end = self.dialogue.end
        if "still" in end:
            await self._filed()
            await self._sleep(float(end["still"]))
        await self._answered(
            since=self.sent[-1], quiet=END_SECONDS, least=int(end.get("messages", 1)),
            within=float(end.get("within", ANSWER_SECONDS)),
        )  # fmt: skip
        with self.stand.core() as conn:
            rows = conn.execute("SELECT telegram_message_id FROM outbound WHERE idempotency_key LIKE 'interim:%'")
            notices = frozenset(int(row[0]) for row in rows if row[0] is not None)
            rows = conn.execute(
                "SELECT o.telegram_message_id FROM outbound o "
                "JOIN filing_notice n ON n.outbound_key = o.idempotency_key"
            )
            filings = frozenset(int(row[0]) for row in rows if row[0] is not None)
        return Played(
            tuple(self.sent),
            begun,
            tuple(self.shown()),
            self.stand.tab,
            notices,
            self.stand.ids,
            self.dialogue.language,
            filings,
        )

    async def _writes_first(self) -> None:
        """The owner, who is the other one here, offers it, and they take it with the button; then Klepa may have asked
        them where they live."""
        leave_request(self.stand.cfg.modules_dir, {"action": "on", "module": "rounds", "person": "first"})
        await self._until("SELECT 1 FROM outbound WHERE idempotency_key LIKE 'rounds:%' AND state = 'CONFIRMED'")
        label = re.escape(self.stand.cfg.locale.text("rounds_on_button"))
        offer, button = self._button(self.stand.ids[0], label, answer=False) or (None, None)
        assert offer is not None
        assert button is not None
        self.stand.telegram.press(self.stand.ids[0], offer.message, button["callback_data"])
        self.lines.append((time.time(), "first", "all", f"[presses «{button['text']}»]"))
        await self._until("SELECT 1 FROM round_pref WHERE person_id = 'first' AND on_since IS NOT NULL")
        if self.dialogue.asked is not None:
            core = sqlite3.connect(self.stand.cfg.core_db_path, timeout=10, isolation_level=None)
            with closing(core) as conn:
                conn.row_factory = sqlite3.Row
                now = time.time()
                conn.execute("INSERT INTO round(id, person_id, slot, state, ending, queued_at, ended_at) "
                             "VALUES (1, 'first', 'x', 'done', 'bring', ?, ?)", (now, now))  # fmt: skip
                conn.execute(
                    "INSERT INTO find(id, round_id, person_id, about, sort, text, state, made_at, sent_at) "
                    "VALUES (1, 1, 'first', 'item:0', ?, ?, 'sent', ?, ?)", (TOWN, self.dialogue.asked, now, now),
                )  # fmt: skip
                Outbox(conn, None, EventLog(conn)).enqueue_text("find:1", self.stand.ids[0], self.dialogue.asked)
        await self._until("SELECT NOT EXISTS (SELECT 1 FROM outbound WHERE state != 'CONFIRMED')")

    async def _until(self, sql: str) -> None:
        until = time.monotonic() + SETTLED_SECONDS * 2
        while time.monotonic() < until:
            with self.stand.core() as conn:
                if (row := conn.execute(sql).fetchone()) is not None and row[0]:
                    return
            await asyncio.sleep(0.3)
        raise LookupError("Klepa was not set to write first")

    async def _filed(self) -> None:
        """Until all papers are read and filed. One that never is, is no reason to wait for ever: the checks tell."""
        until = time.monotonic() + FILED_SECONDS
        still = time.monotonic()
        while time.monotonic() < until and time.monotonic() - still < SETTLED_SECONDS:
            self._look()
            with self.stand.core() as conn:
                if conn.execute(AT_WORK).fetchone()[0]:
                    still = time.monotonic()
            await asyncio.sleep(0.5)

    async def _hasten(self) -> None:
        """As soon as a reminder of today is set, its time comes. The row is moved, not the clock (#730), and what it
        says of its thing stays as it is."""
        until = time.monotonic() + FILED_SECONDS
        while time.monotonic() < until:
            self._look()
            now = self._now()
            core = sqlite3.connect(self.stand.cfg.core_db_path, timeout=10, isolation_level=None)
            with closing(core) as conn, transaction(conn):
                moved = due_now(conn, now)
            if moved:
                self.sent.append(time.time())
                self.lines.append((self.sent[-1], "", "", "[it is the time of the reminder now]"))
                return
            await asyncio.sleep(0.5)
        raise LookupError("no reminder of today was set")

    async def _sleep(self, seconds: float) -> None:
        until = time.monotonic() + seconds
        while (left := until - time.monotonic()) > 0:
            self._look()
            await asyncio.sleep(min(left, 1.0))

    def _look(self) -> int:
        with self.stand.core() as conn:
            self.budget.look(conn, self.stand.failed)
            return int(conn.execute(OWED).fetchone()[0])

    async def _answered(self, *, since: float, quiet: float, least: int = 1, within: float = ANSWER_SECONDS) -> None:
        until = time.time() + within
        while time.time() < until:
            owed = self._look()
            came = [one.at for one in self.shown() if one.at >= since]
            if len(came) >= least and not owed and time.time() - max(came) >= quiet:
                return
            await asyncio.sleep(0.5)

    # ---- the people's side --------------------------------------------------------------------------------------
    def _send(self, step: Step, *, together: bool) -> None:
        """Nothing is awaited here: steps of one second are in Telegram before OpenClaw asks for either."""
        if not together:
            self._second = int(time.time())
        self.sent.append(time.time())
        telegram, person = self.stand.telegram, self.stand.ids[0 if step.who == "first" else 1]
        text = None if step.text is None else filled(step.text, self._now(), self.dialogue.language)
        found = None if step.press is None else self._button(person, step.press, answer=text is not None)
        if found is not None:
            telegram.press(person, found[0].message, found[1]["callback_data"])
            self.lines.append((self.sent[-1], step.who, step.place, f"[presses «{found[1]['text']}»]"))
            return
        fields: dict[str, Any] = {"date": self._second}
        if step.place == "tab":
            fields |= {"message_thread_id": self.stand.tab, "is_topic_message": True}
        if step.forwarded:
            fields["forward_origin"] = {
                "type": "hidden_user",
                "sender_user_name": "A friend",
                "date": self._second - 600,
            }
        if not step.papers:
            telegram.add_text(person, text or "", **fields)
            self.lines.append((self.sent[-1], step.who, step.place, text or ""))
            return
        group = None
        if len(step.papers) > 1:
            self._group += 1
            group = f"{self._second}{self._group}"
        for number, name in enumerate(step.papers):
            paper = self.dialogue.papers[name]
            lines = [filled(line, self._now(), self.dialogue.language) for line in paper["lines"]]
            caption = text if number == 0 else None
            if paper.get("photo"):
                telegram.add_photo(person, papers.photo(lines), caption=caption, media_group_id=group, **fields)
            else:
                telegram.add_document(
                    person, paper["file"], papers.pdf(lines), caption=caption, media_group_id=group, **fields
                )
            what = "a photo" if paper.get("photo") else f"the file {paper['file']}"
            way = "forwards" if step.forwarded else "sends"
            said = f"[{way} {what}: {' / '.join(lines)}]" + (f" {caption}" if caption else "")
            self.lines.append((self.sent[-1], step.who, step.place, said))

    def _button(self, chat: int, label: str, *, answer: bool) -> tuple[Shown, dict[str, Any]] | None:
        """The newest that says it. `answer`: to what Klepa has asked since they wrote last, and None when no button
        there says it: they type then."""
        since = self.sent[-2] if answer and len(self.sent) > 1 else 0.0
        for one in reversed(self.shown()):
            for button in one.buttons:
                says = re.search(label, str(button.get("text", "")), re.IGNORECASE)
                if says and one.chat == chat and not one.gone and one.at >= since:
                    return one, button
        if answer:
            return None
        raise LookupError(f"no button says «{label}»")

    def chat(self, names: tuple[str, str]) -> str:
        """The chat as the people saw it, for the judge and the report."""
        who = {"first": names[0], "second": names[1]}
        rows = [(at, f"{who[person]} ({place})" if person else "", what) for at, person, place, what in self.lines]
        chats = {one.chat for one in self.shown()}
        for one in self.shown():
            if one.gone:
                continue
            place = "all" if one.thread is None else "tab"
            to = f" to {names[self.stand.ids.index(one.chat)]}" if len(chats) > 1 else ""
            said = one.text if one.kind == "text" else f"[{one.kind}] {one.text}".strip()
            if one.buttons:
                said += "\n  buttons: " + " | ".join(str(button.get("text")) for button in one.buttons)
            rows.append((one.at, f"Klepa ({place}){to}", said))
        rows.sort(key=lambda row: row[0])
        return "\n".join(
            f"{datetime.fromtimestamp(at, self.stand.zone):%a %d.%m.%Y %H:%M:%S} {name + ': ' if name else ''}{what}"
            for at, name, what in rows
        )
