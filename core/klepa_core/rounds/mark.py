"""Whether a call of a look may be made, and what may leave with it (#638).

A stranger's text in view and a free question outside do not go together: a page or a letter could write the question.
So the first thing in view that is not the family's own, or that somebody keeps, marks the look for good. Before the
mark she asks in her own words, within `question.refused`; after it only what the clean step wrote (`clean.py`), word
for word.

The mark is set when Core allows a call, never when its answer comes back, so an answer that nobody reported leaves
nothing open. A reading marks at once. A question marks from the model's next step on, for all the questions of one step
were written before any answer. The step comes with each call, signed by the plugin, and the first is 1; a call that
has none, or a lower one than a call before it, counts as made after the mark.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Collection, Iterable

from ..db import transaction
from ..host.tools import ToolRefused
from .question import reason, refused

CALLS = 25
QUESTIONS = 10
BYTES = 45_000  # of outside text: 15,000 tokens
SECONDS = 300.0

OVER = "this look is over"
ENOUGH_CALLS = "That was the last call of this look. End it with what you have."
ENOUGH_QUESTIONS = "That is enough questions for one look. Go on with what you have."
ENOUGH_TEXT = "That is enough outside text for one look. Go on with what you have, and guess nothing."
NOT_NOW = "Nothing can be asked outside now. Go on without it, and guess nothing."
CHOOSE = (
    "Somebody else's words are in view, so you cannot ask in your own words any more. Ask by ask_outside: the number "
    "of the matter it is about, and the tool. You are given questions, and may put each of them once, word for word."
)


class Marks:
    """`people`: the names of everybody Klepa knows, as far as this person may; None while that is not known.
    `addresses`: those it knows, the same way. `spent`: how much outside text a run has read, by its id."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        people: Callable[[str], Collection[str] | None],
        spent: Callable[[str], int],
        *,
        addresses: Callable[[str], Collection[str]] = lambda person: (),
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn, self.people, self.spent, self.clock = conn, people, spent, clock
        self.addresses = addresses
        self._highest: dict[int, int] = {}  # the last step of each look that is on, in its present attempt

    def _row(self, number: int) -> sqlite3.Row:
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT * FROM round WHERE id = ? AND state = 'running'", (number,)
        ).fetchone()
        if row is None or self.clock() - float(row["started_at"]) >= SECONDS:
            raise ToolRefused(OVER)
        return row

    def over(self, number: int) -> bool:
        """Whether it has ended with a word of hers; one that Core has ended refuses."""
        return self._row(number)["ending"] is not None

    def attempt(self, number: int, run_id: str) -> None:
        """The run begins, or once more: its steps are counted anew, so a mark that is set holds for all of them."""
        self._highest.pop(number, None)
        self.conn.execute("UPDATE round SET run_id = ?, marked_step = NULL WHERE id = ?", (run_id, number))

    def ended(self, number: int) -> None:
        self._highest.pop(number, None)

    def count(self, number: int, step: int | None) -> None:
        """One more call, whatever comes of it."""
        if int(self._row(number)["calls"]) >= CALLS:
            raise ToolRefused(ENOUGH_CALLS, reason="round calls")
        self._highest[number] = max(self._highest.get(number, 0), step or 0)
        self.conn.execute("UPDATE round SET calls = calls + 1 WHERE id = ?", (number,))

    # ---- the mark ----------------------------------------------------------------------------------------------------
    def _after(self, row: sqlite3.Row, step: int | None) -> bool:
        """Whether this call may have been written with something in view that is not the family's own."""
        if not step or step < self._highest.get(int(row["id"]), 0):
            return True
        return row["marked_at"] is not None and (row["marked_step"] is None or step > int(row["marked_step"]))

    def marked(self, number: int) -> bool:
        return self._row(number)["marked_at"] is not None

    def set(self, number: int) -> None:
        """From now on, for what comes in this very step too."""
        self.conn.execute(
            "UPDATE round SET marked_at = COALESCE(marked_at, ?), marked_step = NULL WHERE id = ?",
            (self.clock(), number),
        )

    def left(self, number: int) -> int:
        """How much outside text this look may still read."""
        run_id = self._row(number)["run_id"]
        return 0 if run_id is None else BYTES - self.spent(str(run_id))

    def read(self, number: int) -> None:
        """A stranger's text, or the person's account somewhere, is about to be read."""
        if self.left(number) <= 0:
            raise ToolRefused(ENOUGH_TEXT, reason="round share")
        self.set(number)

    # ---- a question --------------------------------------------------------------------------------------------------
    def may_ask(self, number: int, step: int | None, tool: str, words: str, parts: Iterable[object],
                *, fields: bool = False) -> None:  # fmt: skip
        """Refuses a question that may not leave, and notes why. `words`: all of it, as an offered one is kept; `parts`:
        each of its texts; `fields`: they are a tool's own, and one may be a day."""
        row = self._row(number)
        after = self._after(row, step)
        asked = self.conn.execute(
            "SELECT COUNT(*) FROM round_question WHERE round_id = ? AND state = 'asked'", (number,)
        ).fetchone()
        if int(asked[0]) >= QUESTIONS:
            raise ToolRefused(ENOUGH_QUESTIONS, reason="round questions")
        if self.left(number) <= 0:
            raise ToolRefused(ENOUGH_TEXT, reason="round share")
        if after:
            if self._offered(number, tool, words) is None:
                self._note(number, tool, None, "refused", "mark")
                raise ToolRefused(CHOOSE, reason="round mark")
            return
        why = self.problem(str(row["person_id"]), parts, fields=fields)
        if why is not None:
            self._note(number, tool, None, "refused", why)
            raise ToolRefused(NOT_NOW if why == "unknown" else reason(why), reason=f"round question {why}")

    def problem(self, person: str, parts: Iterable[object], *, fields: bool = False) -> str | None:
        """Why these words may not leave, as a key; "unknown" while Core does not know everybody's names."""
        people = self.people(person)
        if people is None:
            return "unknown"
        homes = self.addresses(person)
        return next((why for part in parts if (why := refused(part, people, homes, field=fields)) is not None), None)

    def asked(self, number: int, step: int | None, tool: str, words: str) -> None:
        """The question leaves. What comes back is a stranger's."""
        with transaction(self.conn):
            offered = self._offered(number, tool, words)
            if offered is None:
                self._note(number, tool, words, "asked", None)
            else:
                self.conn.execute(
                    "UPDATE round_question SET state = 'asked', at = ? WHERE id = ?", (self.clock(), offered)
                )
            self.conn.execute(
                "UPDATE round SET marked_at = ?, marked_step = ? WHERE id = ? AND marked_at IS NULL",
                (self.clock(), step, number),
            )

    def offer(self, number: int, tool: str, about: str, words: str) -> None:
        """A question of the clean step, which passed Core's check: it may be put once, word for word."""
        if self._offered(number, tool, words) is None:
            self._note(number, tool, words, "offered", None, about)

    def turned_down(self, number: int, tool: str, about: str, why: str) -> None:
        """No question about this matter: noted with the reason, for nobody can count it else (#1256)."""
        self._note(number, tool, None, "refused", why, about)

    def _offered(self, number: int, tool: str, words: str) -> int | None:
        row = self.conn.execute(
            "SELECT id FROM round_question WHERE round_id = ? AND tool = ? AND words = ? AND state = 'offered'",
            (number, tool, words),
        ).fetchone()
        return None if row is None else int(row[0])

    def _note(
        self, number: int, tool: str, words: str | None, state: str, why: str | None, about: str | None = None
    ) -> None:
        """`words` are not kept of a refused question: they may be a stranger's."""
        self.conn.execute(
            "INSERT INTO round_question(round_id, tool, about, words, state, why, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (number, tool, about, words, state, why, self.clock()),
        )
