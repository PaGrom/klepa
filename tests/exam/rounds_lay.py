"""Puts an invented day of the exam of the looks (#638) into Core's tables, as the family's own talk and papers leave
them there: what was said, planned, kept, filed and told. Nothing of the day before stays."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from helpers import job_of, record
from klepa_core import matters, search
from klepa_core.dayfilter import sentences
from klepa_core.events import EventLog
from klepa_core.host.extraction import text_hash
from klepa_core.journal import InboundJournal
from klepa_core.knowledge import Knowledge, MessageSource, RecordSource
from klepa_core.recurrence import Rule
from klepa_core.rounds.ask_town import ASKED

from .rounds_days_of import LAID, NAMES, OUTSIDE, UNTOLD, Dates, Day, Wanted

GONE = (
    "round_pick", "round_matter", "round_question", "round_again", "find", "round", "round_interest", "round_mark",
    "taste", "module_seen", "module_call", "web_search_log", "when_words", "when_run", "filing_effect", "filing",
    "due_period", "reminder_firing", "reminder", "item", "fact", "entity", "extraction", "evidence_text", "job",
    "arrival", "evidence", "evidence_fts", "disclosure_log", "matter", "day_note", "note_forget",
)  # fmt: skip


class Laying:
    """`chats`: each person's Telegram id. `now` goes back while something of long ago is laid."""

    def __init__(
        self, conn: sqlite3.Connection, journal: InboundJournal, host_dir: Path, chats: Mapping[str, int],
        zone: ZoneInfo,
    ) -> None:  # fmt: skip
        self.conn, self.journal, self.host_dir, self.chats, self.zone = conn, journal, host_dir, chats, zone
        self.now = time.time()
        self.knowledge = Knowledge(conn, EventLog(conn), clock=lambda: self.now, zone=zone)
        self.keys: dict[str, str] = {}  # what the day's file calls a thing, and its key
        self.paper = self.calls = 0
        conn.execute("PRAGMA foreign_keys = OFF")
        for person in chats:
            conn.execute("INSERT OR REPLACE INTO round_pref(person_id, on_since) VALUES (?, 1)", (person,))
            for key in (f"day_notes_from:{person}", f"day_notes_told:{person}"):
                conn.execute("INSERT OR REPLACE INTO host_setting(key, value) VALUES (?, '1.0')", (key,))

    def clear(self) -> None:
        """Of the ledger only the people's own rows go: the numbers of the gateway's runs go on."""
        there = {row[0] for row in self.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in there.intersection(GONE):
            self.conn.execute(f"DELETE FROM {table}")
        for chat in self.chats.values():
            self.conn.execute("DELETE FROM host_message WHERE sender_id = ?", (chat,))
            self.conn.execute("DELETE FROM outbound WHERE chat_id = ? AND state = 'CONFIRMED'", (chat,))
        for note in self.host_dir.glob("workspace-m*/memory/*-day.md"):
            note.unlink()
        self.conn.execute("DELETE FROM host_setting WHERE key = ?", (ASKED,))
        self.keys.clear()

    # ---- the whole day -----------------------------------------------------------------------------------------------
    def lay(self, day: Day, dates: Dates, *, bare: bool = False) -> None:
        """`bare`: without what they wish and do not wish to hear."""
        self.clear()
        names = NAMES[day.language]
        if day.home:
            said = str(names["home"]).replace("{town}", day.home)
            self._old({"old": said, "ago": 200, "when": f"place: {day.home}"})
        plans = [dict(one) for one in names["quiet"][: day.quiet]]
        for one in [*plans, *dates.whole(list(day.laid))]:
            if bare and ("wish" in one or "mute" in one):
                continue
            kind = next(kind for kind in LAID if kind in one)
            key = getattr(self, f"_{kind}")(one | {"on": dates.day(one["on"])} if "on" in one else one, dates)
            if "key" in one and key is not None:
                self.keys[str(one["key"])] = key

    def box(self, day: Day, person: str) -> None:
        """What this person has not."""
        out = [module for module in (*OUTSIDE, *UNTOLD) if module not in day.box]
        out = ["web_search" if one == "web" else one for one in out]
        self.conn.execute("UPDATE round_pref SET without = ? WHERE person_id = ?", (json.dumps(out), person))

    def begin(self, number: int, look: Wanted) -> None:
        self.conn.execute(
            "INSERT INTO round(id, person_id, slot, state, queued_at) VALUES (?, ?, ?, 'queued', ?)",
            (number, look.person, f"exam {number}", time.time()),
        )
        self.conn.execute(
            "UPDATE round_again SET state = 'done', round_id = ? WHERE person_id = ? AND state = 'waiting' AND at <= ?",
            (number, look.person, time.time()),
        )

    # ---- what was said -----------------------------------------------------------------------------------------------
    def _at(self, ago: float) -> float:
        return time.time() - ago * 86400 - 900

    def _says(self, text: str, person: str, at: float) -> tuple[int, int]:
        """A message of theirs, answered long since: its number in the chat, and its row."""
        number = int(self.conn.execute("SELECT COALESCE(MAX(message_id), 0) + 1 FROM host_message").fetchone()[0])
        chat = self.chats[person]
        message = {"message_id": number, "chat": {"id": chat}, "from": {"id": chat, "first_name": "N"},
                   "date": int(at), "text": text}  # fmt: skip
        update = int(self.journal.next_offset() or 1)
        self.journal.append_batch([{"update_id": update, "message": message}], "2026-01-01T00:00:00+00:00")
        self.journal.mark(update, "done")
        made = self.conn.execute(
            "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at, "
            "answered_at) VALUES (?, 'text', ?, ?, ?, ?, ?, ?)",
            (update, chat, number, chat, int(at), at, at),
        )
        return number, int(made.lastrowid or 0)

    def _said(self, one: Mapping[str, Any], dates: Dates) -> None:
        self._says(one["said"], one.get("by", "first"), self._at(one.get("ago", 0)))

    def _note(self, one: Mapping[str, Any], dates: Dates) -> str:
        """Words of an earlier day whose first sentence became that day's note; one a day."""
        person, at = one.get("by", "first"), self._at(one.get("ago", 2))
        _, row = self._says(one["note"], person, at)
        day = datetime.fromtimestamp(at, self.zone)
        self.conn.execute(
            "INSERT INTO day_note(person_id, day, state, given, named, lines, queued_at) "
            "VALUES (?, ?, 'done', ?, '[1]', 1, 1)", (person, day.date().isoformat(), json.dumps([[row, 0]])),
        )  # fmt: skip
        k = self.conn.execute("SELECT k FROM member_mask WHERE person_id = ?", (person,)).fetchone()[0]
        path = self.host_dir / f"workspace-m{k}" / "memory" / f"{day.date().isoformat()}-day.md"
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.write_text(f'# {day.date()}\n- {day:%H:%M} "{sentences(one["note"])[0]}"\n', encoding="utf-8")
        return f"note:{row}.0"

    def _old(self, one: Mapping[str, Any], dates: Dates | None = None) -> str:
        """Something they once said and Klepa remembers. `when`: the words that a night's step wrote beside it."""
        person = one.get("by", "first")
        key = self._fact({"fact": one["old"], "by": person, "ago": one.get("ago", 150)})
        if one.get("when"):
            self.when(key.removeprefix("fact:"), str(one["when"]))
        return key

    def when(self, ref: str, words: str) -> None:
        for person in self.chats:
            self.conn.execute(
                "INSERT INTO when_words(kind, ref, person_id, words, state, at) VALUES ('fact', ?, ?, ?, ?, ?)",
                (ref, person, words or None, "words" if words else "hardly", time.time()),
            )

    def _fact(self, one: Mapping[str, Any], dates: Dates | None = None) -> str:
        person, self.now = one.get("by", "first"), self._at(one.get("ago", 1))
        number, _ = self._says(one["fact"], person, self.now)
        source = MessageSource(self.chats[person], number, one["fact"])
        return self._remember(one, person, one["fact"], one["fact"], source, external=False)

    def _remember(self, one: Mapping[str, Any], person: str, statement: str, quote: str, source: Any, *,
                  external: bool, kind: str | None = None, value: str | None = None) -> str:  # fmt: skip
        self.calls += 1
        kept = bool(one.get("kept"))
        done = self.knowledge.remember(
            person=person, space=f"personal:{person}" if kept else "shared", statement=statement, source=source,
            quote=quote, entity=one.get("entity"), entity_type="document" if external else "other", field_kind=kind,
            field_value=value, external=external, run_id="exam", call_id=str(self.calls),
        )  # fmt: skip
        self.now = time.time()
        return f"fact:{done.key}"

    # ---- plans -------------------------------------------------------------------------------------------------------
    def _plan(self, one: Mapping[str, Any], dates: Dates) -> str:
        """`kept`: theirs alone. `both`: the two of them have it. `says`: the words it was made of, if others;
        `mails`: a letter's are in it, so none of it is the family's."""
        person, at = one.get("by", "first"), self._at(one.get("ago", 5))
        self._says(one.get("says", one["plan"]), person, at - 20)
        kind, on = one.get("kind", "event"), one.get("on")
        item = matters.new_item(
            self.conn, space_id=f"personal:{person}" if one.get("kept") else "shared", created_by=person,
            text=one["plan"], rule=Rule("once"), kind=kind, on_date=on, todo=kind != "event", now=at,
        )  # fmt: skip
        until = None if "until" not in one else dates.day(one["until"])
        if one.get("both"):  # of a matter the two share
            made = self.conn.execute(
                "INSERT INTO matter(space_id, title, state, created_by, created_at, updated_at) "
                "VALUES ('shared', ?, 'open', ?, ?, ?)",
                (one["plan"], person, at, at),
            )
            matters.update_item(self.conn, item, at, matter_id=made.lastrowid)
        matters.update_item(self.conn, item, at, at_time=one.get("at"), end_date=until)
        for hour, before in one.get("reminder", []):
            assert on is not None
            self.conn.execute(
                "INSERT INTO reminder(space_id, created_by, recipients, text, rule, start_date, at_time, exact, "
                "night_ok, state, created_at, fired_until, item_id, days_before) "
                "VALUES ('shared', ?, ?, ?, '{\"kind\": \"once\"}', ?, ?, 0, 0, 'active', 1, 1, ?, ?)",
                (person, json.dumps(list(self.chats)), one["plan"], (on - timedelta(days=before)).isoformat(), hour,
                 item, before),
            )  # fmt: skip
        return f"item:{item}"

    # ---- papers ------------------------------------------------------------------------------------------------------
    def _paper(self, one: Mapping[str, Any], dates: Dates) -> str:
        """`facts`: what was read off it, each a statement that stands in its text, a kind and a day or a value; both
        are "" for one that sets no field, such as a passenger."""
        self.paper += 1
        person, name = one.get("by", "first"), f"exam-{self.paper}"
        record(self.conn, name, chat_id=self.chats[person], message_id=50_000 + self.paper, name=f"{one['paper']}.pdf")
        came = datetime.fromtimestamp(self._at(one.get("ago", 30)), UTC).isoformat()
        space = f"personal:{person}" if one.get("kept") else "shared"
        self.conn.execute(
            "UPDATE evidence SET space_id = ?, received_at = ?, authenticated_subject = ? WHERE id = ?",
            (space, came, person, name),
        )
        job_of(self.conn, name, "pdf", "done", one["text"])
        search.index_names(self.conn, name, f"{one['paper']}.pdf", None)
        search.index_pages(self.conn, name, [one["text"]])
        # it was read when it came: no run of the reader's reads it now
        made = self.conn.execute(
            "INSERT INTO extraction(evidence_id, text_hash, text_at, space_id, state, queued_at) "
            "VALUES (?, ?, 1e12, ?, 'done', 1)", (name, text_hash(self.conn, name), space),
        ).lastrowid  # fmt: skip
        self.conn.execute(
            "INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at) VALUES (?, ?, 1, 'done', 1)",
            (made, name),
        )
        key = f"paper:{name}"
        for statement, kind, value in one.get("facts", []):
            self.now = self._at(one.get("ago", 30))
            given = dates.day(value).isoformat() if kind.startswith("date") else str(value) or None
            source = RecordSource(name, 1, statement)
            key = self._remember(
                {"entity": one["paper"]} | dict(one), person, statement, statement, source, external=True,
                kind=kind or None, value=given,
            )  # fmt: skip
        return key

    def _bill(self, one: Mapping[str, Any], dates: Dates) -> str:
        """A bill of every month. `sums`: of its papers, the newest last; `paid`: that one is over too."""
        at, person = self._at(40), one.get("by", "first")
        self._says(one["bill"], person, at - 20)
        item = matters.new_item(
            self.conn, space_id="shared", created_by=person, text=one["bill"], rule=Rule("monthly", day=one["on"].day),
            kind="due", on_date=one["on"], todo=True, now=at,
        )  # fmt: skip
        for back, total in enumerate(reversed(one["sums"])):
            paper = self._paper({"paper": f"{one['bill']} {len(one['sums']) - back}", "ago": 3 + 30 * back,
                                 "text": f"{one['bill']}. Total {total}",
                                 "facts": [[f"Total {total}", "other:total", total]]},
                                dates)  # fmt: skip
            due, state = one["on"] - timedelta(days=30 * back), "open" if back == 0 and not one.get("paid") else "done"
            row = self.conn.execute(
                "INSERT INTO due_period(item_id, cycle, due_on, state, made_by, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'filing', 1, 1)", (item, due.isoformat(), due.isoformat(), state),
            ).lastrowid  # fmt: skip
            made = self.conn.execute(
                "SELECT extraction_id FROM filing "
                "WHERE evidence_id = (SELECT source_evidence_id FROM fact WHERE key = ?)",
                (paper.removeprefix("fact:"),),
            ).fetchone()[0]
            self.conn.execute(
                "INSERT INTO filing_effect(filing_id, kind, item_id, row_id, created_at) VALUES (?, 'period', ?, ?, 1)",
                (made, item, row),
            )
        return f"item:{item}"

    # ---- what they want, and what was before -------------------------------------------------------------------------
    def _wish(self, one: Mapping[str, Any], dates: Dates) -> str:
        person, at = one.get("by", "first"), self._at(one.get("ago", 20))
        number, _ = self._says(one["wish"], person, at)
        row = self.conn.execute(
            "INSERT INTO round_interest(person_id, words, chat_id, message_id, at) VALUES (?, ?, ?, ?, ?)",
            (person, one["wish"], self.chats[person], number, at),
        )
        return f"wish:{row.lastrowid}"

    def _mute(self, one: Mapping[str, Any], dates: Dates) -> None:
        """What they pressed or said they want no more of: a sort, a sender, or a matter by its name here."""
        kind, value = one["mute"], one["of"]
        self.conn.execute(
            "INSERT INTO taste(person_id, kind, value, at) VALUES (?, ?, ?, ?)",
            (one.get("by", "first"), kind, self.keys.get(value, value), self._at(3)),
        )

    def _told(self, one: Mapping[str, Any], dates: Dates) -> None:
        """What an earlier look told them of a thing."""
        person, at = one.get("by", "first"), self._at(one.get("ago", 1))
        number = int(self.conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM round").fetchone()[0])
        key = self.keys[one["told"]]
        self.conn.execute(
            "INSERT INTO round(id, person_id, slot, state, ending, queued_at, ended_at) "
            "VALUES (?, ?, ?, 'done', 'bring', ?, ?)", (number, person, f"before {number}", at, at),
        )  # fmt: skip
        self.conn.execute("INSERT INTO round_matter VALUES (?, ?, ?, 'told', ?)", (number, key, "1", at))
        self.conn.execute(
            "INSERT INTO find(round_id, person_id, about, sort, text, state, outbox_key, made_at, sent_at) "
            "VALUES (?, ?, ?, ?, ?, 'sent', ?, ?, ?)", (number, person, key, one["sort"], one["text"], "x", at, at),
        )  # fmt: skip

    def _again(self, one: Mapping[str, Any], dates: Dates) -> None:
        """What an earlier look put off to now."""
        asked: Sequence[Sequence[str]] = one.get("questions", [])
        self.conn.execute(
            "INSERT INTO round_again(person_id, about, set_by, at, because, questions, times, state, made_at) "
            "VALUES (?, ?, 'klepa', ?, ?, ?, 1, 'waiting', ?)",
            (one.get("by", "first"), self.keys[one["again"]], time.time() - 60, one["because"],
             json.dumps(asked, ensure_ascii=False), self._at(2)),
        )  # fmt: skip
