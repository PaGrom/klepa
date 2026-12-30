"""An invented family for the tests of the rounds (#638): what they said, planned and keep."""

import json
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from helpers import MEMBER, OWNER, record
from klepa_core import matters
from klepa_core.daynotes import DayNotes
from klepa_core.events import EventLog
from klepa_core.forgetting import Forgetting
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host.messages import OwnMessages
from klepa_core.knowledge import Knowledge, MessageSource, RecordSource
from klepa_core.privacy import PrivacyJournal
from klepa_core.recurrence import Rule
from klepa_core.rounds.own import Own
from klepa_core.week import Week

ZONE = ZoneInfo("Europe/Berlin")
CHATS = {"owner": OWNER, "member": MEMBER}
NAMES = {"owner": "Tom", "member": "Nora"}
TODAY = "2026-12-28"


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=ZONE).timestamp()


class Home:
    def __init__(self, core_db, tmp_path):
        self.cfg, self.conn, self.journal = core_db
        self.now = [at(f"{TODAY} 11:00")]
        self.clock = lambda: self.now[0]
        self.host = tmp_path / "host"
        self.messages = OwnMessages(self.conn, self.journal)
        self.own = Own(self.conn, self.messages, CHATS, NAMES, clock=self.clock)
        self.knowledge = Knowledge(self.conn, EventLog(self.conn), clock=self.clock, zone=ZONE)
        self.knowledge.journal = PrivacyJournal(
            self.conn, b"k" * 32, clock=lambda: datetime.fromtimestamp(self.now[0], UTC).isoformat()
        )
        self.number = 100
        events, members = self.knowledge.events, {member.person_id: member for member in self.cfg.members}
        self.week = Week(self.conn, Outbox(self.conn, None, events), self.cfg.locale, members, ZONE,
                         self.cfg.quiet_hours, True, events, clock=self.clock)  # fmt: skip
        for k, person in ((1, "owner"), (2, "member")):
            self.conn.execute(
                "INSERT OR IGNORE INTO member_mask(person_id, k, assigned_at) VALUES (?, ?, 0)", (person, k)
            )
            (self.host / f"workspace-m{k}" / "memory").mkdir(parents=True)
        self.forgetting = Forgetting(self.conn, self.host, list(CHATS), clock=self.clock)
        self.days = DayNotes(self.conn, self.messages, self.host, ZONE, CHATS, list(CHATS), self.forgetting, events,
                             clock=self.clock)  # fmt: skip

    def says(self, text, person="owner", *, when=None, forwarded=False):
        """A message of theirs, now or earlier; its number."""
        self.number += 1
        chat, said = CHATS[person], self.now[0] if when is None else at(when)
        message = {"message_id": self.number, "chat": {"id": chat}, "text": text, "from": {"first_name": "X"}}
        self.journal.append_batch([{"update_id": self.number, "message": message}], "t")
        self.conn.execute(
            "INSERT INTO host_message(source_update_id, chat_id, message_id, sender_id, date, kind, forwarded, "
            "created_at) VALUES (?, ?, ?, ?, ?, 'text', ?, ?)",
            (self.number, chat, self.number, chat, int(said), int(forwarded), said),
        )
        return self.number

    def plan(self, text, day, person="owner", *, said=None, made=None, space="shared", hour=None, until=None,
             rule=None, kind="event", source="person", fact=None, matter=None, **fields):  # fmt: skip
        """A plan made in the talk where it was said (`said`: the words, or False for none)."""
        when = self.now[0] - 5 * 86400 if made is None else at(made)
        if said is not False:
            keep, self.now[0] = self.now[0], when - 20
            self.says(said or text, person)
            self.now[0] = keep
        item = matters.new_item(
            self.conn, space_id=space, created_by=person, text=text, rule=rule or Rule("once"), kind=kind,
            on_date=None if day is None else date.fromisoformat(day), todo=kind != "event", source=source, fact=fact,
            now=when,
        )  # fmt: skip
        matters.update_item(self.conn, item, when, at_time=hour, end_date=until, matter_id=matter, **fields)
        return item

    def fact(self, statement, quote=None, person="owner", *, space="shared", message=None, paper=None, days_ago=0,
             about=None, kind=None, value=None, external=False, repeat=None):  # fmt: skip
        """Something Klepa remembers, told in a message (or taken from a paper); its key."""
        keep, self.now[0] = self.now[0], self.now[0] - days_ago * 86400
        quote = quote or statement
        if paper is not None:
            source = RecordSource(paper, 1, quote)
        else:
            number = self.says(quote, person) if message is None else message
            source = MessageSource(CHATS[person], number, quote)
        done = self.knowledge.remember(
            person=person, space=space if space == "shared" else f"personal:{person}", statement=statement,
            source=source, quote=quote, entity=about, entity_type="document" if about else "other", field_kind=kind,
            field_value=value, external=external, repeat=repeat, run_id="r", call_id=str(self.number),
        )  # fmt: skip
        self.now[0] = keep
        return done.key

    def forget(self, key, *, undo=False):
        ask = self.knowledge.restore if undo else self.knowledge.forget
        ask(("shared", "personal:owner"), "owner", f"fact:{key}")

    def keep(self, key, person="member"):
        """What the family knew is this person's alone from now on."""
        row = self.conn.execute(
            "SELECT f.statement, e.name FROM fact f LEFT JOIN entity e ON e.id = f.entity_id WHERE f.key = ?", (key,)
        ).fetchone()
        self.fact(row[0], person=person, space="personal", about=row[1])
        self.knowledge.keep_from_others(person, [key])

    def paper(self, name, person="owner", *, space="shared"):
        self.number += 1
        record(self.conn, name, chat_id=CHATS[person], message_id=self.number, name=f"{name}.pdf")
        self.conn.execute("UPDATE evidence SET space_id = ? WHERE id = ?", (space, name))
        return name

    def item(self, ident):
        return self.conn.execute("SELECT * FROM item WHERE id = ?", (ident,)).fetchone()

    def seen(self, ident, person="owner"):
        return self.own.item(person, self.item(ident))

    def seen_fact(self, key, person="owner"):
        rows = self.own.facts(person, "f.key = ?", key)
        return self.own.fact(person, rows[0]) if rows else None

    def note(self, text, day, person="owner", *, written=True):
        """A message of that day whose first sentence became the day's note."""
        self.says(text, person, when=f"{day} 14:00")
        row = self.conn.execute("SELECT MAX(id) FROM host_message").fetchone()[0]
        first = text.split(". ")[0] + ("." if ". " in text else "")
        self.conn.execute(
            "INSERT INTO day_note(person_id, day, state, given, named, lines, queued_at) "
            "VALUES (?, ?, 'done', ?, '[1]', 1, 1)", (person, day, json.dumps([[row, 0]])),
        )  # fmt: skip
        path = self.path(day, person)
        path.write_text(f'# {day}\n- 14:00 "{first}"\n' if written else f"# {day}\n")
        return f"note:{row}.0"

    def path(self, day, person="owner"):
        return self.host / f"workspace-m{1 if person == 'owner' else 2}" / "memory" / f"{day}-day.md"

    def wish(self, state, words="the green tiles"):
        self.conn.execute(
            "INSERT INTO note_forget(item, words, asker, agent, state, created_at, changed_at) "
            "VALUES ('words:1', ?, 'owner', 'm1', ?, 1, 1)", (words, state),
        )  # fmt: skip

    def wants(self, words="Tell me when the green tiles are back", person="owner"):
        """A wish of theirs for the looks."""
        return self.conn.execute(
            "INSERT INTO round_interest(person_id, words, chat_id, message_id, at) VALUES (?, ?, 1, 1, 1)",
            (person, words),
        ).lastrowid

    def reminder(self, item, hour, person="owner", before=0):
        self.conn.execute(
            "INSERT INTO reminder(space_id, created_by, recipients, text, rule, start_date, at_time, exact, night_ok, "
            "state, created_at, fired_until, item_id, days_before) "
            "VALUES ('shared', ?, ?, 'x', '{\"kind\": \"once\"}', '2027-01-01', ?, 0, 0, 'active', 1, 1, ?, ?)",
            (person, f'["{person}"]', hour, item, before),
        )
        return self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
