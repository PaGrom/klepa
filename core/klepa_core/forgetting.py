"""What "forget this" does to the notes (#627; docs/architecture.md: Forgetting a thing).

A hidden fact is out of Core's own answers, but a member's agent may have noted the same thing, in other words, in
`MEMORY.md` or `memory/*.md`. So each forget is a row here for every agent it concerns, and a look goes through that
agent's notes: a background turn of the reader names the lines about the thing, and Core takes them out and keeps them
for an undo. The model never writes a note here, and Core takes out nothing the model did not name.

A look covers the things that wait for one agent, in parts one after another when the notes are long. Nothing goes
before the last part has ended. Nothing but the notes is touched: the conversation, the journal and the snapshots keep
what was said, as the owner decided on 2026-12-22.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime
from datetime import time as clock_time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from . import notes
from .buttons import callback_data
from .db import transaction
from .durable import replace_atomically
from .knowledge import KEPT, Refused, normalize
from .privacy import LINE, line_print
from .recurrence import in_quiet_hours, quiet_end

if TYPE_CHECKING:
    from .gatekeeper.outbox import Outbox
    from .privacy import PrivacyJournal

log = logging.getLogger(__name__)

CAP = 10  # lines of one thing in one member's notes; above it nothing goes by itself
QUESTION_SECONDS = 86_400.0  # how long the asker may let more of them go
FORGET_ACTION = "forget_many:"  # their button
THINGS = 20  # things a look is for; the rest wait for the next one
PART_CHARS = 40_000  # of the notes in one prompt
NUMBER_CHARS = 8  # of a line's number and its end, about
NIGHT_SECONDS = 86_400.0  # after three failed tries the row is tried again a day later
REWRITES = 5  # times a note somebody else writes to is changed anew before it counts as a failure
VERSIONS = 5  # of a fact, the latest first: a note may hold an earlier value
SETTLE_SECONDS = 2.0  # from a line's removal until OpenClaw's watcher has seen it; before, its index may look fresh
ASKED = 200  # characters of a line the search is asked about; the start of a long one tells it from others
UNPROVEN = "l.removed_at IS NOT NULL AND l.returned_at IS NULL AND l.unfound_at IS NULL"
IN_FORCE = "('waiting', 'cleaned', 'reset', 'asked', 'failed')"  # not undone, and not at its end


def _talk(agent: str, key: str) -> str:
    """A session's chat and topic, without its agent."""
    return key.removeprefix(f"agent:{agent}:")


class Forgetting:
    """`members`: the person ids in the config; `busy`: whether a run of OpenClaw's own reads an agent's talk; `unsure`:
    tells the asker that a thing may still come up; `question`: asks them about more lines than the cap."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        host_dir: Path,
        members: Collection[str],
        *,
        busy: Callable[[str], bool] = lambda agent: False,
        unsure: Callable[[str, str], None] | None = None,
        question: Question | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = conn
        self.host_dir = host_dir
        self.members = members
        self.busy = busy
        self.unsure = unsure
        self.question = question
        self.held: Callable[[], bool] = lambda: False  # a restore's reset of the talks is still to come
        self.alert: Callable[[], object] | None = None  # a member's notes stay off after a restore
        self.journal: PrivacyJournal | None = None  # set by the app
        self.clock = clock

    # ---- what a person asks for --------------------------------------------------------------------------------------
    def open(self, item: str, asker: str, space: str, *, words: str | None = None, but: str | None = None) -> int:
        """A row for each agent the thing concerns: the asker's own for a personal one; for a shared one everybody's,
        also of somebody who left, whose notes stay (#703), `but` for who keeps it to themselves (#1039). In the
        caller's transaction."""
        now = self.clock()
        people = self.conn.execute("SELECT person_id, k FROM member_mask ORDER BY k").fetchall()
        concerned = [
            row for row in people
            if row["person_id"] != but and (space == "shared" or space == f"personal:{row['person_id']}")
        ]  # fmt: skip
        for row in concerned:
            agent = f"m{int(row['k'])}"
            # one asked for once more goes through the notes again: they may say it anew, or the last look failed
            again = self.conn.execute(
                "UPDATE note_forget SET state = 'waiting', reason = NULL, told_at = NULL, reset_at = NULL, "
                "not_before = 0, asker = ?, created_at = ?, changed_at = ? "
                "WHERE item = ? AND agent = ? AND state IN ('failed', 'cleaned', 'reset')",
                (asker, now, now, item, agent),
            )
            if again.rowcount:
                continue
            self.conn.execute(
                "INSERT INTO note_forget(item, words, asker, agent, state, away, created_at, changed_at) "
                "VALUES (?, ?, ?, ?, 'waiting', ?, ?, ?) ON CONFLICT DO NOTHING",
                (item, words, asker, agent, int(row["person_id"] not in self.members), now, now),
            )
        return len(concerned)

    def open_words(self, words: str, asker: str) -> str:
        """Something that is only in the notes, by the asker's own words: their own notes only. The id to undo it by.
        In the caller's transaction."""
        rows = self.conn.execute(
            "SELECT item, words FROM note_forget WHERE asker = ? AND words IS NOT NULL AND state != 'undone' "
            "ORDER BY id DESC",
            (asker,),
        ).fetchall()
        item = next((str(row["item"]) for row in rows if normalize(row["words"]) == normalize(words)), None)
        if item is None:
            item = f"words:{self.conn.execute('SELECT COALESCE(MAX(id), 0) + 1 FROM note_forget').fetchone()[0]}"
        if not self.open(item, asker, f"personal:{asker}", words=words):
            raise Refused("there are no notes of this person")
        return item

    def undo_words(self, item: str, asker: str) -> int:
        """As undo, of the asker's own forget by words."""
        row = self.conn.execute(
            "SELECT 1 FROM note_forget WHERE item = ? AND asker = ? AND words IS NOT NULL AND state != 'undone'",
            (item, asker),
        ).fetchone()
        if row is None:
            raise Refused("nothing this person asked to forget has this id")
        return self.undo(item)

    def undo(self, item: str, *, lost: list[str] | None = None) -> int:
        """Bring the thing back: its rows are closed, and its lines go to the end of their files, each only while the
        file holds fewer of them than before, and only once no other forget took it too. A line whose note cannot be
        written now waits for another undo. After a restore nobody asks for one: `lost` then takes the reason for each
        note that failed, one that is not there included, for nothing of it is made up, and the others go on. In the
        caller's transaction; how many lines came back."""
        taken = self.conn.execute(
            "SELECT l.*, f.agent FROM note_line l JOIN note_forget f ON f.id = l.forget_id "
            "WHERE f.item = ? AND l.removed_at IS NOT NULL AND l.returned_at IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM note_line o JOIN note_forget g ON g.id = o.forget_id "
            "JOIN note_forget h ON h.item = g.item AND h.agent = g.agent "
            "AND h.state != 'undone' "  # the other thing is forgotten, perhaps for the second time
            "WHERE g.item != f.item AND o.look_id = l.look_id "
            "AND o.path = l.path AND o.line = l.line AND o.nth = l.nth AND o.removed_at IS NOT NULL) ORDER BY l.id",
            (item,),
        ).fetchall()
        files: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)
        for row in taken:
            files[(str(row["agent"]), str(row["path"]))].append(row)
        back = 0
        for (agent, path), rows in files.items():
            try:
                back += self._put_back(agent, path, rows, sure=lost is not None)
            except OSError as exc:
                if lost is None:
                    raise
                lost.append(type(exc).__name__)
        for row in self.conn.execute(
            "SELECT id FROM note_forget WHERE item = ? AND state = 'asked'", (item,)
        ).fetchall():
            self._answered(int(row["id"]))
        self.conn.execute(
            "UPDATE note_forget SET state = 'undone', changed_at = ? WHERE item = ? AND state != 'undone'",
            (self.clock(), item),
        )
        return back

    def _put_back(self, agent: str, path: str, rows: Sequence[sqlite3.Row], sure: bool) -> int:
        workspace = self.host_dir / f"workspace-{agent}"
        if sure and not os.path.lexists(workspace / path):
            raise OSError("a note is not there")
        added: list[sqlite3.Row] = []

        def change(lines: list[str]) -> list[str] | None:
            added.clear()
            if lines and lines[-1] == "":  # the last line had its end
                lines.pop()
            for row in rows:
                if lines.count(row["line"]) < int(row["equal"]):
                    lines.append(str(row["line"]))
                    added.append(row)
            return [*lines, ""] if added else None

        folder = (workspace / path).parent
        if notes.is_folder(workspace) and not os.path.lexists(folder):
            folder.mkdir(mode=0o700)
        if not self._rewrite(workspace / path, change):
            if sure:
                raise OSError("a note cannot be written")
            log.warning("%d lines wait for another undo: a note of %s cannot be written", len(rows), agent)
            return 0
        for row in rows:  # with the same line kept for another thing, which was undone before
            self.conn.execute(
                "UPDATE note_line SET returned_at = ? WHERE look_id = ? AND path = ? AND line = ? AND nth = ? "
                "AND removed_at IS NOT NULL",
                (self.clock(), row["look_id"], path, row["line"], row["nth"]),
            )
        self._journal("unhide", agent, rows)  # one that stands there already too: it is wanted
        for row in added:  # an equal line a later look took was counted without this one
            self.conn.execute(
                "UPDATE note_line SET equal = equal + 1 WHERE look_id > ? AND path = ? AND line = ? "
                "AND removed_at IS NOT NULL AND returned_at IS NULL "
                "AND forget_id IN (SELECT id FROM note_forget WHERE agent = ?)",
                (row["look_id"], path, row["line"], agent),
            )
        return len(added)

    def _rewrite(self, path: Path, change: Callable[[list[str]], list[str] | None]) -> bool:
        """Put a note's changed lines in its place, unless somebody wrote to it since it was read: then it is read and
        changed anew. `change` returns None to leave it. False for a note that is no plain text file of its own; an
        OSError when it cannot be written."""
        workspace = path.parent.parent if path.parent.name == "memory" else path.parent
        if not notes.is_folder(workspace) or not notes.is_folder(path.parent):
            return False
        for _ in range(REWRITES):
            before = _state(path)
            lines = [] if before is None else self._lines(path)
            if lines is None:
                return False
            changed = change(lines)
            if changed is None:
                return True
            if replace_atomically(path, "\n".join(changed).encode(), still=functools.partial(_unchanged, path, before)):
                return True
        raise OSError("a note changes all the time")

    # ---- a look, as the reader's unit --------------------------------------------------------------------------------
    def recover(self) -> None:
        """At Core's start: a look cut short begins anew from its first part. No note is touched: a line a crash left
        looks like one that was put back, and the new look names it again."""
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE note_look SET state = 'cancelled', given = NULL, host_message_id = NULL, ended_at = ? "
                "WHERE state IN ('queued', 'running')",
                (self.clock(),),
            )
            self.conn.execute("UPDATE note_look SET given = NULL WHERE given IS NOT NULL")
            self.conn.execute("UPDATE note_forget SET look_no = NULL, look_n = NULL WHERE look_no IS NOT NULL")
            self.conn.execute(  # what a press may still let go stays
                "DELETE FROM note_line WHERE removed_at IS NULL "
                "AND forget_id NOT IN (SELECT id FROM note_forget WHERE state = 'asked')"
            )
            here = ", ".join("?" * len(self.members))
            self.conn.execute(  # somebody who left: their old talk waits for them, and is reset before it goes on
                f"UPDATE note_forget SET away = 1 WHERE state IN {IN_FORCE} AND reset_at IS NULL AND agent IN "
                f"(SELECT 'm' || k FROM member_mask WHERE person_id NOT IN ({here}))",
                tuple(self.members),
            )
        self._journal_missed()

    def _journal_missed(self) -> None:
        """#1031: a line that left its note while its entry was not written, by a crash between the two or by a Klepa
        from before the entries, has it now."""
        if self.journal is None:
            return
        for row in self.conn.execute(
            "SELECT l.path, l.line, f.agent, f.asker FROM note_line l JOIN note_forget f ON f.id = l.forget_id "
            "WHERE l.removed_at IS NOT NULL AND l.returned_at IS NULL ORDER BY l.id"
        ).fetchall():
            agent, line = str(row["agent"]), str(row["line"])
            last = self.conn.execute(
                "SELECT action FROM privacy_journal WHERE item = ? ORDER BY seq DESC LIMIT 1",
                (LINE + line_print(self.journal.key, agent, line),),
            ).fetchone()
            there = self._lines(self.host_dir / f"workspace-{agent}" / row["path"]) or []
            if (last is None or last["action"] != "hide") and line not in there:
                with transaction(self.conn):
                    self.journal.lines("hide", agent, [line], str(row["asker"]))

    def next_look(self) -> int | None:
        """The next part to show the model, its lines read now; None when nothing is due. Notes with no line need no
        model."""
        if self.held():
            return None
        self._let_go()
        self._unpressed()
        while True:
            look = self._due()
            if look is None:
                return None
            if not self._things(int(look["look_no"])):  # all undone since: nothing to show the notes for
                self.conn.execute(
                    "UPDATE note_look SET state = 'cancelled', ended_at = ? WHERE id = ?", (self.clock(), look["id"])
                )
                self._over(int(look["look_no"]))
                continue
            given = self._read(look)
            if given["lines"]:
                self.conn.execute("UPDATE note_look SET given = ? WHERE id = ?", (json.dumps(given), look["id"]))
                return int(look["id"])
            self.conn.execute(
                "UPDATE note_look SET state = 'done', given = ?, ended_at = ? WHERE id = ?",
                (json.dumps(given), self.clock(), look["id"]),
            )
            self.ended(int(look["id"]))

    def _due(self) -> sqlite3.Row | None:
        now = self.clock()
        held = set()  # agents whose look waits for its time
        for row in self.conn.execute("SELECT * FROM note_look WHERE state IN ('queued', 'running') ORDER BY id"):
            if row["state"] == "queued" and row["not_before"] <= now and not self.busy(row["agent"]):
                found: sqlite3.Row = row
                return found
            held.add(row["agent"])
        waiting = self.conn.execute(
            "SELECT id, agent FROM note_forget WHERE look_no IS NULL AND (state IN ('waiting', 'reset') "
            "OR (state = 'failed' AND reason = 'tries' AND not_before <= ?)) ORDER BY id",
            (now,),
        ).fetchall()
        agent = next(
            (row["agent"] for row in waiting if row["agent"] not in held and not self.busy(row["agent"])), None
        )
        if agent is None:
            return None
        things = [row["id"] for row in waiting if row["agent"] == agent][:THINGS]
        with transaction(self.conn):
            look_no = int(self.conn.execute("SELECT COALESCE(MAX(look_no), 0) + 1 FROM note_look").fetchone()[0])
            self.conn.executemany(
                "UPDATE note_forget SET look_no = ?, look_n = ? WHERE id = ?",
                [(look_no, n, thing) for n, thing in enumerate(things, start=1)],
            )
            look = self._queue(look_no, agent, "", 1)
        started: sqlite3.Row = self.conn.execute("SELECT * FROM note_look WHERE id = ?", (look,)).fetchone()
        return started

    def _queue(self, look_no: int, agent: str, path: str, line: int) -> int:
        done = self.conn.execute(
            "INSERT INTO note_look(look_no, agent, start_path, start_line, state, queued_at) "
            "VALUES (?, ?, ?, ?, 'queued', ?)",
            (look_no, agent, path, line, self.clock()),
        )
        return int(done.lastrowid or 0)

    def _read(self, look: sqlite3.Row) -> dict[str, Any]:
        """The part's lines, from where the one before stopped: `files`, `lines` as [file, line, nth of its equals,
        text, how many equals], and `next`, where the part after it starts."""
        workspace = self.host_dir / f"workspace-{look['agent']}"
        files: list[str] = []
        shown: list[list[Any]] = []
        size = 0
        for name in notes.names(workspace):
            if name < look["start_path"]:
                continue
            lines = self._lines(workspace / name)
            if lines is None:
                continue
            equal, seen = Counter(lines), Counter[str]()
            for number, line in enumerate(lines, start=1):
                seen[line] += 1
                if not line.strip() or (name == look["start_path"] and number < look["start_line"]):
                    continue
                if shown and size + len(line) + NUMBER_CHARS > PART_CHARS:
                    return {"files": files, "lines": shown, "next": [name, number]}
                if not files or files[-1] != name:
                    files.append(name)
                shown.append([len(files), number, seen[line], line, equal[line]])
                size += len(line) + NUMBER_CHARS
        return {"files": files, "lines": shown, "next": None}

    @staticmethod
    def _lines(path: Path) -> list[str] | None:
        """A note's lines; None for one that is no plain text file of its own."""
        try:
            return notes.read(path).decode().split("\n")
        except (OSError, ValueError):  # a UnicodeDecodeError is one
            return None

    def _things(self, look_no: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            f"SELECT * FROM note_forget WHERE look_no = ? AND state IN {IN_FORCE} ORDER BY look_n", (look_no,)
        ).fetchall()

    def prompt(self, look: int) -> str:
        """The things and the numbered notes of one part. A star marks a line that holds a thing's value as it is."""
        row = self.conn.execute("SELECT look_no, given FROM note_look WHERE id = ?", (look,)).fetchone()
        given = {"files": [], "lines": []} if row is None or row["given"] is None else json.loads(row["given"])
        text, values = ["Things to forget:"], []
        for thing in [] if row is None else self._things(int(row["look_no"])):
            said, held = self.said(thing)
            text.append(f"{thing['look_n']}. {said}")
            values += held
        likely = [re.compile(rf"(?<!\w){re.escape(value)}(?!\w)", re.IGNORECASE) for value in values]
        text += ["", "The notes (a star marks a line that holds one of the values):"]
        file = 0
        for number, line, _, words, _ in given["lines"]:
            if number != file:
                file = number
                text += ["", f"File {file}: {given['files'][file - 1]}"]
            text.append(f"{'*' if any(each.search(words) for each in likely) else ''}{line}: {words}")
        return "\n".join(text)

    def said(self, thing: sqlite3.Row) -> tuple[str, list[str]]:
        """A thing in words for the model, a fact's earlier versions with it, and its values alone."""
        kind, _, ident = str(thing["item"]).partition(":")
        if thing["words"] is not None:
            return str(thing["words"]), [str(thing["words"])]
        if kind == "fact":
            joined = self.conn.execute(  # to it (#1123): the notes may have it in those words
                "SELECT DISTINCT key FROM fact WHERE key != :key AND conflict_with IS NULL "
                "AND superseded_by IN (SELECT id FROM fact WHERE key = :key) ORDER BY id DESC",
                {"key": ident},
            ).fetchall()
            rows = [
                row for key in (ident, *(str(one["key"]) for one in joined)) for row in self.conn.execute(
                    "SELECT statement AS said, field_value AS value, quote FROM fact WHERE key = ? "
                    "ORDER BY superseded_by IS NOT NULL, version DESC LIMIT ?",
                    (key, VERSIONS),
                )
            ]  # fmt: skip
        else:
            rows = self.conn.execute("SELECT value AS said, value, quote FROM habit WHERE id = ?", (ident,)).fetchall()
        texts = []
        for row in rows:
            parts = [str(row["said"])]
            if row["value"] and row["value"] != row["said"]:
                parts.append(f"the value: {row['value']}")
            if row["quote"]:
                parts.append(f"as it was said: {json.dumps(row['quote'], ensure_ascii=False)}")
            texts.append("; ".join(parts))
        return " | earlier: ".join(texts) or "(gone)", [str(row["value"]) for row in rows if row["value"]]

    def name(self, look: int, lines: Sequence[Sequence[int]]) -> int:
        """The model's answer: [file, line, thing] of each line about a thing, kept until the look ends. A second call
        of the same try adds to the first. Refused as a whole when one names what was not shown."""
        row = self.conn.execute("SELECT * FROM note_look WHERE id = ? AND state = 'running'", (look,)).fetchone()
        if row is None or row["given"] is None:
            raise Refused("this look is over")
        given = json.loads(row["given"])
        shown = {(file, line): (given["files"][file - 1], *rest) for file, line, *rest in given["lines"]}
        things = {
            int(thing[0]): int(thing[1])
            for thing in self.conn.execute("SELECT look_n, id FROM note_forget WHERE look_no = ?", (row["look_no"],))
        }
        keep = []
        for named in lines:
            if len(named) != 3 or tuple(named[:2]) not in shown or named[2] not in things:
                raise Refused("name only [file, line, thing] by the numbers in the list")
            path, nth, text, equal = shown[(named[0], named[1])]
            keep.append((things[named[2]], look, path, text, nth, equal))
        with transaction(self.conn):
            self.conn.executemany(
                "INSERT INTO note_line(forget_id, look_id, path, line, nth, equal) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT DO NOTHING",
                keep,
            )
            self.conn.execute("UPDATE note_look SET named = 1 WHERE id = ?", (look,))
        return len(keep)

    def named(self, look: int) -> bool:
        """The model gave its answer: the part is done, however its turn ends."""
        row = self.conn.execute("SELECT named FROM note_look WHERE id = ?", (look,)).fetchone()
        return row is not None and bool(row["named"])

    def ended(self, look: int) -> None:
        """The reader settled the part: its state says how. The next part, or the end of the look. It never waits, so
        nothing of Core's comes between looking at a note and writing it."""
        row = self.conn.execute("SELECT * FROM note_look WHERE id = ?", (look,)).fetchone()
        if row is None or row["state"] == "running":
            return
        if row["state"] == "queued":  # another try: with the notes as they are then
            with transaction(self.conn):
                self.conn.execute("DELETE FROM note_line WHERE look_id = ? AND removed_at IS NULL", (look,))
                self.conn.execute("UPDATE note_look SET given = NULL, named = 0 WHERE id = ?", (look,))
            return
        if row["state"] != "done":
            self._over(int(row["look_no"]), failed=True)
            return
        after = None if row["given"] is None else json.loads(row["given"])["next"]
        if after is not None and self._things(int(row["look_no"])):
            with transaction(self.conn):
                self.conn.execute("UPDATE note_look SET given = NULL WHERE id = ?", (look,))
                self._queue(int(row["look_no"]), str(row["agent"]), after[0], after[1])
            return
        try:
            many = self._take_out(int(row["look_no"]), str(row["agent"]))
        except OSError as exc:  # a full disk: the rows are tried again
            log.warning("a note could not be written: %s", type(exc).__name__)
            self._over(int(row["look_no"]), failed=True)
            return
        unread = self._unread(str(row["agent"]))
        if unread:
            log.warning("a note of %s cannot be read: what was to be forgotten may still be in it", row["agent"])
        self._over(int(row["look_no"]), many=many, failed=unread)

    def _take_out(self, look_no: int, agent: str) -> dict[int, int]:
        """Take the named lines out of the files. The rows whose thing stands in more lines than the cap keep theirs,
        and are returned with how many."""
        rows = self.conn.execute(
            "SELECT l.* FROM note_line l JOIN note_look k ON k.id = l.look_id JOIN note_forget f ON f.id = l.forget_id "
            f"WHERE k.look_no = ? AND l.removed_at IS NULL AND f.state IN {IN_FORCE} ORDER BY l.id",
            (look_no,),
        ).fetchall()
        each: dict[int, int] = defaultdict(int)
        for row in rows:
            each[int(row["forget_id"])] += 1
        many = {thing: count for thing, count in each.items() if count > CAP}
        self._remove(agent, [row for row in rows if int(row["forget_id"]) not in many])
        return many

    def _remove(self, agent: str, rows: Sequence[sqlite3.Row], *, sure: bool = False) -> bool:
        """Take these lines out of the agent's notes. What goes is written down first, so no crash loses an undo.
        `sure`: only a line with as many equals as when it was named, for lines named long ago. False when a note is no
        plain text file any more."""
        files: dict[str, list[sqlite3.Row]] = defaultdict(list)
        for row in rows:
            files[str(row["path"])].append(row)
        whole = True
        for path, named in files.items():
            note = self.host_dir / f"workspace-{agent}" / path
            whole = self._rewrite(note, functools.partial(self._without, named, sure)) and whole
            with transaction(self.conn):
                self._journal("hide", agent, named)
            self._renumber(agent, path, named)
        return whole

    def _journal(self, action: str, agent: str, rows: Sequence[sqlite3.Row]) -> None:
        """#1031: what left a note now, or came back, for a restore of an older snapshot. Once the note is written: one
        that was changed anew several times is told once. In the caller's transaction."""
        if self.journal is None:
            return
        each: dict[str, list[str]] = defaultdict(list)
        for row in rows:
            now = self.conn.execute(
                "SELECT l.removed_at, f.asker FROM note_line l JOIN note_forget f ON f.id = l.forget_id WHERE l.id = ?",
                (row["id"],),
            ).fetchone()
            if now is not None and (action == "unhide" or now["removed_at"] is not None):
                each[str(now["asker"])].append(str(row["line"]))
        for asker, lines in each.items():
            self.journal.lines(action, agent, lines, asker)

    def _renumber(self, agent: str, path: str, named: Sequence[sqlite3.Row]) -> None:
        """A line that waits for a press is known by its text and by which of its equals it is. Those that went just
        now no longer count, and one that went itself is out already."""
        gone: dict[str, set[int]] = defaultdict(set)
        for row in named:
            now = self.conn.execute("SELECT removed_at FROM note_line WHERE id = ?", (row["id"],)).fetchone()
            if now is not None and now["removed_at"] is not None:
                gone[str(row["line"])].add(int(row["nth"]))
        these = {int(row["forget_id"]) for row in named}
        waiting = self.conn.execute(
            "SELECT l.* FROM note_line l JOIN note_forget f ON f.id = l.forget_id "
            "WHERE f.agent = ? AND l.path = ? AND l.removed_at IS NULL ORDER BY l.nth",
            (agent, path),
        ).fetchall()
        with transaction(self.conn):
            for row in waiting:
                nth, out = int(row["nth"]), gone.get(str(row["line"]), set())
                if int(row["forget_id"]) in these or not out:
                    continue
                if nth in out:
                    self.conn.execute("DELETE FROM note_line WHERE id = ?", (row["id"],))
                else:
                    self.conn.execute(
                        "UPDATE note_line SET nth = nth - ?, equal = equal - ? WHERE id = ?",
                        (sum(each < nth for each in out), len(out), row["id"]),
                    )

    def _without(self, named: Sequence[sqlite3.Row], sure: bool, lines: list[str]) -> list[str] | None:
        """The note without its named lines, each written down as removed before the note is changed."""
        out, gone = set(), []
        for row in named:
            equal = [at for at, line in enumerate(lines) if line == row["line"]]
            if sure and len(equal) != int(row["equal"]):
                continue  # which of them it was is not known any more: a later look sees it again
            if len(equal) >= int(row["nth"]):  # else somebody rewrote it: another line now
                out.add(equal[int(row["nth"]) - 1])
                gone.append((self.clock(), len(equal), int(row["id"])))
        with transaction(self.conn):  # anew each time: the note may have changed since the last one
            self.conn.executemany(
                "UPDATE note_line SET removed_at = NULL WHERE id = ?", [(row["id"],) for row in named]
            )
            self.conn.executemany("UPDATE note_line SET removed_at = ?, equal = ? WHERE id = ?", gone)
        # an emptied note stays as an empty file: a restore puts back a missing one
        return [line for at, line in enumerate(lines) if at not in out] if out else None

    # ---- the search still knows the line -----------------------------------------------------------------------------
    def search_off(self, agent: str) -> bool:
        """Whether the agent's notes search may still find a line that was taken out: OpenClaw answers from its index
        without waiting for it to be refreshed (host/forgetsearch.py asks when it is)."""
        return bool(
            self.conn.execute(
                "SELECT 1 FROM note_line l JOIN note_forget f ON f.id = l.forget_id "
                f"WHERE f.agent = ? AND {UNPROVEN} LIMIT 1",
                (agent,),
            ).fetchone()
        )

    def unproven(self) -> dict[str, list[sqlite3.Row]]:
        """The lines the search may still find, by agent. Not those of somebody who left: the gateway has no agent of
        theirs to ask, and their search stays off until they are back."""
        rows = self.conn.execute(
            "SELECT l.*, f.agent, p.person_id FROM note_line l JOIN note_forget f ON f.id = l.forget_id "
            f"JOIN member_mask p ON 'm' || p.k = f.agent WHERE {UNPROVEN} AND l.removed_at <= ? ORDER BY l.id",
            (self.clock() - SETTLE_SECONDS,),
        ).fetchall()
        found: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            if row["person_id"] in self.members:
                found.setdefault(str(row["agent"]), []).append(row)
        return found

    def unfound(self, rows: Sequence[sqlite3.Row]) -> None:
        """The search has lost these lines."""
        with transaction(self.conn):
            self.conn.executemany(
                "UPDATE note_line SET unfound_at = ? WHERE id = ?", [(self.clock(), row["id"]) for row in rows]
            )

    def stands(self, agent: str, line: str) -> bool:
        """Whether an equal line is still in one of the agent's notes, so that the search may well find it."""
        workspace = self.host_dir / f"workspace-{agent}"
        return any(
            same_line(each, line) for name in notes.names(workspace) for each in self._lines(workspace / name) or ()
        )

    def _unread(self, agent: str) -> bool:
        """Whether a note of the agent's could not be looked at; a link is none of its notes."""
        workspace = self.host_dir / f"workspace-{agent}"
        found = [workspace / name for name in notes.names(workspace)]
        return any(not path.is_symlink() and self._lines(path) is None for path in found)

    def _over(self, look_no: int, *, failed: bool = False, many: Mapping[int, int] | None = None) -> None:
        now, many, off = self.clock(), many or {}, False
        with transaction(self.conn):
            for thing in self._things(look_no):
                night = failed and thing["id"] not in many
                if thing["id"] in many and self._ask(thing, many[thing["id"]]):
                    state, reason = "asked", None
                elif failed or thing["id"] in many:
                    state, reason = "failed", "tries" if night else "many"
                else:
                    state, reason = "cleaned" if thing["reset_at"] is None else "done", None
                off = off or (night and bool(thing["restored"]))
                self.conn.execute(  # after a restore, one that was looked for no longer keeps the notes off
                    "UPDATE note_forget SET state = ?, reason = ?, not_before = ?, restored = ?, changed_at = ? "
                    "WHERE id = ?",
                    (state, reason, now + NIGHT_SECONDS if night else 0, thing["restored"] if night else 0, now,
                     thing["id"]),
                )  # fmt: skip
            looks = "(SELECT id FROM note_look WHERE look_no = ?)"
            self.conn.execute(
                f"DELETE FROM note_line WHERE removed_at IS NULL AND look_id IN {looks} "
                "AND forget_id NOT IN (SELECT id FROM note_forget WHERE state = 'asked')",
                (look_no,),
            )
            self.conn.execute("UPDATE note_look SET given = NULL WHERE look_no = ?", (look_no,))
            self.conn.execute("UPDATE note_forget SET look_no = NULL, look_n = NULL WHERE look_no = ?", (look_no,))
            self._tell()
        if off and self.alert is not None:
            self.alert()

    def _tell(self) -> None:
        if self.unsure is not None:
            for item, asker in self.untold():
                self.unsure(item, asker)
                self.told(item)

    # ---- more lines than go by themselves ----------------------------------------------------------------------------
    def _ask(self, thing: sqlite3.Row, lines: int) -> bool:
        """Only about the asker's own notes: a question about another's would say whose held it."""
        own = self.conn.execute("SELECT k FROM member_mask WHERE person_id = ?", (thing["asker"],)).fetchone()
        if self.question is None or own is None or thing["agent"] != f"m{own['k']}":
            return False
        return self.question.ask(thing, lines, self.clock())

    def pressed(self, button: sqlite3.Row, person: str | None) -> bool:
        """The asker lets the lines go that were found then; once. A look at these notes that is open ends first: its
        numbers would mean other lines."""
        ident = str(button["action"])[len(FORGET_ACTION) :]
        thing = self.conn.execute(
            "SELECT * FROM note_forget WHERE id = ? AND asker = ? AND state = 'asked' AND reason IS NULL",
            (ident, person),
        ).fetchone()
        if thing is None or self.question is None:
            return False
        with transaction(self.conn):
            self.question.over(int(thing["id"]), self.clock(), str(button["id"]))
            self.conn.execute("UPDATE note_forget SET reason = 'pressed' WHERE id = ?", (thing["id"],))
        self._let_go()
        return True

    def _let_go(self) -> None:
        """Take out what the askers let go, of each member whose notes no look is open for."""
        for thing in self.conn.execute(
            "SELECT * FROM note_forget f WHERE state = 'asked' AND reason = 'pressed' AND NOT EXISTS "
            "(SELECT 1 FROM note_look l WHERE l.agent = f.agent AND l.state IN ('queued', 'running')) ORDER BY id"
        ).fetchall():
            rows = self.conn.execute(
                "SELECT * FROM note_line WHERE forget_id = ? AND removed_at IS NULL ORDER BY id", (thing["id"],)
            ).fetchall()
            try:
                done = self._remove(str(thing["agent"]), rows, sure=True)
            except OSError as exc:  # a full disk: the notes are looked at again
                log.warning("a note could not be written: %s", type(exc).__name__)
                done = False
            now = self.clock()
            state, reason, later = ("cleaned", None, 0.0) if done else ("failed", "tries", now + NIGHT_SECONDS)
            with transaction(self.conn):
                self._answered(int(thing["id"]))
                self.conn.execute(  # the talk went on with the lines in its notes: it begins anew after this, too
                    "UPDATE note_forget SET state = ?, reason = ?, not_before = ?, reset_at = NULL, changed_at = ? "
                    "WHERE id = ?",
                    (state, reason, later, now, thing["id"]),
                )
                self._tell()

    def _unpressed(self) -> None:
        """A question whose button is no good any more: nothing goes. It said itself that the thing may then come up, so
        the asker is told that only when it never reached them."""
        now = self.clock()
        rows = self.conn.execute(
            "SELECT id FROM note_forget f WHERE state = 'asked' AND reason IS NULL AND NOT EXISTS "
            "(SELECT 1 FROM button_action b WHERE b.action = ? || f.id AND b.used_at IS NULL AND b.expires_at > ?)",
            (FORGET_ACTION, now),
        ).fetchall()
        for row in rows:
            with transaction(self.conn):
                told = now if self._answered(int(row["id"])) else None
                self.conn.execute(
                    "UPDATE note_forget SET state = 'failed', reason = 'many', told_at = ?, changed_at = ? "
                    "WHERE id = ?",
                    (told, now, row["id"]),
                )
                self._tell()

    def _answered(self, thing: int) -> bool:
        """The question is over: its lines no longer wait, and its button is spent. In the caller's transaction. True
        when it had reached the asker."""
        self.conn.execute("DELETE FROM note_line WHERE forget_id = ? AND removed_at IS NULL", (thing,))
        return self.question is not None and self.question.over(thing, self.clock())

    # ---- the talk begun anew (host/forgetreset.py) -------------------------------------------------------------------
    def owes_reset(self, agent: str) -> list[int]:
        """The rows whose thing may still be in the agent's talk, the notes looked through already: also when the look
        failed, since the talk is then clean at least."""
        rows = self.conn.execute(
            "SELECT id FROM note_forget WHERE agent = ? AND state IN ('cleaned', 'failed') AND reset_at IS NULL",
            (agent,),
        )
        return [int(row["id"]) for row in rows]

    def away(self, agent: str) -> bool:
        """Something was forgotten that the talk of this agent's member, who was away, may still hold."""
        row = self.conn.execute(
            f"SELECT 1 FROM note_forget WHERE agent = ? AND away = 1 AND reset_at IS NULL AND state IN {IN_FORCE} "
            "LIMIT 1",
            (agent,),
        ).fetchone()
        return row is not None

    def begun_anew(self, agent: str, rows: Sequence[int], keys: Collection[str]) -> None:
        """The agent's whole talk was reset: `keys`, all of its sessions there are. These rows had it: a cleaned one is
        looked at once more, a failed one keeps its state. A row whose notes were not looked through yet has its own
        later."""
        now = self.clock()
        with transaction(self.conn):
            self.conn.executemany(
                "UPDATE note_forget SET reset_at = ?, changed_at = ?, "
                "state = CASE state WHEN 'cleaned' THEN 'reset' ELSE state END "
                "WHERE id = ? AND state IN ('cleaned', 'failed') AND reset_at IS NULL",
                [(now, now, row) for row in rows],
            )
            self.conn.execute("UPDATE note_forget SET away = 0 WHERE agent = ? AND away = 1", (agent,))
            self._strike(agent, keys)

    def last_reset(self, agent: str) -> float | None:
        """When the agent's talk last began anew for something forgotten."""
        row = self.conn.execute("SELECT MAX(reset_at) FROM note_forget WHERE agent = ?", (agent,)).fetchone()
        return None if row[0] is None else float(row[0])

    # ---- a session that is not there (host/forgetreset.py) -----------------------------------------------------------
    def keeps(self, agent: str) -> bool:
        """Something was forgotten, at any time, and not undone: a session of the agent's must not be deleted, for its
        reset goes with it."""
        row = self.conn.execute("SELECT 1 FROM note_forget WHERE agent = ? AND state != 'undone' LIMIT 1", (agent,))
        return row.fetchone() is not None

    def absent(self, agent: str, keys: Collection[str]) -> None:
        """These sessions are deleted now, or may have been. One that was missing already stays as old as it is."""
        self.conn.executemany(
            "INSERT INTO talk_absent(agent, talk, since) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
            [(agent, _talk(agent, key), self.clock()) for key in keys],
        )

    def absentees(self, agent: str) -> bool:
        return self.conn.execute("SELECT 1 FROM talk_absent WHERE agent = ? LIMIT 1", (agent,)).fetchone() is not None

    def appeared(self, agent: str, there: Collection[str]) -> list[str]:
        """Of the sessions that were missing and are there now: those that need a reset, for a forget began the talk
        anew without them. One no forget concerns is struck off; one whose forget has its reset still to come waits."""
        found = []
        absent = dict(self.conn.execute("SELECT talk, since FROM talk_absent WHERE agent = ?", (agent,)).fetchall())
        for key in sorted(there):
            since = absent.get(_talk(agent, key))
            if since is None:
                continue
            begun, to_come = self.conn.execute(
                "SELECT COALESCE(SUM(reset_at >= ?), 0), COALESCE(SUM(reset_at IS NULL), 0) FROM note_forget "
                "WHERE agent = ? AND state != 'undone'",
                (since, agent),
            ).fetchone()
            if begun:
                found.append(key)
            elif not to_come:
                self.conn.execute("DELETE FROM talk_absent WHERE agent = ? AND talk = ?", (agent, _talk(agent, key)))
        return found

    def struck(self, agent: str, keys: Collection[str]) -> bool:
        """These sessions were reset, perhaps not all of the talk's. True when things are looked for once more."""
        with transaction(self.conn):
            return self._strike(agent, keys)

    def _strike(self, agent: str, keys: Collection[str]) -> bool:
        """A session that had been missing began with the last messages from before, and the notes may say it again:
        what was forgotten since then is looked for once more. Of a thing forgotten twice the later row, and none while
        one is in force."""
        again = 0
        for key in keys:
            gone = self.conn.execute(
                "DELETE FROM talk_absent WHERE agent = ? AND talk = ? RETURNING since", (agent, _talk(agent, key))
            ).fetchone()
            if gone is not None:
                again += self.conn.execute(
                    "UPDATE note_forget SET state = 'reset', changed_at = ? "
                    "WHERE agent = ? AND state = 'done' AND reset_at >= ? AND NOT EXISTS (SELECT 1 FROM note_forget o "
                    "WHERE o.item = note_forget.item AND o.agent = note_forget.agent AND o.id != note_forget.id "
                    f"AND (o.state IN {IN_FORCE} OR (o.state = 'done' AND o.id > note_forget.id)))",
                    (self.clock(), agent, gone[0]),
                ).rowcount
        return again > 0

    # ---- after a restore ---------------------------------------------------------------------------------------------
    def notes_off(self, agent: str) -> bool:
        """The agent's notes may hold a thing that was to be forgotten, as a restore put them back: no turn uses them
        until it was looked for."""
        row = self.conn.execute(
            f"SELECT 1 FROM note_forget WHERE agent = ? AND restored = 1 AND state IN {IN_FORCE} LIMIT 1", (agent,)
        ).fetchone()
        return row is not None

    # ---- what is told ------------------------------------------------------------------------------------------------
    def untold(self) -> list[tuple[str, str]]:
        """The things that may still come up, with who asked, once each, whoever's notes held them. Not while the
        asker's own notes are still to be looked at or asked about: it could then only be about somebody else's."""
        rows = self.conn.execute(
            "SELECT item, MAX(asker) FROM note_forget f WHERE state = 'failed' AND told_at IS NULL AND NOT EXISTS "
            "(SELECT 1 FROM note_forget o WHERE o.item = f.item AND o.state = 'failed' AND o.told_at IS NOT NULL) "
            "AND NOT EXISTS (SELECT 1 FROM note_forget o JOIN member_mask p ON o.agent = 'm' || p.k "
            "WHERE o.item = f.item AND p.person_id = f.asker AND o.state IN ('waiting', 'asked')) "
            "GROUP BY item ORDER BY MIN(id)"
        )
        return [(str(row[0]), str(row[1])) for row in rows]

    def told(self, item: str) -> None:
        self.conn.execute("UPDATE note_forget SET told_at = ? WHERE item = ? AND told_at IS NULL", (self.clock(), item))

    def failed(self) -> int:
        """For the owner's status card."""
        return int(self.conn.execute("SELECT COUNT(*) FROM note_forget WHERE state = 'failed'").fetchone()[0])


def after_restore(
    conn: sqlite3.Connection,
    host_dir: Path,
    members: Collection[str],
    entries: Sequence[Mapping[str, Any]],
    now: float,
    talks: Mapping[str, Collection[str]],
) -> list[str]:
    """In the restore's transaction, once `entries`, the privacy journal's after the snapshot, were applied. What was
    hidden since is to be forgotten too, and every forget that was not at its end begins anew: the notes may be those of
    the snapshot. The things shown again, whose lines go back once the notes are there (`Forgetting.undo`)."""
    at = [now]
    forgetting = Forgetting(conn, host_dir, members, clock=lambda: at[0])
    words = {str(entry["item"]): entry for entry in entries}  # the last word on each thing
    last: dict[str, tuple[bool, Mapping[str, Any]]] = {}
    for entry in words.values():
        last |= dict.fromkeys(_restored_items(conn, entry), (entry["action"] == "hide", entry))
    for item, (hidden, entry) in last.items():
        if hidden:
            at[0] = datetime.fromisoformat(str(entry["at"])).timestamp()
            asker = str(entry["person_id"])
            but = asker if item.startswith("fact:") and entry.get("detail") == KEPT else None
            forgetting.open(item, asker, str(entry["space_id"]), but=but)
        else:
            conn.execute(
                "UPDATE note_forget SET state = 'undone', changed_at = ? WHERE item = ? AND state != 'undone'",
                (now, item),
            )
    # Core's start cancels the snapshot's looks and drops the lines nobody answered for (`recover`)
    # more than the cap in the notes: the asker was told, and is asked anew only when they ask for it again
    conn.execute(
        "UPDATE note_forget SET state = 'waiting', reason = NULL, not_before = 0, restored = 1, changed_at = ? "
        "WHERE state IN ('waiting', 'cleaned', 'reset', 'asked') OR (state = 'failed' AND reason = 'tries')",
        (now,),
    )
    # the restore begins the talk of each member anew before the first look; one who was away has a reset of their own
    here = ", ".join("?" * len(members))
    conn.execute(
        f"UPDATE note_forget SET reset_at = ? WHERE state IN {IN_FORCE} AND away = 0 AND agent IN "
        f"(SELECT 'm' || k FROM member_mask WHERE person_id IN ({here}))",
        (now, *members),
    )
    # that reset finds the sessions the gateway has. `talks`, all there can be by agent: one that is not there may come
    # back later with earlier messages in it, and is reset then (host/forgetreset.py)
    at[0] = now
    for agent, keys in talks.items():
        forgetting.absent(agent, keys)
    return [item for item, (hidden, _) in last.items() if not hidden]


def take_out_again(conn: sqlite3.Connection, host_dir: Path, key: bytes, entries: Sequence[Mapping[str, Any]]) -> int:
    """#1031: once a restore has put the notes back: the lines that had left them after the snapshot leave them again.
    A forget by words is known to core.db alone, so no look would come for it. An OSError at the end when a note could
    not be read or written; the others are done."""
    last = {str(entry["item"]): entry["action"] for entry in entries if str(entry["item"]).startswith(LINE)}
    hidden = {item.removeprefix(LINE) for item, action in last.items() if action == "hide"}
    if not hidden:
        return 0
    gone, failed = 0, 0
    for row in conn.execute("SELECT k FROM member_mask ORDER BY k").fetchall():
        agent = f"m{int(row['k'])}"
        workspace = host_dir / f"workspace-{agent}"
        for name in notes.names(workspace):
            lines = Forgetting._lines(workspace / name)
            if lines is None:
                failed += 1
                continue
            kept = [line for line in lines if line_print(key, agent, line) not in hidden]
            if len(kept) == len(lines):
                continue
            try:
                replace_atomically(workspace / name, "\n".join(kept).encode())
            except OSError:
                failed += 1
                continue
            gone += len(lines) - len(kept)
    if failed:
        raise OSError(f"{failed} notes cannot be read or written")
    return gone


def _restored_items(conn: sqlite3.Connection, entry: Mapping[str, Any]) -> list[str]:
    """The things of the restored db that a journal entry is about. None for one newer than the snapshot: nothing there
    says what it was."""
    kind, _, ident = str(entry["item"]).partition(":")
    if kind not in ("fact", "habit"):  # a "keep" too (#1120): the notes of its keeper may know it
        return []
    if kind == "fact":
        rows = conn.execute("SELECT key FROM fact WHERE key = ? AND superseded_by IS NULL", (ident,)).fetchall()
    else:
        rows = conn.execute("SELECT id FROM habit WHERE id = ?", (ident,)).fetchall()
        # #161: the hide of a newer version hides this one. To show that one again is no word on a forget of this one
        if not rows and entry.get("detail") and entry["action"] == "hide":
            rows = conn.execute(
                "SELECT id FROM habit WHERE person_id = ? AND kind = ? AND superseded_by IS NULL",
                (entry["person_id"], entry["detail"]),
            ).fetchall()
    return [f"{kind}:{row[0]}" for row in rows]


def same_line(a: str, b: str) -> bool:
    """As far as a search's answer shows a line: it cuts a long one."""
    return a.strip()[:ASKED] == b.strip()[:ASKED]


def _state(path: Path) -> tuple[int, int, int] | None:
    """What a file is now: another one after a rename, a write or an append. None when there is none."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns


def _unchanged(path: Path, before: tuple[int, int, int] | None) -> bool:
    return _state(path) == before


def after_quiet(at: float, quiet: tuple[clock_time, clock_time], zone: ZoneInfo) -> float | None:
    """The end of quiet hours, when it is in them."""
    now = datetime.fromtimestamp(at, zone)
    return quiet_end(now, quiet, zone).timestamp() if in_quiet_hours(now, quiet, zone) else None


class Question:
    """Asks the asker, in their own chat and outside quiet hours, whether more lines than the cap may go: a button, good
    for a day. It says when they asked and how many lines, and not what was to be forgotten: the chat would hold it
    again."""

    def __init__(
        self,
        outbox: Outbox,
        text: str,
        label: str,
        chats: Mapping[str, int],
        quiet: tuple[clock_time, clock_time],
        zone: ZoneInfo,
    ) -> None:
        self.outbox, self.conn = outbox, outbox.conn
        self.text, self.label, self.chats, self.quiet, self.zone = text, label, chats, quiet, zone

    def ask(self, thing: sqlite3.Row, lines: int, now: float) -> bool:
        """In the caller's transaction. False for somebody who has no chat any more."""
        chat = self.chats.get(str(thing["asker"]))
        if chat is None:
            return False
        later = after_quiet(now, self.quiet, self.zone)
        when = datetime.fromtimestamp(float(thing["created_at"]), self.zone).strftime("%d.%m %H:%M")
        key, token = f"{FORGET_ACTION}{thing['id']}:{int(now)}", secrets.token_hex(16)
        button = {"text": self.label.format(lines=lines), "callback_data": callback_data(token)}
        self.outbox.enqueue_text(
            key,
            chat,
            self.text.format(when=when, lines=lines),
            reply_markup={"inline_keyboard": [[button]]},
            not_before=later,
        )
        self.conn.execute(
            "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
            (token, f"{FORGET_ACTION}{thing['id']}", chat, key, (later or now) + QUESTION_SECONDS),
        )
        return True

    def over(self, thing: int, now: float, pressed: str | None = None) -> bool:
        """Its button is greyed, ticked when it was `pressed`; a question that has not left yet never does. True when it
        had reached the asker."""
        reached = False
        for button in self.conn.execute(
            "SELECT * FROM button_action WHERE action = ? AND used_at IS NULL", (f"{FORGET_ACTION}{thing}",)
        ).fetchall():
            self.conn.execute("UPDATE button_action SET used_at = ? WHERE id = ?", (str(now), button["id"]))
            key = str(button["outbound_key"])
            if not self.outbox.withdraw(key):
                self.outbox.retire_buttons(key, int(button["chat_id"]), pressed)
            reached = reached or self.outbox.message_id(key) is not None
        return reached


def unsure(
    outbox: Outbox,
    text: str,
    chats: Mapping[str, int],
    quiet: tuple[clock_time, clock_time],
    zone: ZoneInfo,
    *,
    clock: Callable[[], float] = time.time,
) -> Callable[[str, str], None]:
    """What tells the asker, in their own chat and outside quiet hours; somebody who left has none."""

    def tell(item: str, asker: str) -> None:
        chat = chats.get(asker)
        if chat is None:
            return
        now = clock()
        outbox.enqueue_text(f"forget_unsure:{item}:{int(now)}", chat, text, not_before=after_quiet(now, quiet, zone))

    return tell
