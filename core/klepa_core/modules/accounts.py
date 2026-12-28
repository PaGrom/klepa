"""The accounts a person linked in a module (#635, #1173), each under a number of its own, and up to where the person
was told what is new in each (#1174).

What they gave lies in a file for each: number 1 is `<person>.json`, as it was when there was one alone, a further one
`<person>.<number>.json`. The table `module_account` has the numbers and the marks, and nothing of what was given. A
number that worked once is not used again: an id from an old talk must not open something in another account."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..host.runtime import write_private
from ..keys import ensure_private_dir
from ..processing.removal import remove as remove_folder
from ..signing import canonical_json
from .mailserver import of_table

if TYPE_CHECKING:
    from .store import Installed

MOST = 5  # of one person in one module


@dataclass(frozen=True)
class Mark:
    """Up to where, and when, a person was told; None: never."""

    upto: str | None
    at: float | None


class Accounts:
    """The part of the ModuleStore that has them."""

    conn: sqlite3.Connection
    root: Path
    keys: Path
    clock: Callable[[], float]

    def get(self, module_id: str) -> Installed | None:
        raise NotImplementedError

    def data_dir(self, module_id: str, person_id: str, number: int = 1) -> Path:
        return self.root / module_id / "data" / _name(person_id, number)

    def link(self, module_id: str, person_id: str, values: Mapping[str, str], number: int = 1) -> None:
        """What a person gave for their account: a file of its own, whole or not at all, and nowhere else."""
        for folder in (self.keys, self.keys / module_id):
            ensure_private_dir(folder)
        write_private(self._secret(module_id, person_id, number), canonical_json(dict(values)))

    def worked(self, module_id: str, person_id: str, number: int) -> None:
        """The service took it: from now on the number is this account's."""
        self.conn.execute(
            "INSERT OR REPLACE INTO module_account(module_id, person_id, number, since) VALUES (?, ?, ?, ?)",
            (module_id, person_id, number, self.clock()),
        )

    def linked(self, module_id: str, person_id: str, number: int = 1) -> dict[str, str] | None:
        """What they gave, if it is what the module asks for now; of a mailbox also its server and the name to sign in
        by. A link made before Core asked about the server was of a service Core knows, whose server was on the card
        the owner allowed. A module that does not say it goes to that server is not given it."""
        module = self.get(module_id)
        if module is None or module.connect is None:
            return None
        try:
            values = json.loads(self._secret(module_id, person_id, number).read_bytes())
        except (OSError, ValueError):
            return None
        if not isinstance(values, dict) or not all(isinstance(value, str) for value in values.values()):
            return None
        way = {name: values.pop(name) for name in ("server", "login") if name in values}
        if set(values) != set(module.connect.names):
            return None
        if not module.connect.server:
            return values
        if len(way) != 2:
            known = of_table(values["address"])
            if known is None:
                return None
            way = dict(zip(("server", "login"), known, strict=True))
        return values | way

    def accounts(self, module_id: str, person_id: str) -> dict[int, dict[str, str]]:
        """All that is linked, by number. A further one counts only for a module that says it can have several."""
        module = self.get(module_id)
        if module is None or module.connect is None:
            return {}
        numbers = [1]
        if module.connect.several:  # one that is only just tried has no row yet
            live = self._live(module_id, person_id)
            numbers = [number for number in self._numbers(module_id, person_id) if number == 1 or number in live]
        found = {number: self.linked(module_id, person_id, number) for number in numbers}
        return {number: values for number, values in found.items() if values is not None}

    def names(self, module_id: str, person_id: str) -> dict[int, str]:
        """What a person knows each account by: its address."""
        module = self.get(module_id)
        first = module.connect.plain[0].name if module is not None and module.connect and module.connect.plain else ""
        return {
            number: values.get(first) or f"account {number}"
            for number, values in self.accounts(module_id, person_id).items()
        }

    def has(self, module_id: str, person_id: str, plain: Mapping[str, str]) -> bool:
        """This very account is linked, however its address is written."""
        given = {name: value.casefold() for name, value in plain.items() if name not in ("server", "login")}
        return bool(given) and any(
            all(values.get(name, "").casefold() == value for name, value in given.items())
            for values in self.accounts(module_id, person_id).values()
        )

    def free_number(self, module_id: str, person_id: str) -> int:
        module = self.get(module_id)
        if module is None or module.connect is None or not module.connect.several:
            return 1
        used = self.conn.execute(
            "SELECT MAX(number) FROM module_account WHERE module_id = ? AND person_id = ?", (module_id, person_id)
        ).fetchone()[0]
        return max(int(used or 0), int(self._secret(module_id, person_id, 1).exists())) + 1

    def ended(self, module_id: str, person_id: str, number: int) -> bool:
        """An account of this number has worked, whether it is linked still or not."""
        return (
            self.conn.execute(
                "SELECT 1 FROM module_account WHERE module_id = ? AND person_id = ? AND number = ?",
                (module_id, person_id, number),
            ).fetchone()
            is not None
        )

    def drop_try(self, module_id: str, person_id: str, number: int) -> None:
        """What they sent did not work: its number is free again."""
        self._secret(module_id, person_id, number).unlink(missing_ok=True)
        self.clear(module_id, person_id, number)

    def clear(self, module_id: str, person_id: str, number: int) -> None:
        """The folder of a further account. Its process may still write there: then it stays, until it is asked again
        or until Core's next start, and holds up no unlinking."""
        if number > 1:
            with contextlib.suppress(OSError):
                remove_folder(self.data_dir(module_id, person_id, number))

    def unlink(self, module_id: str, person_id: str, number: int | None = None) -> None:
        """One, or all of them."""
        for one in self._numbers(module_id, person_id) if number is None else [number]:
            if one == 1 and self.linked(module_id, person_id) is not None:  # an older Core's has no row yet
                self._row_of_first(module_id, person_id)
            self._secret(module_id, person_id, one).unlink(missing_ok=True)
            self.conn.execute(
                "UPDATE module_account SET gone_at = ? "
                "WHERE module_id = ? AND person_id = ? AND number = ? AND gone_at IS NULL",
                (self.clock(), module_id, person_id, one),
            )
            self.clear(module_id, person_id, one)

    def tidy_accounts(self) -> None:
        """At Core's start: a further file without a row goes. It is of a try that Core's stop cut off, or of a database
        that was set back, and then nobody knows whether the person unlinked it since."""
        for folder in self.keys.iterdir() if self.keys.is_dir() else ():
            for path in folder.glob("*.*.json"):
                person_id, _, number = path.name.removesuffix(".json").rpartition(".")
                row = self.conn.execute(
                    "SELECT 1 FROM module_account "
                    "WHERE module_id = ? AND person_id = ? AND number = ? AND gone_at IS NULL",
                    (folder.name, person_id, number),
                ).fetchone()
                if row is None:
                    path.unlink(missing_ok=True)
        for folder in self.root.glob("*/data/*.*") if self.root.is_dir() else ():
            person_id, _, number = folder.name.rpartition(".")
            module_id = folder.parent.parent.name
            if number.isdecimal() and not self._secret(module_id, person_id, int(number)).exists():
                self.clear(module_id, person_id, int(number))

    # --- what is new ---

    def mark(self, module_id: str, person_id: str, number: int) -> Mark:
        row = self.conn.execute(
            "SELECT upto, told_at FROM module_account WHERE module_id = ? AND person_id = ? AND number = ?",
            (module_id, person_id, number),
        ).fetchone()
        return Mark(None, None) if row is None else Mark(row["upto"], row["told_at"])

    def pend(self, module_id: str, person_id: str, number: int, upto: str, run_id: str) -> None:
        """This run was given what is new up to there. The mark stays until an answer of it has reached them."""
        if number == 1:
            self._row_of_first(module_id, person_id)
        self.conn.execute(
            "UPDATE module_account SET pending_upto = ?, pending_at = ?, pending_run = ? "
            "WHERE module_id = ? AND person_id = ? AND number = ?",
            (upto, self.clock(), run_id, module_id, person_id, number),
        )

    def told(self, run_id: str, said_at: float) -> None:
        """An answer of the model's in this run has reached the person; `said_at`: when it was said."""
        self.conn.execute(
            "UPDATE module_account SET upto = pending_upto, told_at = pending_at, pending_upto = NULL, "
            "pending_at = NULL, pending_run = NULL WHERE pending_run = ? AND pending_at <= ?",
            (run_id, said_at),
        )

    def _row_of_first(self, module_id: str, person_id: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO module_account(module_id, person_id, number, since) VALUES (?, ?, 1, ?)",
            (module_id, person_id, self.clock()),
        )

    def _live(self, module_id: str, person_id: str) -> set[int]:
        rows = self.conn.execute(
            "SELECT number FROM module_account WHERE module_id = ? AND person_id = ? AND gone_at IS NULL",
            (module_id, person_id),
        )
        return {int(row[0]) for row in rows}

    def _numbers(self, module_id: str, person_id: str) -> list[int]:
        """Those that have a file."""
        found = [path.name.split(".") for path in (self.keys / module_id).glob(f"{person_id}.*json")]
        return sorted(1 if len(parts) == 2 else int(parts[1]) for parts in found if len(parts) == 2 or _is_one(parts))

    def _secret(self, module_id: str, person_id: str, number: int) -> Path:
        return self.keys / module_id / f"{_name(person_id, number)}.json"


def _name(person_id: str, number: int) -> str:
    return person_id if number == 1 else f"{person_id}.{number}"


def _is_one(parts: list[str]) -> bool:
    return len(parts) == 3 and parts[1].isdecimal() and int(parts[1]) > 1
