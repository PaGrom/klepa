"""Whether a matter is still one to tell of or to look at (#638): there, theirs to see, open, and neither told nor read
since. A find waits before it goes out, a look that was set waits for days, and much may happen meanwhile."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from ..daynotes import DayNotes
from ..modules.several import split
from ..set_before import Unsaid
from .near import reminded
from .own import Own, Seen

if TYPE_CHECKING:
    from ..modules.hub import ModuleHub

MODULE = "module"  # "module:<id>:<number of a thing it returned>"
GONE, DONE, CHANGED, TOLD, READ = "gone", "done", "changed", "told", "read"


def of_module(key: str) -> tuple[str, str] | None:
    """The module and the number of its thing, when it is one."""
    kind, _, rest = key.partition(":")
    module, _, number = rest.partition(":")
    return (module, number) if kind == MODULE and number else None


def sender_of(conn: sqlite3.Connection, person: str, key: str) -> str | None:
    """Who a letter is from, as the module said it."""
    if (its := of_module(key)) is None:
        return None
    row = conn.execute(
        "SELECT sender FROM module_seen WHERE person_id = ? AND module_id = ? AND number = ? "
        "AND sender IS NOT NULL ORDER BY at DESC LIMIT 1",
        (person, *its),
    ).fetchone()
    return None if row is None else str(row[0])


def seen_now(own: Own, days: DayNotes, person: str, key: str, unsaid: Unsaid | None = None) -> Seen | None:
    """A plan, a fact or a sentence of a note as this person may see it now; None when they may not, or it is gone."""
    kind, _, ident = key.partition(":")
    if kind == "item":
        row = own.conn.execute("SELECT * FROM item WHERE id = ?", (ident,)).fetchone()
        return None if row is None else own.item(person, row, unsaid)
    if kind == "fact":
        return next((own.fact(person, row) for row in own.facts(person, "f.key = ?", ident)), None)
    if kind == "note":
        text = next((one.text for one in days.standing(person) if one.ref == ident), None)
        kept = text is not None and own.kept(person, text)
        return None if text is None else Seen(key, text, not kept, kept)
    return None


class Still:
    """`paper`: a paper this person may read now, or None. `hub`: joins with the modules."""

    def __init__(
        self, own: Own, days: DayNotes, paper: Callable[[str, str], object], *, clock: Callable[[], float] = time.time
    ) -> None:
        self.conn: sqlite3.Connection = own.conn
        self.own, self.days, self.paper, self.clock = own, days, paper, clock
        self.hub: ModuleHub | None = None

    def against(self, person: str, key: str, since: float) -> str | None:
        """Why this one is no longer to be told to them, as one word; `since`: when it was found or set."""
        if not self.there(person, key):
            return GONE
        if key.startswith("item:") and (why := self._item(person, key, since)) is not None:
            return why
        if self.changed(person, key, since):
            return READ if of_module(key) is not None else CHANGED
        told = (
            "SELECT 1 FROM round_matter m JOIN find f ON f.round_id = m.round_id "
            "WHERE f.person_id = ? AND f.state = 'sent' AND f.sent_at > ? AND m.key = ? AND m.came = 'told'"
        )
        return TOLD if self.conn.execute(told, (person, since, key)).fetchone() is not None else None

    def there(self, person: str, key: str) -> bool:
        if (its := of_module(key)) is not None:
            of = split(its[1])
            return self.hub is None or (of is not None and of[0] in self.hub.accounts_of(person, its[0]))
        if key.startswith("paper:"):
            return self.paper(person, key.removeprefix("paper:")) is not None
        if key.startswith("wish:"):
            wish = "SELECT 1 FROM round_interest WHERE person_id = ? AND ended_at IS NULL AND 'wish:' || id = ?"
            return self.conn.execute(wish, (person, key)).fetchone() is not None
        return seen_now(self.own, self.days, person, key) is not None

    def _item(self, person: str, key: str, since: float) -> str | None:
        number = key.removeprefix("item:")
        row = self.conn.execute(
            "SELECT i.state, m.state AS matter, EXISTS (SELECT 1 FROM item_done d WHERE d.item_id = i.id "
            "AND d.done_at > ?) AS ticked FROM item i LEFT JOIN matter m ON m.id = i.matter_id WHERE i.id = ?",
            (since, number),
        ).fetchone()
        if row["state"] != "open" or row["ticked"] or row["matter"] not in (None, "open"):
            return DONE
        sent = self.conn.execute(
            "SELECT idempotency_key FROM outbound WHERE bot = 'family' AND origin = 'core' AND chat_id = ? "
            "AND created_at > ? AND idempotency_key LIKE 'reminder:%'",
            (self.own.members.get(person), datetime.fromtimestamp(since, UTC).isoformat()),
        ).fetchall()
        return TOLD if any(reminded(self.conn, str(one[0]).partition(":")[2]) == key for one in sent) else None

    def changed(self, person: str, key: str, since: float) -> bool:
        """Whether it reads otherwise than it did then. A letter never does: read by them meanwhile, it needs no
        word."""
        if (its := of_module(key)) is not None:
            return self.read(person, *its, since)
        kind, _, ident = key.partition(":")
        if kind == "item":
            row = self.conn.execute("SELECT updated_at FROM item WHERE id = ?", (ident,)).fetchone()
            return row is not None and float(row[0]) > since
        rows = self.own.facts(person, "f.key = ?", ident) if kind == "fact" else []
        return bool(rows) and float(rows[0]["created_at"]) > since

    def space(self, person: str, key: str) -> str:
        """Whose it is: "shared", or this person's own."""
        if key.startswith("paper:"):
            row = self.conn.execute("SELECT space_id FROM evidence WHERE id = ?", (key.removeprefix("paper:"),))
            return next((str(one[0]) for one in row), f"personal:{person}")
        seen = None if of_module(key) is not None else seen_now(self.own, self.days, person, key)
        return f"personal:{person}" if seen is None or seen.kept else "shared"

    def read(self, person: str, module: str, number: str, since: float) -> bool:
        """Their own turn was given it since."""
        return self.conn.execute(
            "SELECT 1 FROM module_seen WHERE person_id = ? AND module_id = ? AND number = ? AND seen_by = 'turn' "
            "AND at > ?", (person, module, number, since),
        ).fetchone() is not None  # fmt: skip
