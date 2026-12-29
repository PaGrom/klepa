"""What becomes of a link that a service refuses during a look of the rounds (#638).

In a turn of the person's the link goes at once and they are told. A look runs unasked, and a service may refuse for a
day: the first time nothing is said. Refused at another look too, with nothing that worked between, the link goes and
Core says so in one line. What is kept is a row of the calls' log: no word of theirs and nothing of the service's.
"""

from __future__ import annotations

import sqlite3

from .store import ModuleStore

WAITS, OVER = "refused", "over"  # `module_call.outcome`


class Logins:
    def __init__(self, store: ModuleStore) -> None:
        self.store = store
        self.conn: sqlite3.Connection = store.conn

    def refused(self, module: str, person: str, account: int, look: int) -> bool:
        """Notes it; whether an earlier look was refused too."""
        run, tool = f"round:{look}", f"login {account}"
        rows = self.conn.execute(
            "SELECT run_id FROM module_call WHERE module_id = ? AND person_id = ? AND tool = ? AND outcome = ?",
            (module, person, tool, WAITS),
        ).fetchall()
        if run not in {str(row[0]) for row in rows}:
            self.store.log(module, person, run, tool, "read", {}, WAITS, 0)
        return any(str(row[0]) != run for row in rows)

    def over(self, module: str, person: str, account: int) -> None:
        """It works again, or it is gone: the next refusal is the first."""
        self.conn.execute(
            "UPDATE module_call SET outcome = ? WHERE module_id = ? AND person_id = ? AND tool = ? AND outcome = ?",
            (OVER, module, person, f"login {account}", WAITS),
        )
