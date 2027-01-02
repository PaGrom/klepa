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
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, date, datetime
from typing import Any

from . import matters
from .aio import sleep_or_stop
from .alerts import Alerts
from .buttons import callback_data, named_labels
from .config import Member
from .db import transaction
from .events import EventLog
from .filing import _KEPT, DOCUMENTS, FRESH_SECONDS, _age, paid_since, still_closed
from .gatekeeper.outbox import Outbox
from .host.turns import JOB_PREFIX
from .kept import brief, day_word, days, names_day, nested, span, timeless, times
from .locale import Locale, birth_words, month_words
from .modules.whose import sent_by
from .papers import SENT
from .periods import end_day, expected
from .recurrence import in_quiet_hours
from .reminders import NO_ACTION, ReminderRefused, Reminders
from .still_says import share_a_word

PAY_ACTION = "pay:"
WAIT_SECONDS = 180  # after the sender's last fresh filing
HOLD_SECONDS = 240  # a reminder waits for the filing that made it, less than makes it a late one (#726)
HOLD_MARGIN = 60  # and goes this long before the quiet hours: in them it would wait until the morning
READING_SECONDS = 1800  # and this long at most for a document of theirs still being read
QUESTION_SECONDS = 7 * 86400  # an unanswered question lapses
EFFECT_SECONDS = 7 * 86400  # what a filing did is not told after a week
NO_BUTTONS = 8
CATCHUP_LINES = 2  # a catch-up of so few lines keeps the filings' own; a longer one is told in counts (#680)
MOVES_NAMED = 5  # things moved by old documents in one message, then "and N more" (#895)
SOON_SECONDS = 86400  # a move of a day so near waits for no other old document, and any other no longer than this
NAMED = 5  # periods named in it, then "and N more"
NAME_CHARS = 100  # of each name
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
        FROM evidence e WHERE e.received_at >= :since AND e.channel IN {SENT}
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
# an item made for a record since it came: from a fact of it, or in the turn that answered it; not one the failed filing
# itself added, which nobody was told of
_MADE = """
    SELECT 1 FROM item i WHERE i.id NOT IN (SELECT item_id FROM filing_effect WHERE kind = 'added')
    AND (i.fact_key IN (SELECT key FROM fact WHERE source_evidence_id = :record
            AND space_id IN ('shared', 'personal:' || :sender))
        OR i.id IN (SELECT m.item_id FROM host_message_item t JOIN host_run h ON h.host_message_id = t.host_message_id
            JOIN reminder m ON m.run_id = h.run_id WHERE t.evidence_id = :record)
        OR (i.created_by = :sender AND EXISTS (SELECT 1 FROM host_message_item t JOIN host_run h
            ON h.host_message_id = t.host_message_id WHERE t.evidence_id = :record
            AND i.created_at BETWEEN h.registered_at AND COALESCE(h.ended_at, h.expires_at))))
    LIMIT 1
"""
# or in a thing the record is in. `own`: a thing made since, with nothing but what came in the same message. Any other
# may be about something else too, so there the item has to be on a day the record names, with a word in common (#983)
_MADE_IN_ITS_THING = """
    SELECT i.text, i.on_date, i.end_date, m.created_at >= :since AND NOT EXISTS (
            SELECT 1 FROM matter_record o WHERE o.matter_id = m.id AND o.evidence_id != :record AND NOT EXISTS (
                SELECT 1 FROM host_message_item a JOIN host_message_item b ON b.host_message_id = a.host_message_id
                WHERE a.evidence_id = :record AND b.evidence_id = o.evidence_id)) AS own
    FROM matter_record r JOIN matter m ON m.id = r.matter_id JOIN item i ON i.matter_id = m.id
    WHERE r.evidence_id = :record AND i.created_at >= :since
    AND i.id NOT IN (SELECT item_id FROM filing_effect WHERE kind = 'added')
"""
_TOLD_SQL = ", ".join(f"'{kind}'" for kind in TOLD)
LOOP_SECONDS = 30.0
_DID = (
    "SELECT e.*, ev.authenticated_subject AS sender, ev.space_id AS record_space, f.said, f.ended_at AS ended "
    "FROM filing_effect e "
    "JOIN filing f ON f.extraction_id = e.filing_id JOIN evidence ev ON ev.id = f.evidence_id "
    "WHERE f.fresh = 1 AND e.created_at >= ? "
    "AND (f.state = 'done' OR (f.state IN ('failed', 'cancelled') AND e.kind = 'changed'))"  # moved is moved (#874)
)
MOVED = "changed"  # the kind of effect: a thing there already was moved, or reminds otherwise (#874). Not one of TOLD
IN_CHAT_KINDS = ("added", MOVED)  # what a turn that changes or shows the thing tells of
WHEN = ("day", "end", "time", "rule")  # of how a thing stands (`stands`)


def dealt_with(
    conn: sqlite3.Connection, person: str, item: int, run: str, now: float, *, kinds: Collection[str] = IN_CHAT_KINDS,
    day: str | None = None,
) -> None:  # fmt: skip
    """The person's own turn dealt with a thing: what fresh filings did to it so far, of these kinds, counts as told to
    them (#867), a period or a payment only of this day when one is given. Kept as a notice for each effect that sent
    nothing, as those of `unfiled` are; one of a turn whose answer never came does not count (`matters.IN_VAIN`)."""
    conn.execute(
        "INSERT OR IGNORE INTO filing_notice(person_id, mode, effects, outbound_key, state, created_at, sent_at) "
        "SELECT :person, 'fresh', json_array(e.id), :key || e.id || ':' || :run, 'sent', :now, :now "
        "FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id JOIN item i ON i.id = e.item_id "
        "LEFT JOIN due_period p ON p.id = e.row_id WHERE e.item_id = :item "
        f"AND (f.fresh = 1 OR e.kind = '{MOVED}') AND e.created_at >= :since "
        "AND e.kind IN (SELECT value FROM json_each(:kinds)) "
        "AND (e.kind = 'added' OR :day IS NULL OR COALESCE(p.cycle, i.on_date) = :day) AND NOT EXISTS ("
        "SELECT 1 FROM filing_notice n, json_each(n.effects) j WHERE n.person_id = :person AND n.mode = 'fresh' "
        f"AND j.value = e.id AND NOT {matters.IN_VAIN})",
        {"person": person, "key": f"{matters.IN_CHAT}{person}:", "run": run, "now": now, "item": item,
         "since": now - EFFECT_SECONDS, "kinds": json.dumps(list(kinds)), "day": day},
    )  # fmt: skip


def unheard(conn: sqlite3.Connection, person: str, since: float) -> list[sqlite3.Row]:
    """Open things that a fresh filing added since then and whose notice has not reached the person: what Core set
    of them they do not know yet (#1230). One that waits for its turn has told them nothing."""
    return conn.execute(
        "SELECT * FROM item i WHERE i.state = 'open' AND EXISTS ("
        "SELECT 1 FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id WHERE e.item_id = i.id "
        "AND e.kind = 'added' AND f.fresh = 1 AND e.created_at >= ? AND NOT EXISTS ("
        "SELECT 1 FROM filing_notice n, json_each(n.effects) j WHERE n.person_id = ? AND n.state = 'sent' "
        f"AND j.value = e.id AND NOT {matters.IN_VAIN})) ORDER BY i.id",
        (since, person),
    ).fetchall()


def stands(conn: sqlite3.Connection, item: int) -> dict[str, Any]:
    """When the thing is, and whom it reminds when and how often: what a person was told of it (#867, #874). Not the
    day a reminder begins on: its lead and the thing's day say it, and what moved there and back is as it was."""
    row = conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
    if row is None:
        return {}
    reminds = conn.execute(
        "SELECT days_before, at_time, rule, until_done, again_every, again_times, recipients FROM reminder r "
        "WHERE item_id = ? AND (state = 'active' OR (state = 'done' AND EXISTS (SELECT 1 FROM reminder_firing f "
        f"WHERE f.reminder_id = r.id AND f.next_repeat_at IS NOT NULL AND {matters.FIRING_OPEN}))) "
        "ORDER BY 1, 2, 3, 4, 5, 6, 7",
        (item,),
    )
    return {
        "day": row["on_date"], "end": row["end_date"], "time": row["at_time"], "rule": row["rule"],
        "nudge": row["nudge"], "state": row["state"],
        "reminds": [[*tuple(one)[:-1], sorted(json.loads(one["recipients"]))] for one in reminds],
    }  # fmt: skip


def _reminds_of(stood: Mapping[str, Any], person: str) -> list[Any]:
    return [one for one in stood["reminds"] if person in one[-1]]


def _when_of(stood: Mapping[str, Any]) -> list[Any]:
    return [stood[name] for name in WHEN]


def added_by(conn: sqlite3.Connection, filing: int, item: int) -> bool:
    """This filing added the thing: its own line speaks of it, and none of a move."""
    added = "SELECT 1 FROM filing_effect WHERE filing_id = ? AND item_id = ? AND kind = 'added'"
    return conn.execute(added, (filing, item)).fetchone() is not None


def moving(
    conn: sqlite3.Connection, filing: int, item: int, members: Collection[str], now: float,
    for_others: Collection[int] = (),
) -> int | None:  # fmt: skip
    """Before a call of a filing on a thing that was there: how it stands, its name and who sees it, kept as an
    effect of its own (#874), so that a stop in the middle loses nothing. None for a thing this filing added.
    `for_others`: the reminders to come that their author set for somebody else alone (#921)."""
    row = conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
    if row is None or added_by(conn, filing, item):
        return None
    saw = [person for person in members if matters.item_visible(conn, person, row)]
    change = {"before": stands(conn, item), "name": str(row["text"]), "saw": saw, "for_others": sorted(for_others)}
    made = conn.execute(
        "INSERT INTO filing_effect(filing_id, kind, item_id, change, created_at) VALUES (?, ?, ?, ?, ?)",
        (filing, MOVED, item, json.dumps(change, ensure_ascii=False), now),
    )
    return int(made.lastrowid or 0)


def taken_off(conn: sqlite3.Connection, change: Mapping[str, Any]) -> list[tuple[str, list[str]]]:
    """The reminders set for others that a filing's call took off: who set each, and for whom (#921). Those that are
    gone by now when Core stopped in the middle of the call. Not one its author has set anew since."""
    rows = conn.execute(
        "SELECT created_by, recipients FROM reminder r WHERE state = 'cancelled' "
        "AND id IN (SELECT value FROM json_each(?)) AND NOT EXISTS (SELECT 1 FROM reminder n WHERE n.state = 'active' "
        "AND n.item_id = r.item_id AND n.created_by = r.created_by AND n.recipients = r.recipients) ORDER BY id",
        (json.dumps(change["off"] if "off" in change else change.get("for_others", [])),),
    )
    return [(str(row[0]), json.loads(row[1])) for row in rows]


def moved(conn: sqlite3.Connection, effect: int) -> None:
    """After that call, also one that was refused: how the thing stands now; nothing to tell when that is the same."""
    row = conn.execute("SELECT item_id, change FROM filing_effect WHERE id = ?", (effect,)).fetchone()
    change, after = json.loads(row["change"]), stands(conn, int(row["item_id"]))
    gone = "SELECT id FROM reminder WHERE state = 'cancelled' AND id IN (SELECT value FROM json_each(?)) ORDER BY id"
    off = [int(one[0]) for one in conn.execute(gone, (json.dumps(change["for_others"]),))]
    if after == change["before"] and not off:
        conn.execute("DELETE FROM filing_effect WHERE id = ?", (effect,))
        return
    change |= {"after": after, "off": off}
    conn.execute(
        "UPDATE filing_effect SET change = ? WHERE id = ?",
        (json.dumps(change, ensure_ascii=False), effect),
    )


def not_as_told(conn: sqlite3.Connection, filing: int, item: int) -> None:
    """A fresh filing changed the thing it added after somebody dealt with it in the chat: that it was added is told
    after all, as the thing is now (#867). A thing another one added has a line of its own for it (#874)."""
    conn.execute(
        f"DELETE FROM filing_notice WHERE outbound_key LIKE '{matters.IN_CHAT}%' AND json_extract(effects, '$[0]') IN "
        "(SELECT id FROM filing_effect WHERE filing_id = ? AND item_id = ? AND kind = 'added')",
        (filing, item),
    )


def _names_day(said: str, day: date) -> bool:
    """The line has this day with its month, in words of any language Core knows or in figures; not the 5 of 15:00."""
    if re.search(rf"(?<![\d.:,])0?{day.day}\.0?{day.month}(?!\d)", said):
        return True
    names = "|".join(sorted((re.escape(word) for word, month in month_words().items() if month == day.month), key=len,
                            reverse=True))  # fmt: skip
    number = rf"(?<![\d.:,])0?{day.day}(?![\d:])"
    either = rf"{number}[^\W\d_]{{0,2}}\.?\s+(?:{names})\b|\b(?:{names})\s+{number}"
    return re.search(either, said.lower()) is not None


def _names_time(said: str, at: str) -> bool:
    hour, minute = at.split(":")[:2]
    return re.search(rf"(?<![\d:.])0?{int(hour)}[:.]{minute}(?!\d)", said) is not None


class _Move:
    """A thing that filings moved, told to nobody or not to this person yet: how it stood before the first of these
    changes (its name and who saw it too), after the last, and now."""

    def __init__(
        self, item: sqlite3.Row, rows: Sequence[sqlite3.Row], now: dict[str, Any],
        off: list[tuple[str, list[str], bool]], *, dealt: bool,
    ) -> None:  # fmt: skip
        first, last = json.loads(rows[0]["change"]), json.loads(rows[-1]["change"])
        self.item, self.rows, self.now = item, rows, now
        self.before: dict[str, Any] = first["before"]
        self.after: dict[str, Any] = last.get("after") or now  # none: Core stopped in the middle
        self.name, self.saw = str(first["name"]), list(first["saw"])
        # `dealt`: this person changed or saw it in the chat since, and hears only what that did not say (#921)
        self.moved = not dealt and _when_of(self.before) != _when_of(now)
        changes = [json.loads(row["change"]) for row in rows]
        stood = [now, *(one[side] for one in changes for side in ("before", "after") if side in one)]
        self.other_day = len({each["day"] for each in stood}) > 1  # there and back too
        self.reminded = any(each["reminds"] for each in stood)
        self._off = off
        self.fresh = [row for row in rows if row["fresh"]]
        self.silent = not self.fresh  # by old documents alone (#895)
        self.near = False  # its day, the old or the new, is near (`Notices._near`)
        self.told_by = self.fresh[0] if self.fresh else rows[0]  # the filing its line stands with

    def sent(self, person: str) -> bool:
        """They sent one of the documents just now: an old one's sender is told as anybody is."""
        return any(row["sender"] == person for row in self.fresh)

    def took_off(self, person: str) -> bool:
        """It reminded this person before, and does not now."""
        return bool(_reminds_of(self.before, person)) and not _reminds_of(self.now, person)

    def off(self, person: str) -> list[str]:
        """Whom reminders this person set for others alone reminded, which the filings took off (#921). A sender is told
        whom it reminds now, and so hears here only of what an old document took off (#895)."""
        sent = self.sent(person)
        mine = [people for author, people, fresh in self._off if author == person and not (sent and fresh)]
        return list(dict.fromkeys(who for people in mine for who in people))

    def silently_concerns(self, bills: str | None, person: str, today: date) -> bool:
        """#895: whether old documents did what this person has to hear of: the thing is on another day or at another
        hour, reminds them no more, or a reminder they set for another is off. Not that it reminds them at another time,
        which that reminder says; nor what is past; nor of a bill, which its own message in the morning tells the one it
        reminds (`bills`)."""
        if self.off(person):
            return True
        by_bill = person == bills
        lost = self.took_off(person) or (by_bill and self.before["nudge"] and not _reminds_of(self.now, person))
        if lost and not (by_bill and self.now["nudge"]):
            return True
        if by_bill and self.now["nudge"]:
            return False
        ends = [each["end"] or each["day"] for each in (self.before, self.now)]
        once = all(each["rule"] is None or '"once"' in str(each["rule"]) for each in (self.before, self.now))
        if once and all(end is not None and end < today.isoformat() for end in ends):
            return False
        return self.moved and _when_of(self.before) != _when_of(self.after)

    def concerns(self, person: str) -> bool:
        """The filings made it another thing for this person, and it did not come back to what it was: when it is or
        when it reminds them, or others at their word; for a sender of theirs, whom it reminds at all."""
        if self.off(person):
            return True
        sent = self.sent(person)

        def of(stood: Mapping[str, Any]) -> list[Any]:
            return [_when_of(stood), stood["nudge"], stood["reminds"] if sent else _reminds_of(stood, person)]

        return of(self.before) != of(self.after) and of(self.before) != of(self.now)


class _Rehearsed(Exception):
    """The message could be made; its transaction is rolled back."""


def _by_thing(effects: Sequence[sqlite3.Row]) -> list[list[sqlite3.Row]]:
    things: dict[int, list[sqlite3.Row]] = {}
    for row in effects:
        things.setdefault(int(row["item_id"]), []).append(row)
    return list(things.values())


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
        alerts: Alerts | None = None,
    ) -> None:
        self.conn, self.outbox, self.locale, self.members = conn, outbox, locale, members
        self.alerts = alerts
        self.reminders, self.events, self.clock = reminders, events, clock
        self.owner = next(person for person, member in members.items() if member.role == "owner")
        self._failing: set[str] = set()  # the steps whose last run failed
        self._aside: set[int | str] = set()  # effects and records whose line could not be made, each logged once (#913)
        reminders.before_firing = self.before_reminder

    async def run(self, stop: asyncio.Event) -> None:
        """Tells what settled and lapses old questions, also after quiet hours."""
        while not stop.is_set():
            self.tick()
            await sleep_or_stop(stop, LOOP_SECONDS)

    def tick(self) -> None:
        """Each step on its own: one that fails holds no other (the final review's M8). A step that keeps failing is
        logged once, and once more when it works again (#602)."""
        for step in (self.send_due, self.unfiled, self.catchup_done, self.moved_by_old_ones, self.lapse):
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
        rows = self.conn.execute(f"{_DID} ORDER BY e.id", (now - EFFECT_SECONDS,)).fetchall()
        senders: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            senders.setdefault(str(row["sender"]), []).append(row)
        sent = 0
        for sender, effects in senders.items():
            if sender not in self.members or not self._settled(sender, now):
                continue
            sent += self._tell_each(sender, effects, now)
        return sent

    def _tell_each(self, sender: str, effects: list[sqlite3.Row], now: float, *, at_once: bool = False) -> int:
        """What these filings did, to each person concerned who was not told of it yet. `at_once`: a reminder is due."""
        sent = 0
        people: dict[str, list[sqlite3.Row]] = {}
        for row in effects:
            try:
                concerned = self._concerned(row, sender)
            except Exception as exc:
                self._set_aside(sender, [int(row["id"])], exc)
                continue
            for person in sorted(concerned):
                people.setdefault(person, []).append(row)
        for person, theirs in people.items():
            if person not in self.members:
                continue
            untold = [row for row in theirs if int(row["id"]) not in self._told(person)]
            if not untold or (person != sender and self._quiet(now)):
                continue
            sent += self._tell_what_can_be(person, sender, untold, now, at_once)
        return sent

    def _tell_what_can_be(
        self, person: str, sender: str, effects: list[sqlite3.Row], now: float, at_once: bool
    ) -> int:  # fmt: skip
        """One message of all of it; if it cannot be made, one of the things whose own can be, each tried alone with
        nothing sent. The others are set aside: they keep nobody's notice back, and are tried again at each pass until
        they are too old to tell (#913)."""

        def tell(rows: list[sqlite3.Row], rehearse: bool = False) -> int:
            ready, moves = self._moves(person, rows, now, at_once)
            if not ready:
                return 0
            if person != sender and not any(moves.values()) and self._came_done(person, ready):
                return self._tell(person, sender, ready, now, moves, rehearse, silent=True)
            old = self._old_moves(person, now, but=moves)  # with a message that goes anyway (#895), when they are few
            old = old if len(old) <= MOVES_NAMED else []
            ready = sorted([*ready, *(row for move in old for row in move.rows)], key=lambda one: int(one["id"]))
            return self._tell(person, sender, ready, now, moves | {int(m.item["id"]): m for m in old}, rehearse)

        with suppress(Exception):
            return tell(effects)
        effects = [row for row in effects if int(row["id"]) not in self._told(person)]
        if not effects:  # it went, and what failed came after
            return 1
        good: list[sqlite3.Row] = []
        for rows in _by_thing(effects):
            try:
                with suppress(_Rehearsed):
                    tell(rows, rehearse=True)
                good += rows
            except Exception as exc:
                self._set_aside(person, [int(row["id"]) for row in rows], exc)
        try:
            return tell(good)
        except Exception as exc:  # each can be told, and all of them cannot
            self._set_aside(person, [int(row["id"]) for row in good], exc)
            return 0

    def _set_aside(self, person: str, which: Collection[int | str], exc: Exception) -> None:
        """A notice that cannot be made: logged once with the ids alone, and the owner hears that there is one. A
        database that does not answer is no fault of the notice: the step fails, and all of it is tried again."""
        if isinstance(exc, sqlite3.OperationalError):
            raise exc
        if not (new := set(which) - self._aside):
            return
        self._aside |= new
        error = type(exc).__name__
        self.events.log("notice_set_aside", {"person": person, "which": sorted(new, key=str), "error": error})
        if self.alerts is not None:
            self.alerts.raise_("notice_set_aside", error=error)

    def before_reminder(self, item: int, due: float) -> bool:
        """A reminder of the item is due: may it go now? The notices of the fresh filings that made the item or moved it
        go first, at once, so that nobody is reminded of a thing they were not told of (#726, #874). While one of those
        still works, the reminder waits, HOLD_SECONDS at most and never into the quiet hours; nothing that goes wrong
        here holds it."""
        try:
            now = self.clock()
            did = self.conn.execute(
                "SELECT e.kind, e.change, f.extraction_id AS filing, f.state FROM filing_effect e "
                "JOIN filing f ON f.extraction_id = e.filing_id "
                "WHERE e.item_id = ? AND e.kind IN ('added', 'changed') AND f.fresh = 1 AND e.created_at >= ? "
                "ORDER BY e.id",
                (item, now - EFFECT_SECONDS),
            ).fetchall()
            at_work = [row for row in did if row["state"] in ("queued", "running")]
            if any(row["kind"] == "added" or self._reminds_otherwise(row) for row in at_work) and not (
                now - due > HOLD_SECONDS or self._quiet(now + HOLD_MARGIN)
            ):
                return False
            for filing in dict.fromkeys(int(row["filing"]) for row in did):
                effects = self.conn.execute(
                    f"{_DID} AND f.extraction_id = ? ORDER BY e.id", (now - EFFECT_SECONDS, filing)
                ).fetchall()
                if effects:
                    self._tell_each(str(effects[0]["sender"]), effects, now, at_once=True)
            hear: Collection[str] = self.members  # what an old document moved of it, too (#895)
            if self._quiet(now):  # at night only whom a reminder of it wakes anyway
                night = (
                    "SELECT recipients FROM reminder WHERE item_id = ? AND state = 'active' AND exact AND next_due <= ?"
                )
                hear = {
                    who for (people,) in self.conn.execute(night, (item, now)).fetchall() for who in json.loads(people)
                }
            for person in [one for one in self.members if one in hear]:
                if moves := self._old_moves(person, now, only=item):
                    self._tell_old_moves(person, moves, now)
        except Exception as exc:
            self.events.log("notice_first_failed", {"error": type(exc).__name__})
        return True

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
                f"SELECT 1 FROM evidence e WHERE e.channel IN {SENT} AND e.authenticated_subject = ? "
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
            if self.conn.execute(_MADE, made).fetchone() is None and not self._made_in_its_thing(made):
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
            try:
                sent += self._tell_unfiled(sender, rows, now)
            except Exception as exc:
                self._set_aside(sender, [str(row["id"]) for row in rows], exc)
        return sent

    def _made_in_its_thing(self, made: Mapping[str, Any]) -> bool:
        rows = self.conn.execute(_MADE_IN_ITS_THING, made).fetchall()
        if not rows or any(row["own"] for row in rows):
            return bool(rows)
        facts = (
            "SELECT field_value, statement FROM fact WHERE source_evidence_id = :record AND field_kind LIKE 'date%' "
        )
        facts += "AND superseded_by IS NULL"
        dates = self.conn.execute(facts, made).fetchall()
        named = {str(row["field_value"]) for row in dates}
        pages = self.conn.execute("SELECT text FROM evidence_text WHERE evidence_id = :record", made)
        letter = "\n".join(str(row[0]) for row in pages)
        said = [letter, *(str(row["statement"]) for row in dates)]
        for row in rows:
            for day in {row["on_date"], row["end_date"]} - {None}:
                with suppress(ValueError):  # a day that is none holds no line back
                    its_day = day in named or names_day(letter, date.fromisoformat(day))
                    if its_day and share_a_word(str(row["text"]), said):
                        return True
        return False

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
                f"unfiled:{rows[0]['id']}",
                self.members[sender].telegram_id,
                text,
                reply_to=int(rows[0]["message_id"]) or None,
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
        if effect["kind"] == MOVED:
            return {sender} | self._moved_for(effect)
        return {sender} | self._reminded(int(effect["item_id"]))

    # ---- a thing a filing moved (#874) -------------------------------------------------------------------------------
    @staticmethod
    def _reminds_otherwise(effect: sqlite3.Row) -> bool:
        """More than its last day changed, so that a reminder of it may be another one."""
        change = json.loads(effect["change"])
        before, after = change["before"], change.get("after")
        return after is None or before | {"end": None} != after | {"end": None}

    def _moved_for(self, effect: sqlite3.Row) -> set[str]:
        """Whom the thing reminded before the filing's call or after it, or had reminded already (#917), not those a
        person added since, who set one for others that it took off (#921), and a bill's one person; of a thing that
        reminded nobody, who made it too."""
        item = self.conn.execute("SELECT * FROM item WHERE id = ?", (effect["item_id"],)).fetchone()
        bill = {matters.bill_person(item, self.owner)} if item["nudge"] else set()
        change = json.loads(effect["change"])
        stood = (change["before"], change.get("after") or stands(self.conn, int(item["id"])))
        reminded = {who for each in stood for one in each["reminds"] for who in one[-1]}
        reminded |= self._went_to(effect) | {author for author, _ in taken_off(self.conn, change)}
        return reminded | bill | (set() if change["before"]["reminds"] or bill else {str(item["created_by"])})

    def _went_to(self, effect: sqlite3.Row) -> set[str]:
        """Whom a reminder that is over had reminded of the thing before this filing's call: they know the old day."""
        went = self.conn.execute(
            "SELECT recipients FROM reminder WHERE item_id = ? AND state = 'done' AND created_at <= ?",
            (effect["item_id"], effect["created_at"]),
        )
        return {who for (recipients,) in went for who in json.loads(recipients)}

    def _off(self, rows: Sequence[sqlite3.Row]) -> list[tuple[str, list[str], bool]]:
        """The reminders for others these filings took off: whose, for whom, and whether by a document sent just now."""
        return [
            (author, people, bool(row["fresh"]))
            for row in rows
            for author, people in taken_off(self.conn, json.loads(row["change"]))
        ]

    def _none_left(self, move: _Move) -> bool:
        """Nothing reminds of the thing now, and something did: it goes, or it was a "now" that went and the new hour is
        no hour to remind at (#917). Not when its day stands: a reminder of that day may well have come."""
        if move.now["reminds"]:
            return False
        return bool(move.before["reminds"]) or (
            move.other_day and (move.reminded or bool(self._went_to(move.rows[-1])))
        )

    def _moves(
        self, person: str, effects: list[sqlite3.Row], now: float, at_once: bool
    ) -> tuple[list[sqlite3.Row], dict[int, _Move | None]]:
        """The effects to tell this person now, and by thing the line for what moved: one for a thing, whoever sent the
        documents. None for a thing whose move has no line of its own here: another line speaks of it, or it stands as
        before. Those of a thing that waits are left out, not told yet: another document still works on it, or it is
        not theirs to see or not open now."""
        rest = [row for row in effects if row["kind"] != MOVED]
        found: dict[int, _Move | None] = {}
        for item in dict.fromkeys(int(row["item_id"]) for row in effects if row["kind"] in IN_CHAT_KINDS):
            if not (rows := self._untold_moves(person, item, now)):
                continue
            added = any(row["kind"] == "added" and int(row["item_id"]) == item for row in rest)
            fresh = [row for row in rows if row["fresh"]]
            if not added and (
                not fresh  # an old document's alone: `_old_moves`
                or self._still_to_be_added(person, item, now)
                or (not at_once and self._at_work(item, fresh, now))
            ):
                continue
            row = self.conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
            off = self._off(rows)
            dealt = any(int(one["id"]) in self._told(person, off_too=True) for one in rows)
            move = _Move(row, rows, stands(self.conn, item), off, dealt=dealt)
            seen = matters.item_visible(self.conn, person, row)
            lost = not seen and person in move.saw and move.took_off(person)
            if not added and (row["state"] != "open" or not (seen or lost)):
                continue
            period = row["nudge"] and any(one["kind"] == "period" and int(one["item_id"]) == item for one in rest)
            found[item] = None if added or period or not move.concerns(person) else move
            rest += rows
        return sorted(rest, key=lambda one: int(one["id"])), found

    def _untold_moves(
        self, person: str, item: int, now: float, told: Collection[int] | None = None
    ) -> list[sqlite3.Row]:  # fmt: skip
        """All that filings moved of the thing and this person was not told of, also by one still at work: what it does
        after this has a row of its own. Not what an old document moved of a thing the catch-up made and has not told
        of yet: nobody knows another day of it (#895)."""
        told = self._told(person) if told is None else told
        rows = self.conn.execute(
            "SELECT e.*, ev.authenticated_subject AS sender, ev.space_id AS record_space, f.said, f.ended_at AS ended, "
            "f.fresh, ev.received_at FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id "
            "JOIN evidence ev ON ev.id = f.evidence_id WHERE e.kind = 'changed' AND e.item_id = ? "
            "AND e.created_at >= ? AND (f.fresh = 1 OR NOT EXISTS (SELECT 1 FROM filing_effect a "
            "JOIN filing g ON g.extraction_id = a.filing_id WHERE a.item_id = e.item_id AND a.kind = 'added' "
            "AND g.fresh = 0 AND NOT EXISTS (SELECT 1 FROM filing_notice n, json_each(n.effects) j "
            "WHERE n.mode = 'catchup' AND j.value = a.id AND n.created_at <= e.created_at))) ORDER BY e.id",
            (item, now - EFFECT_SECONDS),
        ).fetchall()
        return [row for row in rows if int(row["id"]) not in told]

    def _still_to_be_added(self, person: str, item: int, now: float) -> bool:
        """A notice that the thing was added is still to come to this person, and will say how it is by then."""
        return any(
            int(row["id"]) not in self._told(person)
            and str(row["sender"]) in self.members
            and person in self._concerned(row, str(row["sender"]))
            for row in self.conn.execute(
                f"{_DID} AND e.kind = 'added' AND e.item_id = ?", (now - EFFECT_SECONDS, item)
            ).fetchall()
        )

    def _at_work(self, item: int, rows: Sequence[sqlite3.Row], now: float, *, silent: bool = False) -> bool:
        """A document that added the thing or moved it is still being filed; waited for READING_SECONDS at most.
        `silent`: an old one too, for which no notice of a document just sent waits."""
        if now - float(rows[0]["created_at"]) >= READING_SECONDS:
            return False
        return bool(
            self.conn.execute(
                "SELECT 1 FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id WHERE e.item_id = ? "
                f"AND e.kind IN ('added', 'changed') AND (f.fresh = 1 OR ?) AND f.state IN {_BUSY} LIMIT 1",
                (item, silent),
            ).fetchone()
        )

    # ---- a thing an old document moved (#895) ------------------------------------------------------------------------
    def moved_by_old_ones(self) -> int:
        """What silent filings moved, to each person who has to hear of it and got no other message that says it: one
        for all, when no silent filing waits, outside quiet hours. While one does, only what cannot wait. The messages
        sent."""
        now, sent = self.clock(), 0
        if self._quiet(now):
            return 0
        waits, failed = self._catches_up(), None
        for person in self.members:
            try:
                moves = self._old_moves(person, now)
                if waits or not self._settled(person, now):
                    moves = self._cannot_wait(moves, now)
                sent += self._tell_old_moves(person, moves, now) if moves else 0
            except sqlite3.OperationalError:
                raise
            except Exception as exc:  # it keeps no other person's back
                failed = exc
        if failed is not None:
            raise failed
        return sent

    def _catches_up(self) -> bool:
        waits = f"SELECT 1 FROM filing WHERE fresh = 0 AND state IN {_BUSY} LIMIT 1"
        return self.conn.execute(waits).fetchone() is not None

    @staticmethod
    def _cannot_wait(moves: list[_Move], now: float) -> list[_Move]:
        """Those whose day, the old or the new, is near, together: WAIT_SECONDS after the last of them, for the papers
        are filed one after another. All of them once one has waited for a day, for the old papers may go on for longer
        than a move is told at all."""
        if any(now - float(move.rows[0]["created_at"]) >= SOON_SECONDS for move in moves):
            return moves
        near = [move for move in moves if move.near]
        last = max((float(move.rows[-1]["created_at"]) for move in near), default=now)
        first = min((float(move.rows[0]["created_at"]) for move in near), default=now)
        go = now - last >= WAIT_SECONDS or now - first >= READING_SECONDS
        return near if go else []

    def _old_moves(
        self, person: str, now: float, *, but: Collection[int] = (), only: int | None = None
    ) -> list[_Move]:  # fmt: skip
        """The things that old documents moved, each to be told this person now. `but`: those a line speaks of already;
        `only`: this one, a reminder of which is due."""
        found: list[_Move] = []
        told: set[int] | None = None
        for (item,) in self.conn.execute(
            "SELECT DISTINCT e.item_id FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id "
            "WHERE f.fresh = 0 AND e.kind = 'changed' AND e.created_at >= ? AND e.item_id = COALESCE(?, e.item_id) "
            "ORDER BY e.item_id",
            (now - EFFECT_SECONDS, only),
        ).fetchall():
            told = self._told(person) if told is None else told  # once: this runs at every pass for a week
            rows = [] if item in but else self._untold_moves(person, int(item), now, told)
            if not rows:
                continue
            try:
                move = self._old_move(person, int(item), rows, now, due=only is not None)
                if move is not None:
                    self._move_line(person, move)  # one that cannot be made keeps no other back (#913)
                    found.append(move)
            except Exception as exc:
                self._set_aside(person, [int(row["id"]) for row in rows], exc)
        return found

    def _old_move(self, person: str, item: int, rows: list[sqlite3.Row], now: float, *, due: bool) -> _Move | None:
        if any(row["fresh"] and person in self._concerned(row, str(row["sender"])) for row in rows):
            return None  # the notice of the document just sent tells them
        if not any(person in self._moved_for(row) for row in rows if not row["fresh"]):
            return None
        if self._still_to_be_added(person, item, now) or self._at_work(item, rows, now):
            return None
        row = self.conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
        off = self._off(rows)
        dealt = any(int(one["id"]) in self._told(person, off_too=True) for one in rows)
        move = _Move(row, rows, stands(self.conn, item), off, dealt=dealt)
        seen = matters.item_visible(self.conn, person, row)
        if row["state"] != "open" or not (seen or (person in move.saw and move.took_off(person))):
            return None
        bills = matters.bill_person(row, self.owner) if move.before["nudge"] or move.now["nudge"] else None
        if not move.silently_concerns(bills, person, self.reminders.zone_now().date()):
            return None
        move.near = self._near(row, move, now)
        return move if due or move.near or not self._at_work(item, rows, now, silent=True) else None

    def _near(self, item: sqlite3.Row, move: _Move, now: float) -> bool:
        """The thing was or is to begin within a day, or is on now; of a repeat, its next day."""
        for stood in (move.before, move.now):
            thing = {"on_date": stood["day"], "end_date": stood["end"], "rule": stood["rule"]}
            if (day := self.reminders.day_ahead(thing)) is not None:
                begins = datetime.fromisoformat(f"{day}T{stood['time'] or '00:00'}").replace(tzinfo=self.reminders.zone)
                if begins.timestamp() < now + SOON_SECONDS:
                    return True
        return False

    def _old_lines(self, person: str, moves: Sequence[_Move]) -> list[str]:
        lines = [self._move_line(person, move) for move in moves[:MOVES_NAMED]]
        more = len(moves) - len(lines)
        return [*lines, self.locale.text("filed_more").format(n=more)] if more else lines

    def _old_told(self, person: str, moves: Sequence[_Move], now: float) -> str:
        """Kept as told, with the message of this key."""
        effects = sorted(int(row["id"]) for move in moves for row in move.rows)
        key = f"filed:{person}:{effects[0]}-{effects[-1]}"
        self.conn.execute(
            "INSERT INTO filing_notice(person_id, mode, effects, outbound_key, state, created_at, sent_at) "
            "VALUES (?, 'fresh', ?, ?, 'sent', ?, ?)",
            (person, json.dumps(effects), key, now, now),
        )
        return key

    def _tell_old_moves(self, person: str, moves: Sequence[_Move], now: float) -> bool:
        text = "\n".join(self._old_lines(person, moves))
        with transaction(self.conn):
            sent = self.outbox.enqueue_text(self._old_told(person, moves, now), self.members[person].telegram_id, text)
        self.events.log("filing_told", {"person": person, "effects": sum(len(move.rows) for move in moves)})
        return sent

    def _of(self, move: _Move) -> str:
        """The day the last of the old documents came."""
        last = move.rows[-1]  # with no time of its own, the day it was filed
        came = datetime.fromtimestamp(matters.moment(last["received_at"]) or last["created_at"], self.reminders.zone)
        return day_word(self.locale, came.date(), self.reminders.zone_now().date(), plain=True)

    def _move_line(self, person: str, move: _Move) -> str:
        """What moved and how it is now, in Core's own words."""
        text, item = self.locale.text, move.item
        quotes, sent = text("filed_kept_quotes"), self._of(move) if move.silent else ""
        if not matters.item_visible(self.conn, person, item):  # by the name they knew, and nothing of it as it is
            gone = text("filed_not_yours_of" if move.silent else "filed_not_yours")
            name = self.reminders.named_to(person, item, move.name)
            return str(gone.format(name=nested(brief(name), quotes), sent=sent))
        name, when = nested(brief(self._known_as(person, move)), quotes), self._when(item)
        after = f", {when}" if when else ""
        no_more = [text("filed_remind_not_you")] if move.took_off(person) else []
        off = [text("filed_yours_off").format(who=who) for who in self.reminders.names(move.off(person))]
        if item["nudge"]:  # the bill's own message reminds its person of it
            no_more = [] if person == matters.bill_person(item, self.owner) else no_more
            new = text("filed_new_due" if move.moved else "filed_new_reminders").format(name=name, when=after)
            new = text("filed_reminders_of").format(name=name, sent=sent) if move.silent else new
            return " ".join([new, *no_more, *off])
        is_now = "filed_moved_of" if move.silent else "filed_moved"
        other = "filed_reminders_of" if move.silent else "filed_new_reminders"
        if move.moved and when:
            lines = [text(is_now).format(name=name, when=when, sent=sent)]
        else:
            lines = [text(other).format(name=name, when=after, sent=sent)]
        theirs: dict[tuple[str, ...], tuple[list[datetime], bool]] = {}
        for row in self.reminders.on_item(int(item["id"])):
            moment, people = self.reminders.to_come(row), json.loads(row["recipients"])
            more = self.reminders.repeats_after(row, moment)
            if moment is None and (goes_on := self.reminders.goes_on(int(row["id"]))) is not None:
                (moment, people), more = goes_on, self.reminders.again_after(int(row["id"]))
            if moment is not None:
                key = (person,) if person in people else tuple(sorted(people))
                moments, again = theirs.get(key, ([], False))
                theirs[key] = ([*moments, moment], again or more)
        now, coming = self.reminders.zone_now(), bool(theirs)
        if not move.sent(person):  # their own alone: the others' are the sender's to know, whose document it was
            theirs = {people: when for people, when in theirs.items() if people == (person,)}
        lines += no_more if coming else []
        for people, (moments, more) in sorted(theirs.items(), key=lambda one: one[0] != (person,)):
            said = times(self.locale, moments, now, more)
            if people == (person,):
                lines.append(text("filed_remind_you").format(when=said))
            else:
                names, listed = self.reminders.names(people), text("nudge_and")
                who = listed.join([", ".join(names[:-1]), names[-1]] if len(names) > 1 else names)
                sentence = "filed_remind_several" if len(names) > 1 else "filed_remind_who"
                lines.append(text(sentence).format(who=who, when=said))
        lines += off if coming else []
        if not coming and (move.before["reminds"] or self._none_left(move)):
            lines.append(text("filed_remind_none"))
        return " ".join(lines)

    def _moved_silently(self, filing: int) -> bool:
        moved = "SELECT 1 FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id WHERE e.filing_id = ? "
        return self.conn.execute(f"{moved} AND f.fresh = 0 AND e.kind = 'changed'", (filing,)).fetchone() is not None

    def _known_as(self, person: str, move: _Move) -> str:
        """The thing's name in the line of its move: the one this person knew, unless somebody gave it another since;
        without its day and hour, old and new, for the line says when it is now (#943)."""
        ended, name = move.rows[-1]["ended"], str(move.item["text"])
        if person in move.saw and ended is not None and float(move.item["updated_at"]) <= float(ended):
            name = move.name
        name = self.reminders.named_to(person, move.item, name)
        stood = (move.before, move.now)
        ends = {date.fromisoformat(str(each[one])) for each in stood for one in ("day", "end") if each[one]}
        return timeless(name, ends, {str(each["time"]) for each in stood if each["time"]})

    def _when(self, item: sqlite3.Row) -> str:
        """The thing's day as said in a sentence: with its hour, its last day, or that it repeats."""
        if item["on_date"] is None:
            return ""
        text, today = self.locale.text, self.reminders.zone_now().date()
        first = date.fromisoformat(str(item["on_date"]))
        repeats = item["rule"] is not None and '"once"' not in str(item["rule"])
        if item["end_date"] is not None and not repeats:
            return span(self.locale, first, date.fromisoformat(str(item["end_date"])), today, item["at_time"])
        when = day_word(self.locale, self._day_of(item) or first, today)
        if item["at_time"]:
            when = text("day_at").format(day=when, time=item["at_time"])
        if repeats and item["end_date"] is not None:
            last = day_word(self.locale, date.fromisoformat(str(item["end_date"])), today, plain=True)
            return str(text("day_repeats_until").format(when=when, last=last))
        return str(text("day_repeats").format(when=when)) if repeats else when

    def _day_of(self, item: sqlite3.Row) -> date | None:
        """Its next day, or None: a thing may have none. One whose repeat cannot be read is told with its first."""
        if not item["on_date"]:
            return None
        first = date.fromisoformat(str(item["on_date"]))
        try:
            return self.reminders.day_ahead(item) or first
        except (KeyError, TypeError, ValueError):  # it must not keep everybody's notices back
            return first

    def _moment(self, item: sqlite3.Row) -> tuple[date | None, str | None]:
        return self._day_of(item), item["at_time"]

    def _says_it(self, said: str, person: str, move: _Move) -> bool:
        """Whether the filing's own line tells this person of the move: it alone moved the thing and nobody changed it
        since, the line has the new day (and last day) with its month and the thing's hour, and their reminders of it
        are as before, for it may promise the old ones; nor does it know that nothing reminds of the thing or of it
        this person any more, or that a reminder they set for another is off. What an old document did before it, its
        filing took for the thing as it was (#895): the hour is in the line, but another repeat, last day or a reminder
        gone is not."""
        item, rows = move.item, move.fresh
        if len({int(row["filing_id"]) for row in rows}) != 1:
            return False
        before = json.loads(rows[0]["change"])["before"]
        after = json.loads(rows[-1]["change"]).get("after") or move.now
        if not move.moved or _when_of(before) == _when_of(move.now):
            return False
        if rows[-1]["ended"] is None or float(item["updated_at"]) > float(rows[-1]["ended"]):
            return False
        if self._none_left(move) or move.took_off(person) or move.off(person) or before["rule"] != move.before["rule"]:
            return False
        if move.now != after or _reminds_of(before, person) != _reminds_of(move.now, person):
            return False
        day, last = self._day_of(item), item["end_date"]
        if day is None:
            return False
        if last is not None and last != move.before["end"] and not _names_day(said, date.fromisoformat(str(last))):
            return False
        return _names_day(said, day) and (not item["at_time"] or _names_time(said, str(item["at_time"])))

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

    def _sees(self, person: str, item: int) -> bool:
        """Whether they may see the thing now (#788)."""
        row = self.conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
        return matters.item_visible(self.conn, person, row)

    def _told(self, person: str, *, off_too: bool = False) -> set[int]:
        """The effects this person was told of. A turn of theirs in the chat told them of the thing, but not that a
        reminder they had set for another is off (#921): with `off_too` such a one counts as well."""
        rows = self.conn.execute(
            "SELECT j.value, e.change, n.outbound_key FROM filing_notice n, json_each(n.effects) j "
            "LEFT JOIN filing_effect e ON e.id = j.value AND e.kind = 'changed' "
            f"WHERE n.person_id = ? AND n.mode = 'fresh' AND NOT {matters.IN_VAIN}",
            (person,),
        ).fetchall()
        return {
            int(value)
            for value, change, key in rows
            if off_too
            or change is None
            or not str(key).startswith(matters.IN_CHAT)
            or person not in {author for author, _ in taken_off(self.conn, json.loads(change))}
        }

    def _quiet(self, now: float) -> bool:
        zone = self.reminders.zone
        return in_quiet_hours(datetime.fromtimestamp(now, zone), self.reminders.quiet, zone)

    def _tell(
        self, person: str, sender: str, effects: list[sqlite3.Row], now: float,
        moves: Mapping[int, _Move | None] | None = None, rehearse: bool = False, silent: bool = False,
    ) -> int:  # fmt: skip
        """`silent`: not a word of what was filed, only a question if there is one; all of it counts as told."""
        chat = self.members[person].telegram_id
        lines, added = ([], []) if silent else self._lines(person, sender, effects, moves)
        alone = sum(row["kind"] in TOLD for row in effects) == 1 and not any((moves or {}).values())
        key = f"filed:{person}:{effects[0]['id']}-{effects[-1]['id']}"
        sent = 0
        with transaction(self.conn):
            if lines:
                rows, buttons = [], []
                shown = [item for item, _ in added[:NO_BUTTONS]]
                labels, numbered = named_labels(
                    self.locale.text("filed_no_button"),
                    self.locale.text("filed_no_alone") if alone else None,
                    [self._called(person, item) for item in shown],
                    MESSAGE_CHARS - MORE_ROOM - len("\n".join(lines)),
                )
                for (_, at), line in zip(added, numbered, strict=False):  # Core's own line takes the number
                    if at is not None:
                        lines[at] = f"{line.split(' ', 1)[0]} {lines[at]}"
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
            if rehearse:
                raise _Rehearsed
        self.events.log("filing_told", {"person": person, "effects": len(effects)})
        return sent

    def _lines(
        self,
        person: str,
        sender: str | None,
        effects: list[sqlite3.Row],
        moves: Mapping[int, _Move | None] | None = None,
    ) -> tuple[list[str], list[tuple[sqlite3.Row, int | None]]]:
        """The filings' own lines, or Core's plain ones; and the items added, each with the number of its plain line.
        Another person's copy takes a filing's own line only when the record is the family's, so a personal record
        stays its sender's (the final review's I7). Nobody's takes one when some of what the filing did does not concern
        them or was dealt with in the chat, or when a thing of it changed since the line was written: a plain line says
        how it is now (#867). An added item someone dropped since is left out (M2), and a payment someone undid
        (#680); a new period is told with no button (I9). What was paid since is not asked for (#784): its filing's own
        line is not taken; a new bill, whose next days still come, is told as paid, and a period only to who did not
        pay it. Nothing is told of a thing they may not see now (#788), but that a moved one reminds them no more.
        `moves`: the things moved that have a line here, each by its first filing (#874). What was forgotten or is kept
        from this person since is in no line (#1153): a filing's own that says it is not taken."""
        lines: list[str] = []
        added: list[tuple[sqlite3.Row, int | None]] = []
        by_filing: dict[int, list[sqlite3.Row]] = {}
        for row in effects:
            if row["kind"] in TOLD:
                by_filing.setdefault(int(row["filing_id"]), []).append(row)
        moved_by: dict[int, list[_Move]] = {}
        for move in (moves or {}).values():
            if move is not None:
                moved_by.setdefault(int(move.told_by["filing_id"]), []).append(move)
        for filing in sorted({*by_filing, *moved_by}):
            rows, its_moves = by_filing.get(filing, []), moved_by.get(filing, [])
            items = {
                int(row["item_id"]): self.conn.execute("SELECT * FROM item WHERE id = ?", (row["item_id"],)).fetchone()
                for row in rows
            }
            since = {int(row["id"]): paid_since(self.conn, row) for row in rows if row["kind"] != "closed"}
            paid = {effect: payer for effect, payer in since.items() if payer is not None}
            kept = [
                row
                for row in rows
                if (row["kind"] != "period" or paid.get(int(row["id"])) != person)
                and matters.item_visible(self.conn, person, items[int(row["item_id"])])
                and (row["kind"] != "added" or items[int(row["item_id"])]["state"] == "open")
                and (row["kind"] != "closed" or still_closed(self.conn, row))
            ]
            everything = self.conn.execute(
                f"SELECT COUNT(*) FROM filing_effect WHERE filing_id = ? AND kind IN ({_TOLD_SQL})", (filing,)
            ).fetchone()[0]
            of = rows[0] if rows else its_moves[0].told_by
            mine, said = person == of["sender"], of["said"]
            changed = {int(row["id"]) for row in kept if self._changed(row, items[int(row["item_id"])])}
            own = bool(said) and not paid and not changed and len(kept) == len(rows) == everything
            own = own and (mine or of["record_space"] == "shared")
            own = own and all(self._says_it(str(said), person, move) for move in its_moves)
            own = own and not self._moved_silently(filing)  # which has a line of its own, that says of which document
            # of two of the same moment the words may name one alone
            others = [item for number, item in items.items() if number not in {int(m.item["id"]) for m in its_moves}]
            when = [self._moment(item) for item in (*(move.item for move in its_moves), *others)]
            own = own and all(when.count(self._moment(move.item)) == 1 for move in its_moves)
            own = own and not self._waits(filing, effects)
            if own and self.reminders.says_more(person, str(said), self._came(of)):
                own, changed = False, {int(row["id"]) for row in kept if row["kind"] == "added"}  # with its day
            if own:
                lines.append(str(said))
            for row in kept:
                item = items[int(row["item_id"])]
                if not own:
                    line = self._plain(row, item, paid=int(row["id"]) in paid, name=self._called(person, item))
                    line += self._as_it_is(item, person) if int(row["id"]) in changed else ""
                    lines.append(self._as_of_a_mail(person, filing, line))
                if row["kind"] == "added":
                    added.append((item, None if own else len(lines) - 1))
            for move in [] if own else its_moves:
                lines.append(self._as_of_a_mail(person, filing, self._move_line(person, move)))
        return lines, added

    def _came_done(self, person: str, effects: list[sqlite3.Row]) -> bool:
        """All that these filings would tell somebody else was done before they could hear of it (#1047): a bill or a
        period paid by now, by whoever or by its own paper. That one they knew of is paid is news, as one of a bill
        that was there before and that a morning reminded them of: nobody pays twice."""
        made: set[tuple[str, int]] = set()
        closed: list[sqlite3.Row] = []
        for row in effects:
            item = self.conn.execute("SELECT * FROM item WHERE id = ?", (row["item_id"],)).fetchone()
            if row["kind"] not in TOLD or not matters.item_visible(self.conn, person, item):
                continue
            if row["kind"] == "closed":
                closed += [row] if still_closed(self.conn, row) else []
                continue
            if (row["kind"] == "period" or item["state"] == "open") and not self._period_paid(row, item):
                return False
            if row["kind"] == "period" and self._reminded_of_period(person, int(row["row_id"])):
                return False
            made.add(("item", int(item["id"])) if row["kind"] == "added" else ("period", int(row["row_id"])))
        return bool(made) and all(
            ("item", int(row["item_id"])) in made or ("period", int(row["row_id"] or 0)) in made for row in closed
        )

    def _reminded_of_period(self, person: str, period: int) -> bool:
        reminded = self.conn.execute(
            "SELECT 1 FROM bill_nudge n JOIN bill_nudge_line l ON l.nudge_id = n.id, json_each(l.row_ids) j "
            "WHERE n.person_id = ? AND n.state = 'sent' AND j.value = ? LIMIT 1",
            (person, period),
        )
        return reminded.fetchone() is not None

    def _period_paid(self, effect: sqlite3.Row, item: sqlite3.Row) -> bool:
        """The period this filing gave a bill (a new bill's first one) is paid by now, the filing's own payment too."""
        if not item["nudge"] and effect["row_id"] is None:  # a thing done once is no bill: its next day still comes
            return False
        period = self.conn.execute(
            "SELECT state FROM due_period WHERE id = COALESCE(?, (SELECT id FROM due_period WHERE item_id = ? "
            "AND state != 'dropped' ORDER BY id LIMIT 1))",
            (effect["row_id"], item["id"]),
        ).fetchone()
        return period["state"] == "done" if period is not None else paid_since(self.conn, effect) is not None

    def _waits(self, filing: int, effects: list[sqlite3.Row]) -> bool:
        """This filing moved a thing whose line is still to come: its own words may speak of it too soon."""
        here = {int(row["id"]) for row in effects}
        did = self.conn.execute("SELECT id FROM filing_effect WHERE filing_id = ? AND kind = 'changed'", (filing,))
        return any(int(row["id"]) not in here for row in did)

    def _changed(self, effect: sqlite3.Row, item: sqlite3.Row) -> bool:
        """A thing the filing added is not as it left it: changed since, or given a reminder by somebody's turn. Until
        it ended it changed the thing itself, unless somebody dealt with it in the chat meanwhile."""
        if effect["kind"] != "added":
            return False
        made = max(float(effect["created_at"]), float(item["created_at"]))
        updated = float(item["updated_at"])
        if updated > max(made, float(effect["ended"] or 0)):
            return True
        in_chat = self.conn.execute(
            f"SELECT 1 FROM filing_notice WHERE outbound_key LIKE '{matters.IN_CHAT}%' "
            "AND json_extract(effects, '$[0]') = ? LIMIT 1",
            (effect["id"],),
        ).fetchone()
        if self.conn.execute(  # a later document moved it, within the same second even
            "SELECT 1 FROM filing_effect WHERE item_id = ? AND kind = 'changed' AND id > ? LIMIT 1",
            (item["id"], effect["id"]),
        ).fetchone():
            return True
        return (updated > made and in_chat is not None) or any(
            float(row["created_at"]) > made for row in self._set_in_chat(int(item["id"]))
        )

    def _as_it_is(self, item: sqlite3.Row, person: str) -> str:
        """The thing's day, time and reminders as they are now, after its name, to who may see it. A bill's are its
        periods' own."""
        day = self.reminders.day_ahead(item)
        if item["nudge"] or day is None or not matters.item_visible(self.conn, person, item):
            return ""
        when = f"{day:%d.%m}" + (f" {item['at_time']}" if item["at_time"] else "")
        times = self._times(self.reminders.on_item(int(item["id"]), ("active",)), person)
        return f", {when}" + (f". {self.locale.text('filed_reminds').format(times=times)}" if times else "")

    def _times(self, reminders: list[sqlite3.Row], person: str) -> str:
        """When each comes next, and to whom if not to this person alone."""
        found = []
        for row in reminders:
            moment, people = self.reminders.to_come(row), json.loads(row["recipients"])
            if moment is None and (goes_on := self.reminders.goes_on(int(row["id"]))) is not None:
                moment, people = goes_on
            if moment is not None:
                found.append((moment, "" if people == [person] else f" ({self.reminders.who(person, people)})"))
        return ", ".join(f"{self.reminders.when(moment)}{who}" for moment, who in sorted(found))

    def _set_in_chat(self, item: int) -> list[sqlite3.Row]:
        """The thing's reminders to come that a person asked for, not a filing. One whose run is not known, as after a
        document gave the thing another name, is a filing's when it was made while one of the thing's filings ran."""
        return [
            row
            for row in self.reminders.on_item(item)
            if not str(row["run_id"] or "").startswith(JOB_PREFIX)
            and (row["state"] == "active" or self.reminders.still_again(int(row["id"])))
            and not (
                row["run_id"] is None
                and self.conn.execute(
                    "SELECT 1 FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id WHERE e.item_id = ? "
                    "AND ? BETWEEN COALESCE(f.started_at, f.queued_at) AND COALESCE(f.ended_at, ?)",
                    (item, row["created_at"], row["created_at"]),
                ).fetchone()
            )
        ]

    def _as_of_a_mail(self, person: str, filing: int, line: str) -> str:
        """#986: marked so when its paper came by mail and nobody said yes to what is to be paid in it. Who wrote it is
        named to who may read it (#1311)."""
        paper = self.conn.execute(
            "SELECT p.sender, p.shown, e.space_id FROM filing f JOIN mail_paper p ON p.evidence_id = f.evidence_id "
            "JOIN evidence e ON e.id = f.evidence_id WHERE f.extraction_id = ? AND p.accepted_at IS NULL",
            (filing,),
        ).fetchone()
        if paper is None:
            return line
        known = paper["space_id"] in matters.visible_spaces(person)
        sender = sent_by(self.locale, paper) if known else self.locale.text("mail_unknown")
        return self.locale.text("mail_says").format(sender=sender, line=line)

    def _came(self, effect: sqlite3.Row) -> float:
        """When the paper of this filing came: what it says is as old. One with no time, when it was filed (#1153)."""
        [record] = self.conn.execute(
            "SELECT evidence_id FROM filing WHERE extraction_id = ?", (effect["filing_id"],)
        ).fetchone()
        return matters.came_at(self.conn, str(record)) or float(effect["created_at"])

    def _called(self, person: str, item: sqlite3.Row) -> str:
        """The thing's words for this person (#1153)."""
        return self.reminders.named_to(person, item, str(item["text"]))

    def _plain(self, effect: sqlite3.Row, item: sqlite3.Row, *, paid: bool = False, name: str) -> str:
        if effect["kind"] == "period":
            period = self.conn.execute(
                "SELECT COALESCE(label, due_on) FROM due_period WHERE id = ?", (effect["row_id"],)
            ).fetchone()
            named = "" if period is None else str(period[0])
            if paid:
                return str(self.locale.text("filed_added_paid").format(text=f"{name}, {named}"))
            return str(self.locale.text("filed_period").format(text=name, period=named))
        bill = item["nudge"] or effect["row_id"] is not None  # else a thing done, which nobody pays for
        added = "filed_added_paid" if paid and bill else "filed_added"
        key = added if effect["kind"] == "added" else "filed_closed"
        return str(self.locale.text(key).format(text=name))

    def _ask(self, person: str, chat: int, effects: list[sqlite3.Row], now: float) -> int:
        """The oldest question among these effects, if none of them was asked yet; the others are never asked, nor one
        whose period was paid meanwhile (#784), nor one of a record this person may not read (#1311)."""
        filings = sorted({int(row["filing_id"]) for row in effects if row["kind"] == "asked"})
        if not filings:
            return 0
        marks = ", ".join("?" * len(filings))
        question = self.conn.execute(
            f"SELECT * FROM payment_question WHERE filing_id IN ({marks}) AND person_id = ? AND state = 'pending' "
            "AND NOT EXISTS (SELECT 1 FROM due_period d WHERE d.id = row_id AND d.state = 'done') "
            "AND EXISTS (SELECT 1 FROM filing f JOIN evidence e ON e.id = f.evidence_id "
            "WHERE f.extraction_id = filing_id AND e.space_id IN (?, ?)) ORDER BY created_at, id LIMIT 1",
            (*filings, person, *matters.visible_spaces(person)),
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
        """Once no silent filing waits: what the silent filings did that concerns the owner, in one short message to the
        owner (#680): the filings' own lines when there are two at most, else counts. True when it went."""
        now = self.clock()
        if self._catches_up() or self._quiet(now):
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
                "SELECT e.*, ev.authenticated_subject AS sender, ev.space_id AS record_space, f.said, "
                "f.ended_at AS ended FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id "
                "JOIN evidence ev ON ev.id = f.evidence_id "
                f"WHERE f.fresh = 0 AND f.state = 'done' AND e.kind IN ({_TOLD_SQL}) ORDER BY e.id"
            )
            if int(row["id"]) not in told
        ]
        ours, rows = self._ours(rows)
        if not rows:
            return False
        text = self._caught_up(ours)
        moves = self._old_moves(self.owner, now) if text else []  # first, with a message that goes anyway (#895)
        text = "\n".join([*self._old_lines(self.owner, moves), text])
        key = f"catchup:{rows[0]['id']}-{rows[-1]['id']}"
        with transaction(self.conn):
            if moves:
                self._old_told(self.owner, moves, now)
            sent = bool(text) and self.outbox.enqueue_text(key, self.members[self.owner].telegram_id, text)
            self.conn.execute(  # all of them told, the ones that are not the owner's too: never told after
                "INSERT INTO filing_notice(person_id, mode, effects, outbound_key, state, created_at, sent_at) "
                "VALUES (?, 'catchup', ?, ?, 'sent', ?, ?)",
                (self.owner, json.dumps([int(row["id"]) for row in rows]), key, now, now),
            )
        self.events.log("catchup_told", {"effects": len(rows), "told": len(ours)})
        return sent

    def _ours(self, rows: list[sqlite3.Row]) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
        """What concerns the owner, and all that is told by it; without the things whose line cannot be made (#913)."""
        ours: list[sqlite3.Row] = []
        aside: set[int] = set()

        def broken(some: list[sqlite3.Row], exc: Exception) -> None:
            which = [int(row["id"]) for row in some]
            self._set_aside(self.owner, which, exc)
            aside.update(which)

        for row in rows:
            try:
                if self.owner in self._concerned(row, str(row["sender"])) and self._sees(
                    self.owner, int(row["item_id"])
                ):
                    ours.append(row)
            except Exception as exc:
                broken([row], exc)
        try:
            self._caught_up(ours)
        except Exception:
            for some in _by_thing(ours):
                try:
                    self._caught_up(some)
                    self._catchup_text(some)
                except Exception as exc:
                    broken(some, exc)
            ours = [row for row in ours if int(row["id"]) not in aside]
            try:
                self._caught_up(ours)
            except Exception as exc:  # each can be told, and all of them cannot
                broken(ours, exc)
        return [row for row in ours if int(row["id"]) not in aside], [r for r in rows if int(r["id"]) not in aside]

    def _caught_up(self, ours: list[sqlite3.Row]) -> str:
        """Empty when all of it was dropped since: nothing to say (re-review)."""
        lines = self._lines(self.owner, None, ours)[0]
        return "\n".join(lines) if len(lines) <= CATCHUP_LINES else self._catchup_text(ours)

    def _gone_through(self, told: Collection[int]) -> int:
        """The documents filed silently since the last such message: the family's, the owner's own, and those whose
        filings are told now (a member's receipt closes a household bill)."""
        return int(
            self.conn.execute(
                "SELECT COUNT(*) FROM filing f JOIN evidence e ON e.id = f.evidence_id WHERE f.fresh = 0 "
                "AND f.state = 'done' AND (f.extraction_id IN (SELECT value FROM json_each(?)) "
                "OR (e.space_id IN ('shared', ?) AND f.ended_at > COALESCE((SELECT MAX(n.created_at) "
                "FROM filing_notice n JOIN outbound o ON o.idempotency_key = n.outbound_key "
                "WHERE n.mode = 'catchup'), 0)))",
                (json.dumps(sorted(told)), f"personal:{self.owner}"),
            ).fetchone()[0]
        )

    def _catchup_text(self, effects: list[sqlite3.Row]) -> str:
        """The catch-up in counts (#680): the bills it touched that are reminded of, how many of them are paid, which
        periods wait today, which periods nothing reminds of, what else it closed, and what else it added. A bill
        is known by its nudge or a period a document gave it, never by its text: `due` is a check-up too. Empty when
        nothing is left of it."""
        did: dict[int, set[str]] = {}
        given: dict[int, dict[int, sqlite3.Row]] = {}  # a bill's periods a document gave, by row
        paid: dict[int, list[sqlite3.Row]] = {}  # the periods it closed
        for row in effects:
            if row["kind"] == "closed" and not still_closed(self.conn, row):
                continue
            item = int(row["item_id"])
            did.setdefault(item, set()).add(str(row["kind"]))
            if row["row_id"] is not None:
                period = self.conn.execute("SELECT * FROM due_period WHERE id = ?", (row["row_id"],)).fetchone()
                if row["kind"] != "closed" or period["made_by"] == "filing":  # `done` finds any day's row by itself
                    given.setdefault(item, {})[int(period["id"])] = period
                if row["kind"] == "closed":
                    paid.setdefault(item, []).append(period)
        today = datetime.fromtimestamp(self.clock(), self.reminders.zone).date().isoformat()
        waiting = self._waiting(did, given, today)
        waits: dict[int, list[sqlite3.Row]] = {}
        for row in waiting:
            waits.setdefault(int(row["item_id"]), []).append(row)
        bills: list[int] = []
        dates = birthdays = 0
        closed: list[str] = []
        alone: list[str] = []  # bills and periods nothing reminds of
        names: dict[int, str] = {}  # as the owner is told them
        for item, kinds in did.items():
            row = self.conn.execute(
                "SELECT i.*, COALESCE(m.state, 'open') AS thing FROM item i LEFT JOIN matter m ON m.id = i.matter_id "
                "WHERE i.id = ?",
                (item,),
            ).fetchone()
            names[item] = self._called(self.owner, row)
            live = row["state"] == "open" and row["thing"] == "open"
            bill = bool(row["nudge"]) or item in given
            unpaid = [period for period in given.get(item, {}).values() if period["state"] != "done"]
            late = [period for period in unpaid if self._past_end(period, row)]
            promised = live and bill and self._reminds(row, today, item in waits, bool(late))
            if promised:
                bills.append(item)
            elif "closed" in kinds:
                closed.append(names[item])
            if live and bill:
                shown = {int(period["id"]) for period in waits.get(item, [])}
                missed = late if promised else [period for period in unpaid if int(period["id"]) not in shown]
                alone += [self._period_named(names[item], period) for period in missed]
                if not (promised or given.get(item) or shown or "closed" in kinds):
                    alone.append(self._short(names[item]))
            if live and "added" in kinds and not bill:
                if self._birthday(row):
                    birthdays += 1
                else:
                    dates += 1
        if not (bills or waiting or alone or dates or birthdays or closed):
            return ""
        text = self.locale.text
        first = text("catchup_header").format(n=self._gone_through({int(row["filing_id"]) for row in effects}))
        if bills:
            first += f" {self.locale.count('bills', len(bills))}{self._paid(bills, paid, waits)}."
        lines = [first]
        if waiting:
            named = [self._period_named(names[int(row["item_id"])], row) for row in waiting]
            lines.append(text("catchup_waiting").format(items=self._named(named)))
        if alone:
            lines.append(text("catchup_alone").format(items=self._named(alone)))
        if closed:
            lines.append(text("catchup_closed").format(items=self._named([self._short(name) for name in closed])))
        added = [self.locale.count(key, n) for key, n in (("dates", dates), ("birthdays", birthdays)) if n]
        last = [text("catchup_ask")]
        if added:
            key = "catchup_added_too" if bills else "catchup_added"
            last.insert(0, text(key).format(items=text("nudge_and").join(added)))
        return "\n".join([*lines, " ".join(last)])[:MESSAGE_CHARS]

    def _short(self, name: object) -> str:
        name = str(name)
        return name if len(name) <= NAME_CHARS else name[: NAME_CHARS - 1].rstrip() + "…"

    def _period_named(self, name: object, period: sqlite3.Row) -> str:
        """A bill and its period, by the period's label or its day."""
        when = period["label"] or f"{date.fromisoformat(str(period['due_on'])):%d.%m}"
        if not period["label"] and expected(self.conn, period):  # #1046
            when = self.locale.text("about_day").format(day=when)
        return str(self.locale.text("catchup_period").format(text=self._short(name), period=when))

    def _named(self, names: list[str]) -> str:
        """At most five by name, then "and N more"."""
        more = [self.locale.text("filed_more").format(n=len(names) - NAMED)] if len(names) > NAMED else []
        return "; ".join([*names[:NAMED], *more])

    def _waiting(self, items: Collection[int], given: Collection[int], today: str) -> list[sqlite3.Row]:
        """The open periods of the bills among these items whose day has come, the oldest first: as the morning's
        message has them (`nudges.KEPT`), those of a bill not nudged, which a document gave a period, too."""
        return self.conn.execute(
            "SELECT r.*, i.text FROM due_period r JOIN item i ON i.id = r.item_id "
            "LEFT JOIN matter m ON m.id = i.matter_id WHERE r.state = 'open' AND i.state = 'open' AND i.kind = 'due' "
            "AND (i.nudge = 1 OR i.id IN (SELECT value FROM json_each(?))) "
            f"AND (i.end_date IS NULL OR {end_day('r', 'i.nudge')} <= i.end_date) "
            "AND COALESCE(m.state, 'open') = 'open' "
            "AND r.due_on <= ? AND i.id IN (SELECT value FROM json_each(?)) ORDER BY r.due_on, r.item_id, r.cycle",
            (json.dumps(list(given)), today, json.dumps(list(items))),
        ).fetchall()

    def _past_end(self, period: sqlite3.Row, item: sqlite3.Row) -> bool:
        """Nothing reminds of this period: it is after the item's end."""
        found = self.conn.execute(
            f"SELECT {end_day('r', '?')} > ? FROM due_period r WHERE r.id = ?",
            (item["nudge"], item["end_date"], period["id"]),
        ).fetchone()
        return found is not None and bool(found[0])

    def _reminds(self, item: sqlite3.Row, today: str, waits: bool, late: bool) -> bool:
        """Something will remind of the bill, by the morning's message or a reminder of its own: before its end, or
        after it while a period waits or a bill's paper is still to come due; with a period wholly after its end, which
        neither names, only of another one."""
        end = item["end_date"]
        over = end is not None and end < today
        if over and not waits and not item["nudge"]:
            return False
        if (late or over) and not self.conn.execute(
            f"SELECT 1 FROM due_period WHERE item_id = ? AND state = 'open' AND {end_day('due_period', '?')} <= ?",
            (item["id"], item["nudge"], end),
        ).fetchone():
            return False
        return bool(item["nudge"]) or bool(
            self.conn.execute("SELECT 1 FROM reminder WHERE item_id = ? AND state = 'active'", (item["id"],)).fetchone()
        )

    def _birthday(self, item: sqlite3.Row) -> bool:
        """A yearly event whose text says so, in any language Core knows; another yearly day counts as a date."""
        yearly = item["kind"] == "event" and '"yearly"' in str(item["rule"])
        return yearly and any(word in str(item["text"]).lower() for word in birth_words())

    def _paid(
        self, bills: list[int], paid: Mapping[int, list[sqlite3.Row]], waits: Mapping[int, list[sqlite3.Row]]
    ) -> str:
        """How many of the bills it saw paid; for a month, when each paid period's label names that one. A bill that
        waits for another period is among them only when that month is named and what waits names another."""
        month = self._one_month([row for item in bills for row in paid.get(item, [])])
        done = [
            item
            for item in bills
            if item in paid
            and all(month is not None and self._month(row["label"]) not in (None, month) for row in waits.get(item, []))
        ]
        if not done:
            return ""
        month = self._one_month([row for item in done for row in paid[item]])
        named = ""
        if month is not None:
            names = [name.strip() for name in self.locale.text("month_names").split(",")]
            named = self.locale.text("catchup_month").format(month=names[month - 1])
        if len(done) == len(bills):
            return self.locale.text("catchup_paid_one" if len(done) == 1 else "catchup_paid_all").format(month=named)
        return self.locale.count("paid", len(done), month=named)

    def _one_month(self, rows: list[sqlite3.Row]) -> int | None:
        """The one month all these periods' labels name, of one year (a label with no year fits any)."""
        months = {self._month(row["label"]) for row in rows}
        years = {year for row in rows for year in re.findall(r"\d{4}", str(row["label"] or ""))}
        return months.pop() if len(months) == 1 and len(years) <= 1 else None

    def _month(self, label: object) -> int | None:
        """The month a period's label names, when it names one."""
        words = re.findall(r"[^\W\d_]+", str(label or "").lower())
        found = {month_words()[word] for word in words if word in month_words()}
        return found.pop() if len(found) == 1 else None

    # ---- presses -----------------------------------------------------------------------------------------------------
    def no_pressed(self, button: sqlite3.Row, person: str | None) -> bool:
        """ "Not needed": the first press drops the item; every copy is spent, the other ones marked with who did. The
        item goes first: a stop between the two leaves a button that still answers, not a bill nobody can refuse
        (#602). A thing somebody set reminders for in the chat stays with those: only the filing's go, and the answer
        says so (#867)."""
        action = str(button["action"])
        tail = action[len(NO_ACTION) :]
        if person is None or person not in self.members or not tail.isdigit():
            return False
        if not self.conn.execute(
            "SELECT 1 FROM button_action WHERE id = ? AND used_at IS NULL", (button["id"],)
        ).fetchone():
            return False
        key, chat = str(button["outbound_key"]), int(button["chat_id"])
        if self._kept(button, person, int(tail)):
            return True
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

    def _kept(self, button: sqlite3.Row, person: str, item: int) -> bool:
        """The press when the thing has reminders set in the chat: it stays with them, and this copy alone is spent."""
        row = self.conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
        theirs = self._set_in_chat(item) if row is not None and row["state"] == "open" else []
        if not theirs:
            return False
        key, chat = str(button["outbound_key"]), int(button["chat_id"])
        self.reminders.take_off(person, item, keep=[int(one["id"]) for one in theirs])
        text = self._kept_words(person, self._called(person, row), theirs)
        with transaction(self.conn):
            self.conn.execute("UPDATE button_action SET used_at = ? WHERE id = ?", (str(self.clock()), button["id"]))
            self.outbox.enqueue_text(f"filed_kept:{button['id']}", chat, text, reply_to=self.outbox.message_id(key))
        self.outbox.retire_buttons(key, chat, str(button["id"]))
        self.events.log("filing_no_kept", {"item": item})
        return True

    def _kept_words(self, person: str, name: str, theirs: list[sqlite3.Row]) -> str:
        """Why the thing stays (#881): who asked for its reminders, and when those come."""
        moments, more = [], False
        for one in theirs:
            again = self.reminders.goes_on(int(one["id"]))  # today's repeats, beside the reminder's own next time
            coming = [self.reminders.to_come(one), None if again is None else again[0]]
            moments += [moment for moment in coming if moment is not None]
            more = more or self.reminders.repeats_after(one, coming[0])
            more = more or (again is not None and self.reminders.again_after(int(one["id"])))
        why, askers = "", {str(one["created_by"]) for one in theirs}
        if moments:
            one_known = len(askers) == 1 and askers <= self.members.keys()
            key = "yours" if askers == {person} else "theirs" if one_known else "ours"
            when = days(self.locale, moments, self.reminders.zone_now(), more)
            who = ", ".join(self.reminders.names(sorted(askers)))
            why = self.locale.text(f"filed_kept_{key}").format(who=who, when=when)
        short = nested(brief(name), self.locale.text("filed_kept_quotes"))
        return self.locale.text("filed_kept").format(name=short, why=why)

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
        """A week unanswered: the question goes, its buttons retired; nothing changes. A silent filing's doubt waits for
        the bill's reminder however long that is, and goes when the period is open no more (#851)."""
        limit = self.clock() - QUESTION_SECONDS
        old = self.conn.execute(
            "SELECT q.* FROM payment_question q JOIN filing f ON f.extraction_id = q.filing_id "
            "JOIN due_period d ON d.id = q.row_id WHERE q.state IN ('pending', 'asked') AND CASE WHEN f.fresh "
            "THEN q.created_at <= :limit ELSE d.state != 'open' OR q.asked_at <= :limit END",
            {"limit": limit},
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
