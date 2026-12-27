"""What Core keeps of modules (#635): `module` and `module_person` in core.db, each module's files and its people's
folders below `modules/<id>/`, what each person linked in `keys/modules/<id>/`, and the log of its calls.

A snapshot holds the rows and not the files: a restored Core names modules it does not have, and the owner installs
them again (modules/hub.py tells them).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..db import transaction
from ..host.messages import session_start
from ..host.runtime import write_private
from ..keys import ensure_private_dir
from ..processing.removal import remove as remove_folder
from ..signing import canonical_json
from .builtin import BUILTINS
from .bundle import Bundle, Connect, Field, copy_bundle
from .mailserver import of_table

CALL_LOG_SECONDS = 30 * 86_400.0
SEARCH_BYTES = 4_500  # what one web search brings, at most: Core does not see it
REQUESTS = "_requests"  # no module's id starts so
RUNNING = "_running"


@dataclass(frozen=True)
class Installed:
    id: str
    version: str
    title: str
    hint: str
    sha256: str
    tools: Mapping[str, Mapping[str, Any]]  # as the owner approved them: class, description, schema
    bundle: Path
    installed_at: float = 0.0  # which install of it this is
    needs: Mapping[str, str] = field(default_factory=dict)
    by_itself: bool = True  # the owner asked for it by name; else it came because another needs it
    connect: Connect | None = None  # how a person links their account, if it takes one


def described(bundle: Bundle, tools: Mapping[str, Any]) -> Installed:
    """A bundle that is not installed, as it would be."""
    return Installed(
        bundle.id,
        bundle.version,
        bundle.title,
        bundle.hint,
        bundle.sha256,
        tools,
        bundle.root,
        needs=bundle.needs,
        connect=bundle.connect,
    )


class ModuleStore:
    def __init__(
        self, conn: sqlite3.Connection, root: Path, keys: Path, *, clock: Callable[[], float] = time.time
    ) -> None:
        self.conn = conn
        self.root = root
        self.keys = keys
        self.clock = clock
        for folder in (root, root / REQUESTS, root / RUNNING):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)

    def all(self) -> list[Installed]:
        return [self._installed(row) for row in self.conn.execute("SELECT * FROM module ORDER BY id")]

    def get(self, module_id: str) -> Installed | None:
        row = self.conn.execute("SELECT * FROM module WHERE id = ?", (module_id,)).fetchone()
        return None if row is None else self._installed(row)

    def of(self, person_id: str) -> list[Installed]:
        rows = self.conn.execute(
            "SELECT m.* FROM module m JOIN module_person p ON p.module_id = m.id WHERE p.person_id = ? ORDER BY m.id",
            (person_id,),
        )
        return [self._installed(row) for row in rows]

    def people(self, module_id: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT person_id FROM module_person WHERE module_id = ? ORDER BY person_id", (module_id,)
        )
        return [str(row["person_id"]) for row in rows]

    def data_dir(self, module_id: str, person_id: str) -> Path:
        return self.root / module_id / "data" / person_id

    def stage(self, bundles: Sequence[Bundle]) -> None:
        """Copies each bundle beside its place, checked against its hash; `install` puts them in. Slow: in a thread.
        When one cannot be copied, none is left."""
        try:
            for bundle in bundles:
                home = self.root / bundle.id
                home.mkdir(mode=0o700, exist_ok=True)
                remove_folder(home / "next")
                copy_bundle(bundle, home / "next")
        except BaseException:
            for bundle in bundles:
                with contextlib.suppress(OSError):
                    remove_folder(self.root / bundle.id / "next")
                    (self.root / bundle.id).rmdir()  # only an empty one: of a module that was not there
            raise

    def install(
        self, new: Sequence[tuple[Bundle, Mapping[str, Any]]], people: Sequence[str], *, needed: Sequence[str] = ()
    ) -> None:
        """All of `new`, or none of it, and for `people` also what is `needed` and there already. The last of `new` is
        the one the owner asked for; the others come because it needs them. Who has a module already keeps it."""
        moved: list[tuple[Path, Path]] = []
        try:
            with transaction(self.conn):
                for bundle, tools in new:
                    self._write(bundle, tools, by_itself=bundle is new[-1][0])
                for person_id in people:
                    for module_id in (*(bundle.id for bundle, _ in new), *needed):
                        self._give(module_id, person_id)
                for bundle, _ in new:
                    home = self.root / bundle.id
                    remove_folder(home / "old")
                    if os.path.lexists(home / "bundle"):
                        _move(home / "bundle", home / "old", moved)
                    _move(home / "next", home / "bundle", moved)
        except BaseException:
            for source, target in reversed(moved):
                os.rename(target, source)
            raise
        for bundle, _ in new:
            with contextlib.suppress(OSError):  # it is not used, and the next install removes it
                remove_folder(self.root / bundle.id / "old")

    def turn_on(self, module_id: str, person_id: str, *, needed: Sequence[str] = ()) -> None:
        with transaction(self.conn):
            for one in (module_id, *needed):
                self._give(one, person_id)

    def asked_for(self, module_id: str) -> None:
        """The owner installed by name what had come because another needs it."""
        self.conn.execute("UPDATE module SET by_itself = 1 WHERE id = ?", (module_id,))

    def link(self, module_id: str, person_id: str, values: Mapping[str, str]) -> None:
        """What a person gave for their account: a file of their own, whole or not at all, and nowhere else."""
        for folder in (self.keys, self.keys / module_id):
            ensure_private_dir(folder)
        write_private(self._secret(module_id, person_id), canonical_json(dict(values)))

    def linked(self, module_id: str, person_id: str) -> dict[str, str] | None:
        """What they gave, if it is what the module asks for now; of a mailbox also its server and the name to sign in
        by. A link made before Core asked about the server was of a service Core knows, whose server was on the card
        the owner allowed. A module that does not say it goes to that server is not given it."""
        module = self.get(module_id)
        if module is None or module.connect is None:
            return None
        try:
            values = json.loads(self._secret(module_id, person_id).read_bytes())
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

    def unlink(self, module_id: str, person_id: str) -> None:
        self._secret(module_id, person_id).unlink(missing_ok=True)

    def _secret(self, module_id: str, person_id: str) -> Path:
        return self.keys / module_id / f"{person_id}.json"

    def turn_off(self, module_id: str, person_id: str) -> None:
        self.unlink(module_id, person_id)  # first: were Core stopped here, they are asked to link again
        with transaction(self.conn):
            self.conn.execute("DELETE FROM module_person WHERE module_id = ? AND person_id = ?", (module_id, person_id))

    def remove(self, module_id: str) -> None:
        """Its rows, its files, what people linked and what it kept for each. What it was asked stays in the log for its
        30 days."""
        remove_folder(self.keys / module_id)
        with transaction(self.conn):
            self.conn.execute("DELETE FROM module_person WHERE module_id = ?", (module_id,))
            self.conn.execute("DELETE FROM module WHERE id = ?", (module_id,))
        remove_folder(self.root / module_id)

    def log(
        self,
        module_id: str,
        person_id: str,
        run_id: str,
        tool: str,
        cls: str,
        args: Mapping[str, Any],
        outcome: str,
        size: int,
    ) -> None:
        said = canonical_json(dict(args))
        self.conn.execute(
            "INSERT INTO module_call(module_id, person_id, run_id, tool, args_sha256, args, outcome, bytes, at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                module_id,
                person_id,
                run_id,
                tool,
                hashlib.sha256(said).hexdigest(),
                said.decode() if cls == "query" else None,  # none: the person's own account (saw_own_personal)
                outcome,
                size,
                self.clock(),
            ),
        )

    def run_bytes(self, run_id: str) -> int:
        """How much outside text a turn has read, from modules and from the web searches it was allowed."""
        row = self.conn.execute(
            "SELECT (SELECT COALESCE(SUM(bytes), 0) FROM module_call WHERE run_id = :run), "
            "(SELECT COUNT(*) FROM web_search_log WHERE run_id = :run AND refused IS NULL)",
            {"run": run_id},
        ).fetchone()
        return int(row[0]) + SEARCH_BYTES * int(row[1])

    def forget_old(self) -> int:
        """Drop the calls older than 30 days; how many went. But the last answer of each class a person was given stays,
        without its words, as long as their session: the session still holds what came of it (#802)."""
        old = self.clock() - CALL_LOG_SECONDS
        with transaction(self.conn):
            last = [
                int(row["id"])
                for row in self.conn.execute(
                    "SELECT MAX(id) AS id, person_id, MAX(at) AS at FROM module_call WHERE bytes > 0 "
                    "GROUP BY person_id, args IS NULL"
                ).fetchall()
                if float(row["at"]) < old and float(row["at"]) >= session_start(self.conn, str(row["person_id"]))
            ]
            marks = ", ".join("?" * len(last))
            self.conn.execute(
                "UPDATE module_call SET args_sha256 = '', args = CASE WHEN args IS NULL THEN NULL ELSE '' END "
                f"WHERE id IN ({marks})",
                last,
            )
            return self.conn.execute(
                f"DELETE FROM module_call WHERE at < ? AND id NOT IN ({marks})", (old, *last)
            ).rowcount

    def _installed(self, row: sqlite3.Row) -> Installed:
        return Installed(
            id=str(row["id"]),
            version=str(row["version"]),
            title=str(row["title"]),
            hint=str(row["hint"]),
            sha256=str(row["sha256"]),
            tools=json.loads(row["tools"]),
            bundle=self.root / str(row["id"]) / "bundle",
            installed_at=float(row["installed_at"]),
            needs=json.loads(row["needs"]),
            by_itself=bool(row["by_itself"]),
            connect=_connect(row["connect"]),
        )

    def _write(self, bundle: Bundle, tools: Mapping[str, Any], *, by_itself: bool) -> None:
        self.conn.execute(
            "INSERT INTO module(id, version, title, hint, sha256, tools, needs, by_itself, installed_at, "
            "connect) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET version=excluded.version, "
            "title=excluded.title, hint=excluded.hint, sha256=excluded.sha256, tools=excluded.tools, "
            "needs=excluded.needs, by_itself=MAX(by_itself, excluded.by_itself), installed_at=excluded.installed_at, "
            "connect=excluded.connect",
            (
                bundle.id,
                bundle.version,
                bundle.title,
                bundle.hint,
                bundle.sha256,
                json.dumps(tools),
                json.dumps(bundle.needs),
                by_itself,
                self.clock(),
                None if bundle.connect is None else json.dumps(asdict(bundle.connect)),
            ),
        )

    # --- entries of Core's own (builtin.py): no row in `module`, which stands for a folder the owner approved ---

    def give_builtin(self, entry_id: str, person_id: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO module_builtin_person(entry_id, person_id, since) VALUES (?, ?, ?)",
            (entry_id, person_id, self.clock()),
        )

    def take_builtin(self, entry_id: str, person_id: str) -> None:
        self.conn.execute(
            "DELETE FROM module_builtin_person WHERE entry_id = ? AND person_id = ?", (entry_id, person_id)
        )

    def builtin_people(self, entry_id: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT person_id FROM module_builtin_person WHERE entry_id = ? ORDER BY person_id", (entry_id,)
        )
        return [str(row["person_id"]) for row in rows]

    def builtins_of(self, person_id: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT entry_id FROM module_builtin_person WHERE person_id = ? ORDER BY entry_id", (person_id,)
        )
        return [str(row["entry_id"]) for row in rows if row["entry_id"] in BUILTINS]

    def _give(self, module_id: str, person_id: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO module_person(module_id, person_id, since) VALUES (?, ?, ?)",
            (module_id, person_id, self.clock()),
        )


def _connect(kept: str | None) -> Connect | None:
    if kept is None:
        return None
    what = json.loads(kept)
    return Connect(
        what["check"], tuple(Field(**one) for one in what["plain"]), Field(**what["secret"]), what.get("server", "")
    )


def _move(source: Path, target: Path, moved: list[tuple[Path, Path]]) -> None:
    os.rename(source, target)
    moved.append((source, target))
