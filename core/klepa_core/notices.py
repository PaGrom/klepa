"""Bills PR 2a: what a fresh filing did, told once per sender (design 2026-12-21-klepa-bills-and-summaries-design.md,
R5.5 and R5.6).

Core waits three minutes after the sender's last fresh filing ends, then sends one message to the sender and one to
the person each bill reminds, when that is someone else: the filings' own lines (or Core's plain ones), and a "Not
needed" button under each item added, at most eight. The first "Not needed" drops the item; the other copy is
marked with who did. A payment a filing could not place is asked once, of the person the bill reminds, with "Yes" /
"No"; unanswered, it lapses in a week and leaves things as they are."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import sqlite3
import time as _time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime

from . import matters
from .aio import sleep_or_stop
from .buttons import callback_data, named_labels
from .config import Member
from .db import transaction
from .events import EventLog
from .filing import _KEPT, DOCUMENTS, FRESH_SECONDS, _age
from .gatekeeper.outbox import Outbox
from .locale import Locale
from .recurrence import in_quiet_hours
from .reminders import NO_ACTION, ReminderRefused, Reminders

PAY_ACTION = "pay:"
WAIT_SECONDS = 180  # after the sender's last fresh filing
READING_SECONDS = 1800  # and this long at most for a document of theirs still being read
QUESTION_SECONDS = 7 * 86400  # an unanswered question lapses
EFFECT_SECONDS = 7 * 86400  # what a filing did is not told after a week
NO_BUTTONS = 8
CATCHUP_LINES = 40  # the catch-up's message, capped like the summary (R2.7)
DOUBLES = 5  # pairs named, then "and N more" (the final review's I8)
MESSAGE_CHARS = 4000  # under Telegram's 4096
MORE_ROOM = 40  # kept for the "and N more" line
UNFILED_NAMED = 3  # failed files named in one line, then "and N more"
TOLD = ("added", "period", "closed")
_BUSY = "('queued', 'running')"
# #646: documents a person sent lately whose reading, fact finding or filing used up its attempts, nothing of them
# running or filed, and not one of a message they cancelled. `failed_at`, the last failure; `text_since`, when a
# text no extraction has looked at yet came: one is queued within seconds. By the few records of the last days and
# their indexes, as this runs every 30 s beside an archive of thousands.
_FILINGS = "FROM filing f WHERE f.extraction_id IN (SELECT id FROM extraction WHERE evidence_id = e.id)"
_UNFILED = f"""
    WITH recent AS MATERIALIZED (
        SELECT e.*,
            (SELECT MAX(ended_at) FROM reading WHERE evidence_id = e.id AND state = 'failed') AS reading_failed,
            (SELECT CASE WHEN state = 'failed' THEN ended_at END FROM extraction WHERE evidence_id = e.id
                ORDER BY id DESC LIMIT 1) AS extraction_failed,
            (SELECT CASE WHEN f.state = 'failed' AND f.fresh = 1 THEN f.ended_at END {_FILINGS}
                ORDER BY f.extraction_id DESC LIMIT 1) AS filing_failed,
            (SELECT MAX(created_at) FROM evidence_text WHERE evidence_id = e.id AND created_at >
                COALESCE((SELECT MAX(text_at) FROM extraction WHERE evidence_id = e.id), 0)) AS text_since
        FROM evidence e WHERE e.received_at >= :since AND e.channel = 'telegram'
        AND e.state IN ({", ".join(repr(state) for state in _KEPT)})
        AND EXISTS (SELECT 1 FROM job WHERE evidence_id = e.id AND state = 'done'
            AND kind IN ({", ".join(repr(kind) for kind in sorted(DOCUMENTS))}))
        AND NOT EXISTS (SELECT 1 FROM reading WHERE evidence_id = e.id AND state IN {_BUSY})
        AND NOT EXISTS (SELECT 1 FROM extraction WHERE evidence_id = e.id AND state IN {_BUSY})
        AND NOT EXISTS (SELECT 1 {_FILINGS} AND f.state IN ('queued', 'running', 'done'))
        AND NOT EXISTS (SELECT 1 FROM host_message_item i JOIN host_message m ON m.id = i.host_message_id
            WHERE i.evidence_id = e.id AND m.cancelled_at IS NOT NULL)
    )
    SELECT *, MAX(COALESCE(reading_failed, 0), COALESCE(extraction_failed, 0), COALESCE(filing_failed, 0)) AS failed_at
    FROM recent WHERE COALESCE(reading_failed, extraction_failed, filing_failed) IS NOT NULL
    ORDER BY received_at, message_id
"""
# an item made for a record since it came: in a thing the record is in, from a fact of it, or in the turn that answered
# it; not one the failed filing itself added, which nobody was told of
_MADE = """
    SELECT 1 FROM item i WHERE i.id NOT IN (SELECT item_id FROM filing_effect WHERE kind = 'added')
    AND (i.fact_key IN (SELECT key FROM fact WHERE source_evidence_id = :record)
        OR (i.created_at >= :since AND i.matter_id IN (SELECT matter_id FROM matter_record WHERE evidence_id = :record))
        OR i.id IN (SELECT m.item_id FROM host_message_item t JOIN host_run h ON h.host_message_id = t.host_message_id
            JOIN reminder m ON m.run_id = h.run_id WHERE t.evidence_id = :record)
        OR (i.created_by = :sender AND EXISTS (SELECT 1 FROM host_message_item t JOIN host_run h
            ON h.host_message_id = t.host_message_id WHERE t.evidence_id = :record
            AND i.created_at BETWEEN h.registered_at AND COALESCE(h.ended_at, h.expires_at))))
    LIMIT 1
"""
_TOLD_SQL = ", ".join(f"'{kind}'" for kind in TOLD)
LOOP_SECONDS = 30.0


class Notices:
    def __init__(
        self,
        conn: sqlite3.Connection,
        outbox: Outbox,
        locale: Locale,
        members: Mapping[str, Member],
        reminders: Reminders,
        events: EventLog,
        *,
        clock: Callable[[], float] = _time.time,
    ) -> None:
        self.conn, self.outbox, self.locale, self.members = conn, outbox, locale, members
        self.reminders, self.events, self.clock = reminders, events, clock
        self.owner = next(person for person, member in members.items() if member.role == "owner")
        self._failing: set[str] = set()  # the steps whose last run failed

    async def run(self, stop: asyncio.Event) -> None:
        """Tells what settled and lapses old questions, also after quiet hours."""
        while not stop.is_set():
            self.tick()
            await sleep_or_stop(stop, LOOP_SECONDS)

    def tick(self) -> None:
        """Each step on its own: one that fails holds no other (the final review's M8). A step that keeps failing is
        logged once, and once more when it works again (#602)."""
        for step in (self.send_due, self.unfiled, self.catchup_done, self.lapse):
            name = step.__name__
            try:
                step()
            except Exception as exc:
                if name not in self._failing:
                    self._failing.add(name)
                    self.events.log("notices_failed", {"step": name, "error": type(exc).__name__})
            else:
                if name in self._failing:
                    self._failing.discard(name)
                    self.events.log("notices_well", {"step": name})

    # ---- sending -----------------------------------------------------------------------------------------------------
    def send_due(self) -> int:
        """Each sender whose fresh filings have settled: one message to each person concerned, and at most one
        question each. The messages sent."""
        now = self.clock()
        rows = self.conn.execute(
            "SELECT e.*, ev.authenticated_subject AS sender, ev.space_id AS record_space, f.said FROM filing_effect e "
            "JOIN filing f ON f.extraction_id = e.filing_id JOIN evidence ev ON ev.id = f.evidence_id "
            "WHERE f.fresh = 1 AND f.state = 'done' AND e.created_at >= ? ORDER BY e.id",
            (now - EFFECT_SECONDS,),
        ).fetchall()
        senders: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            senders.setdefault(str(row["sender"]), []).append(row)
        sent = 0
        for sender, effects in senders.items():
            if sender not in self.members or not self._settled(sender, now):
                continue
            people: dict[str, list[sqlite3.Row]] = {}
            for row in effects:
                for person in self._concerned(row, sender):
                    people.setdefault(person, []).append(row)
            for person, theirs in people.items():
                if person not in self.members:
                    continue
                untold = [row for row in theirs if int(row["id"]) not in self._told(person)]
                if not untold or (person != sender and self._quiet(now)):
                    continue
                sent += self._tell(person, sender, untold, now)
        return sent

    def _settled(self, sender: str, now: float) -> bool:
        row = self.conn.execute(
            "SELECT SUM(f.state IN ('queued', 'running')), MAX(f.ended_at) FROM filing f "
            "JOIN evidence ev ON ev.id = f.evidence_id WHERE f.fresh = 1 AND ev.authenticated_subject = ?",
            (sender,),
        ).fetchone()
        if row[0] or (row[1] is not None and float(row[1]) > now - WAIT_SECONDS):
            return False
        if row[1] is None or float(row[1]) <= now - READING_SECONDS:  # a long scan holds it no longer
            return True
        return not self._reads(sender, now)

    def _reads(self, sender: str, now: float) -> bool:
        """A document the sender sent in the last day is still read or its facts found: its filing comes too (#602)."""
        since = datetime.fromtimestamp(now - FRESH_SECONDS, UTC).isoformat()
        return bool(
            self.conn.execute(
                "SELECT 1 FROM evidence e WHERE e.channel = 'telegram' AND e.authenticated_subject = ? "
                "AND julianday(e.received_at) >= julianday(?) AND ("
                "EXISTS (SELECT 1 FROM job j WHERE j.evidence_id = e.id AND j.state IN ('queued', 'running')) "
                "OR EXISTS (SELECT 1 FROM reading r WHERE r.evidence_id = e.id AND r.state IN ('queued', 'running')) "
                "OR EXISTS (SELECT 1 FROM extraction x WHERE x.evidence_id = e.id "
                "AND x.state IN ('queued', 'running'))) LIMIT 1",
                (sender, since),
            ).fetchone()
        )

    # ---- what could not be filed (#646) ------------------------------------------------------------------------------
    def unfiled(self) -> int:
        """A line to each sender about the documents just sent that Klepa could not finish (the model was told they
        file themselves, #641): one for all that failed together, once per record, after quiet hours. The lines sent."""
        now = self.clock()
        if self._quiet(now):
            return 0
        senders: dict[str, list[sqlite3.Row]] = {}
        # failed within a day, of what came within a day before; a day more for a date written in another zone
        since = datetime.fromtimestamp(now - 3 * FRESH_SECONDS, UTC).isoformat()
        for row in self.conn.execute(_UNFILED, {"since": since}).fetchall():
            age, failed_at = _age(row["received_at"], now), float(row["failed_at"])
            if age is None or failed_at - (now - age) >= FRESH_SECONDS or now - failed_at >= FRESH_SECONDS:
                continue
            if self._told_unfiled(str(row["id"])):
                continue
            sender = str(row["authenticated_subject"])
            made = {"record": row["id"], "since": now - age, "sender": sender}
            if self.conn.execute(_MADE, made).fetchone() is None:
                senders.setdefault(sender, []).append(row)
        sent = 0
        for sender, rows in senders.items():
            last = max(float(row["failed_at"]) for row in rows)
            if sender not in self.members or now - last < WAIT_SECONDS:
                continue
            if now - last < READING_SECONDS and (self._files(sender) or self._reads(sender, now)):
                continue  # what else they sent may fail too, and is told with it
            if any(now - float(row["text_since"] or 0) < READING_SECONDS for row in rows):
                continue  # it may be filed after all
            sent += self._tell_unfiled(sender, rows, now)
        return sent

    def _told_unfiled(self, record: str) -> bool:
        return bool(
            self.conn.execute(
                "SELECT 1 FROM filing_notice WHERE outbound_key = ? LIMIT 1", (f"unfiled:{record}",)
            ).fetchone()
        )

    def _files(self, sender: str) -> bool:
        return bool(
            self.conn.execute(
                "SELECT 1 FROM filing f JOIN evidence e ON e.id = f.evidence_id WHERE f.fresh = 1 "
                f"AND f.state IN {_BUSY} AND e.authenticated_subject = ? LIMIT 1",
                (sender,),
            ).fetchone()
        )

    def _tell_unfiled(self, sender: str, rows: list[sqlite3.Row], now: float) -> bool:
        """Named when each has a name; photos have none, so the line answers the first of them."""
        names = [str(row["label"] or row["original_name"] or "") for row in rows]
        text = self.locale.text("unfiled")
        if all(names):
            files = ", ".join(f"«{name}»" for name in names[:UNFILED_NAMED])
            if len(names) > UNFILED_NAMED:
                files += " " + self.locale.text("filed_more").format(n=len(names) - UNFILED_NAMED)
            text = self.locale.text("unfiled_named").format(files=files)
        with transaction(self.conn):
            sent = self.outbox.enqueue_text(
                f"unfiled:{rows[0]['id']}", self.members[sender].telegram_id, text, reply_to=int(rows[0]["message_id"])
            )
            self.conn.executemany(
                "INSERT INTO filing_notice(person_id, mode, effects, outbound_key, state, created_at, sent_at) "
                "VALUES (?, 'fresh', '[]', ?, 'sent', ?, ?)",
                [(sender, f"unfiled:{row['id']}", now, now) for row in rows],
            )
        self.events.log("unfiled_told", {"person": sender, "records": len(rows)})
        return sent

    def _concerned(self, effect: sqlite3.Row, sender: str) -> set[str]:
        """Who hears of an effect: a question, the person asked; else the sender and the person the item reminds."""
        if effect["kind"] == "asked":
            asked = self.conn.execute(
                "SELECT person_id FROM payment_question WHERE filing_id = ? AND item_id = ?",
                (effect["filing_id"], effect["item_id"]),
            ).fetchone()
            return set() if asked is None else {str(asked[0])}
        return {sender} | self._reminded(int(effect["item_id"]))

    def _reminded(self, item: int) -> set[str]:
        row = self.conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
        if row is None:
            return set()
        if row["nudge"]:  # a bill reminds its one person (R2.0.1)
            return {matters.bill_person(row, self.owner)}
        people = {
            person
            for (recipients,) in self.conn.execute(
                "SELECT recipients FROM reminder WHERE item_id = ? AND state = 'active'", (item,)
            )
            for person in json.loads(recipients)
        }
        return people or {str(row["created_by"])}

    def _told(self, person: str) -> set[int]:
        return {
            int(value)
            for (value,) in self.conn.execute(
                "SELECT j.value FROM filing_notice n, json_each(n.effects) j "
                "WHERE n.person_id = ? AND n.mode = 'fresh'",
                (person,),
            )
        }

    def _quiet(self, now: float) -> bool:
        zone = self.reminders.zone
        return in_quiet_hours(datetime.fromtimestamp(now, zone), self.reminders.quiet, zone)

    def _tell(self, person: str, sender: str, effects: list[sqlite3.Row], now: float) -> int:
        chat = self.members[person].telegram_id
        lines, added = self._lines(person, sender, effects)
        key = f"filed:{person}:{effects[0]['id']}-{effects[-1]['id']}"
        sent = 0
        with transaction(self.conn):
            if lines:
                rows, buttons = [], []
                shown = added[:NO_BUTTONS]
                labels, numbered = named_labels(
                    self.locale.text("filed_no_button"),
                    self.locale.text("filed_no_alone") if sum(row["kind"] in TOLD for row in effects) == 1 else None,
                    [str(item["text"]) for item in shown],
                    MESSAGE_CHARS - MORE_ROOM - len("\n".join(lines)),
                )
                for item, line in zip(shown, numbered, strict=False):  # Core's own line takes the number
                    plain = str(self.locale.text("filed_added").format(text=item["text"]))
                    if plain in lines:
                        lines[lines.index(plain)] = f"{line.split(' ', 1)[0]} {plain}"
                    else:
                        lines.append(line)
                for item, label in zip(shown, labels, strict=True):
                    token = secrets.token_hex(16)
                    rows.append([{"text": label, "callback_data": callback_data(token)}])
                    buttons.append((token, f"{NO_ACTION}{item['id']}"))
                if len(added) > NO_BUTTONS:
                    lines.append(self.locale.text("filed_more").format(n=len(added) - NO_BUTTONS))
                markup = {"inline_keyboard": rows} if rows else None
                if self.outbox.enqueue_text(key, chat, "\n".join(lines), reply_markup=markup):
                    sent += 1
                    for token, action in buttons:
                        self._button(token, action, chat, key, now + EFFECT_SECONDS)
            sent += self._ask(person, chat, effects, now)
            self.conn.execute(
                "INSERT INTO filing_notice(person_id, mode, effects, outbound_key, state, created_at, sent_at) "
                "VALUES (?, 'fresh', ?, ?, 'sent', ?, ?)",
                (person, json.dumps([int(row["id"]) for row in effects]), key, now, now),
            )
        self.events.log("filing_told", {"person": person, "effects": len(effects)})
        return sent

    def _lines(
        self, person: str, sender: str | None, effects: list[sqlite3.Row]
    ) -> tuple[list[str], list[sqlite3.Row]]:
        """The filings' own lines, or Core's plain ones. Another person's copy takes a filing's own line only when the
        record is the family's and all the filing did concerns them, so a personal record stays its sender's (the final
        review's I7). An added item someone dropped since is left out (M2); a new period is told with no button (I9)."""
        lines: list[str] = []
        added: list[sqlite3.Row] = []
        by_filing: dict[int, list[sqlite3.Row]] = {}
        for row in effects:
            if row["kind"] in TOLD:
                by_filing.setdefault(int(row["filing_id"]), []).append(row)
        for filing, rows in by_filing.items():
            items = {
                int(row["item_id"]): self.conn.execute("SELECT * FROM item WHERE id = ?", (row["item_id"],)).fetchone()
                for row in rows
            }
            kept = [row for row in rows if row["kind"] != "added" or items[int(row["item_id"])]["state"] == "open"]
            everything = self.conn.execute(
                f"SELECT COUNT(*) FROM filing_effect WHERE filing_id = ? AND kind IN ({_TOLD_SQL})", (filing,)
            ).fetchone()[0]
            mine = person == (sender or rows[0]["sender"])
            said = rows[0]["said"]
            family = rows[0]["record_space"] == "shared" and len(rows) == everything
            own = bool(said) and len(kept) == len(rows) and (mine or family)
            if own:
                lines.append(str(said))
            for row in kept:
                item = items[int(row["item_id"])]
                if not own:
                    lines.append(self._plain(row, item))
                if row["kind"] == "added":
                    added.append(item)
        return lines, added

    def _plain(self, effect: sqlite3.Row, item: sqlite3.Row) -> str:
        if effect["kind"] == "period":
            period = self.conn.execute(
                "SELECT COALESCE(label, due_on) FROM due_period WHERE id = ?", (effect["row_id"],)
            ).fetchone()
            named = "" if period is None else str(period[0])
            return str(self.locale.text("filed_period").format(text=item["text"], period=named))
        key = "filed_added" if effect["kind"] == "added" else "filed_closed"
        return str(self.locale.text(key).format(text=item["text"]))

    def _ask(self, person: str, chat: int, effects: list[sqlite3.Row], now: float) -> int:
        """The oldest question among these effects, if none of them was asked yet; the others are never asked."""
        filings = sorted({int(row["filing_id"]) for row in effects if row["kind"] == "asked"})
        if not filings:
            return 0
        marks = ", ".join("?" * len(filings))
        question = self.conn.execute(
            f"SELECT * FROM payment_question WHERE filing_id IN ({marks}) AND person_id = ? AND state = 'pending' "
            "ORDER BY created_at, id LIMIT 1",
            (*filings, person),
        ).fetchone()
        if question is None:
            return 0
        key = f"pay:{question['id']}"
        rows = []
        for answer in ("yes", "no"):
            token = secrets.token_hex(16)
            rows.append({"text": self.locale.text(f"pay_{answer}_button"), "callback_data": callback_data(token)})
            if answer == "yes":
                yes = token
            else:
                no = token
        if not self.outbox.enqueue_text(key, chat, str(question["question"]), reply_markup={"inline_keyboard": [rows]}):
            return 0
        self._button(yes, f"{PAY_ACTION}yes:{question['id']}", chat, key, now + QUESTION_SECONDS)
        self._button(no, f"{PAY_ACTION}no:{question['id']}", chat, key, now + QUESTION_SECONDS)
        self.conn.execute(
            "UPDATE payment_question SET state = 'asked', outbound_key = ?, asked_at = ? WHERE id = ?",
            (key, now, question["id"]),
        )
        return 1

    def _button(self, token: str, action: str, chat: int, key: str, expires: float) -> None:
        self.conn.execute(
            "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
            (token, action, chat, key, expires),
        )

    # ---- the catch-up's one message (R2.0.4) -------------------------------------------------------------------------
    def catchup_done(self) -> bool:
        """Once no silent filing waits: what the silent filings did that concerns the owner, in one plain message to the
        owner, capped at 40 lines, with a line naming things that look like doubles. True when it went."""
        now = self.clock()
        if self.conn.execute(
            "SELECT 1 FROM filing WHERE fresh = 0 AND state IN ('queued', 'running') LIMIT 1"
        ).fetchone() or self._quiet(now):
            return False
        told = {
            int(value)
            for (value,) in self.conn.execute(
                "SELECT j.value FROM filing_notice n, json_each(n.effects) j WHERE n.mode = 'catchup'"
            )
        }
        rows = [
            row
            for row in self.conn.execute(
                "SELECT e.*, ev.authenticated_subject AS sender, ev.space_id AS record_space, f.said "
                "FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id "
                "JOIN evidence ev ON ev.id = f.evidence_id "
                f"WHERE f.fresh = 0 AND f.state = 'done' AND e.kind IN ({_TOLD_SQL}) ORDER BY e.id"
            )
            if int(row["id"]) not in told
        ]
        if not rows:
            return False
        ours = [row for row in rows if self.owner in self._concerned(row, str(row["sender"]))]
        key = f"catchup:{rows[0]['id']}-{rows[-1]['id']}"
        with transaction(self.conn):
            sent = False
            if ours:
                lines, _ = self._lines(self.owner, None, ours)
                if lines:  # all of it dropped since: nothing to say (re-review)
                    text = self._catchup_text(lines, rows)
                    sent = self.outbox.enqueue_text(key, self.members[self.owner].telegram_id, text)
            self.conn.execute(  # all of them told, the ones that are not the owner's too: never told after
                "INSERT INTO filing_notice(person_id, mode, effects, outbound_key, state, created_at, sent_at) "
                "VALUES (?, 'catchup', ?, ?, 'sent', ?, ?)",
                (self.owner, json.dumps([int(row["id"]) for row in rows]), key, now, now),
            )
        self.events.log("catchup_told", {"effects": len(rows), "told": len(ours)})
        return sent

    def _catchup_text(self, lines: list[str], rows: list[sqlite3.Row]) -> str:
        """The header, whole lines while they fit (40 at most, under Telegram's limit), "and N more" for the rest, and
        the doubles line."""
        header = self.locale.text("catchup_header")
        doubles = self._doubles(rows)
        tail = [self.locale.text("catchup_doubles").format(pairs=doubles)] if doubles else []
        room = MESSAGE_CHARS - len(header) - sum(len(line) + 1 for line in tail) - MORE_ROOM
        shown: list[str] = []
        for line in lines[:CATCHUP_LINES]:
            if len(line) + 1 > room:
                break
            shown.append(line)
            room -= len(line) + 1
        if len(lines) > len(shown):
            shown.append(self.locale.text("filed_more").format(n=len(lines) - len(shown)))
        return "\n".join([header, *shown, *tail])[:MESSAGE_CHARS]

    def _doubles(self, effects: list[sqlite3.Row]) -> str:
        """Open things of one space the owner sees whose titles share a word of four letters or more (no digits), at
        least one of them touched by what is told: at most five pairs, then "and N more" (the final review's I8)."""
        items = [int(row["item_id"]) for row in effects]
        filings = [int(row["filing_id"]) for row in effects]
        touched = {
            int(matter)
            for (matter,) in self.conn.execute(
                f"SELECT matter_id FROM item WHERE matter_id IS NOT NULL AND id IN ({', '.join('?' * len(items))}) "
                "UNION SELECT r.matter_id FROM matter_record r JOIN filing f ON f.evidence_id = r.evidence_id "
                f"WHERE f.extraction_id IN ({', '.join('?' * len(filings))})",
                (*items, *filings),
            )
        }
        spaces: dict[str, list[tuple[int, str]]] = {}
        for ident, space, title in self.conn.execute(
            "SELECT id, space_id, title FROM matter WHERE state = 'open' AND space_id IN ('shared', ?) ORDER BY id",
            (f"personal:{self.owner}",),
        ):
            spaces.setdefault(str(space), []).append((int(ident), str(title)))
        pairs = []
        for things in spaces.values():
            words = [set(re.findall(r"[^\W\d_]{4,}", title.lower())) for _, title in things]
            for i, (first, title) in enumerate(things):
                for j in range(i + 1, len(things)):
                    if words[i] & words[j] and (first in touched or things[j][0] in touched):
                        pairs.append(f"{title} / {things[j][1]}")
        if not pairs:
            return ""
        shown = "; ".join(pairs[:DOUBLES])
        if len(pairs) > DOUBLES:
            shown += " " + self.locale.text("filed_more").format(n=len(pairs) - DOUBLES)
        return shown

    # ---- presses -----------------------------------------------------------------------------------------------------
    def no_pressed(self, button: sqlite3.Row, person: str | None) -> bool:
        """ "Not needed": the first press drops the item; every copy is spent, the other ones marked with who did. The
        item goes first: a stop between the two leaves a button that still answers, not a bill nobody can refuse
        (#602)."""
        action = str(button["action"])
        tail = action[len(NO_ACTION) :]
        if person is None or person not in self.members or not tail.isdigit():
            return False
        if not self.conn.execute(
            "SELECT 1 FROM button_action WHERE id = ? AND used_at IS NULL", (button["id"],)
        ).fetchone():
            return False
        key, chat = str(button["outbound_key"]), int(button["chat_id"])
        gone = False
        try:
            self.reminders.drop_item(person, int(tail), undo=False, tell_bill=False)
        except ReminderRefused:  # gone already, by words or by another way
            gone = True
        self.conn.execute(
            "UPDATE button_action SET used_at = ? WHERE action = ? AND used_at IS NULL", (str(self.clock()), action)
        )
        copies = self.conn.execute("SELECT * FROM button_action WHERE action = ? ORDER BY rowid", (action,)).fetchall()
        if gone:
            for copy in copies:  # the others' too: a stop after the drop left them
                pressed = str(copy["id"]) if copy["id"] == button["id"] else None
                self.outbox.retire_buttons(str(copy["outbound_key"]), int(copy["chat_id"]), pressed)
            self.outbox.enqueue_text(
                f"filed_already:{button['id']}", chat, self.locale.text("filed_already"),
                reply_to=self.outbox.message_id(key),
            )  # fmt: skip
            return True
        mark = self.locale.text("filed_dropped_by").format(name=self.members[person].name)
        for copy in copies:
            mine = copy["id"] == button["id"]
            self.outbox.retire_buttons(str(copy["outbound_key"]), int(copy["chat_id"]), str(copy["id"]),
                                       None if mine else mark)  # fmt: skip
        self.events.log("filing_no", {"item": int(tail)})
        return True

    def pay_pressed(self, button: sqlite3.Row, person: str | None) -> bool:
        """Yes closes the period asked about, the record its evidence; No leaves it open. Once, by the person
        asked."""
        parts = str(button["action"])[len(PAY_ACTION) :].split(":")
        if len(parts) != 2 or parts[0] not in ("yes", "no") or not parts[1].isdigit():
            return False
        question = self.conn.execute("SELECT * FROM payment_question WHERE id = ?", (int(parts[1]),)).fetchone()
        if question is None or question["state"] != "asked" or person is None or person != question["person_id"]:
            return False
        key = str(button["outbound_key"])
        with transaction(self.conn):
            claimed = self.conn.execute(
                "UPDATE payment_question SET state = ?, answered_at = ? WHERE id = ? AND state = 'asked'",
                (parts[0], self.clock(), question["id"]),
            ).rowcount
            self.conn.execute(
                "UPDATE button_action SET used_at = ? WHERE outbound_key = ? AND used_at IS NULL",
                (str(self.clock()), key),
            )
        if not claimed:
            return False
        self.outbox.retire_buttons(key, int(button["chat_id"]), str(button["id"]))
        if parts[0] == "yes":
            row = self.conn.execute(
                "SELECT d.cycle, ev.id FROM due_period d, filing f JOIN evidence ev ON ev.id = f.evidence_id "
                "WHERE d.id = ? AND f.extraction_id = ?",
                (question["row_id"], question["filing_id"]),
            ).fetchone()
            item, cycle = int(question["item_id"]), str(row[0]) if row is not None else None
            done = (
                cycle is None
                or self.conn.execute(
                    "SELECT 1 FROM item_done WHERE item_id = ? AND occurrence = ?", (item, cycle)
                ).fetchone()
            )
            if not done and row is not None:  # the person's own answer: their mark, the record its evidence
                with transaction(self.conn):
                    self.reminders.close_occurrence(item, str(cycle), person, self.clock(), by_klepa=False,
                                                    evidence=str(row[1]))  # fmt: skip
        self.events.log("payment_answered", {"question": int(question["id"]), "answer": parts[0]})
        return True

    def lapse(self) -> int:
        """A week unanswered: the question goes, its buttons retired; nothing changes."""
        limit = self.clock() - QUESTION_SECONDS
        old = self.conn.execute(
            "SELECT * FROM payment_question WHERE state IN ('pending', 'asked') AND created_at <= ?", (limit,)
        ).fetchall()
        for question in old:
            with transaction(self.conn):
                self.conn.execute("UPDATE payment_question SET state = 'lapsed' WHERE id = ?", (question["id"],))
                if question["outbound_key"] is not None:
                    self.conn.execute(
                        "UPDATE button_action SET used_at = ? WHERE outbound_key = ? AND used_at IS NULL",
                        (str(self.clock()), question["outbound_key"]),
                    )
            member = self.members.get(str(question["person_id"]))
            if question["outbound_key"] is not None and member is not None:
                self.outbox.retire_buttons(str(question["outbound_key"]), member.telegram_id)
        return len(old)
