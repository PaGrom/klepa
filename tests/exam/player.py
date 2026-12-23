"""Plays a dialogue into the chat with its timing, and waits for Klepa as a person does."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any

from . import papers
from .budget import Budget
from .checks import Played
from .dialogue import Dialogue, Step, filled
from .stand import Stand
from .telegram import Shown

ANSWER_SECONDS = 300.0  # the longest wait for an answer; what is missing then the checks say
QUIET_SECONDS = 8.0  # she wrote nothing more for this long, and owes nobody an answer
END_SECONDS = 25.0  # and at the end, for a message nobody waits for
OWED = (
    "SELECT COUNT(*) FROM host_message WHERE kind IN ('text', 'attachment') AND answered_at IS NULL "
    "AND cancelled_at IS NULL AND missed_at IS NULL AND joined_to IS NULL"
)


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
        begun = self._now()
        for number, step in enumerate(self.dialogue.steps):
            if number and step.after is None:
                await self._answered(since=self.sent[-1], quiet=QUIET_SECONDS)
                await asyncio.sleep(step.pause)
            elif step.after:
                await self._sleep(step.after - (time.time() - self.sent[-1]))
            self._send(step, together=bool(number) and step.after == 0)
        end = self.dialogue.end
        await self._answered(
            since=self.sent[-1], quiet=END_SECONDS, least=int(end.get("messages", 1)),
            within=float(end.get("within", ANSWER_SECONDS)),
        )  # fmt: skip
        with self.stand.core() as conn:
            rows = conn.execute("SELECT telegram_message_id FROM outbound WHERE idempotency_key LIKE 'interim:%'")
            notices = frozenset(int(row[0]) for row in rows if row[0] is not None)
        return Played(tuple(self.sent), begun, tuple(self.shown()), self.stand.tab, notices)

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
        text = None if step.text is None else filled(step.text, self._now())
        if step.press is not None:
            found = self._button(person, step.press)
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
            lines = [filled(line, self._now()) for line in paper["lines"]]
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

    def _button(self, chat: int, label: str) -> tuple[Shown, dict[str, Any]]:
        for one in reversed(self.shown()):
            for button in one.buttons:
                if one.chat == chat and not one.gone and label.lower() in str(button.get("text", "")).lower():
                    return one, button
        raise LookupError(f"no button says «{label}»")

    def chat(self, names: tuple[str, str]) -> str:
        """The chat as the people saw it, for the judge and the report."""
        who = {"first": names[0], "second": names[1]}
        rows = [(at, f"{who[person]} ({place})", what) for at, person, place, what in self.lines]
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
            f"{datetime.fromtimestamp(at, self.stand.zone):%a %d.%m.%Y %H:%M:%S} {name}: {what}"
            for at, name, what in rows
        )
