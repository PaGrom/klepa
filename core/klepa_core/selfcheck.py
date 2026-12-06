"""The daily full path in the `test` space (spec section on self-checks; stage 4c).

Once a day a test file goes the way a family's document goes: it is saved as a record, read by the reader in the
sandbox through the live job queue, found by the live search, and deleted with every trace. The space `test` is in
nobody's list of spaces, so no person ever sees the record; a check cut short is swept at the next one.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import secrets
import sqlite3
import time
from collections.abc import Callable
from datetime import time as time_of_day
from pathlib import Path
from typing import Any, Protocol

from .db import transaction
from .events import EventLog, utc_now_iso
from .locale import Locale
from .processing.jobs import Jobs
from .search import find

SPACE = "test"
FOLDER = "_test"  # under the incoming folder
RUN_AT = time_of_day(3, 50)  # local: after the snapshot (03:30), before the session forget (04:15)
WAITED_RUNS_ATTENTION = 3  # a queue busy this many nights in a row: the readers never get to it
STALE_SECONDS = 48 * 3600.0  # a last result older than this: the check stopped running
TIMEOUT_SECONDS = 1800.0  # a reading still queued after this: the queue was busy, the check waited
READ_SECONDS = 300.0  # once claimed, the reading's own time (pdftotext's step limit is 120 s): the final review's I2
# A page under the reader's MIN_PAGE_LETTERS would be taken for a scan: the text is long enough to be a text page
PAGE_TEXT = (
    "Klepa self-check. This page is a test file: once a day Klepa saves it, reads it, finds it by the word below "
    "and deletes it again. {token}"
)
RESULT_KEY = "full_path"
STEPS = ("save", "read", "find", "delete")
_ROWS = ("job", "evidence_text", "scan_page", "reading", "evidence_fts")


class RaisesAlerts(Protocol):
    def raise_(self, name: str, **fields: object) -> bool: ...


def check_pdf(token: str) -> bytes:
    """A one-page PDF whose text layer holds `token`: Helvetica, one of the fonts every reader knows."""
    lines = _wrap(PAGE_TEXT.format(token=token), 60)
    shown = " ".join(f"({line}) Tj 0 -22 Td" for line in lines)
    stream = f"BT /F1 16 Tf 72 760 Td {shown} ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 5 0 R >> >> "
        b"/Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


def _wrap(text: str, width: int) -> list[str]:
    lines: list[str] = []
    for word in text.split():
        if lines and len(lines[-1]) + 1 + len(word) <= width:
            lines[-1] += " " + word
        else:
            lines.append(word)
    return lines


def record_result(
    conn: sqlite3.Connection, at: float, result: str, step: str | None, seconds: float, *, waited_runs: int = 0
) -> None:
    """`waited_runs`: the waits in a row up to this run, 0 when it got through or failed."""
    value = json.dumps(
        {"at": at, "result": result, "step": step, "seconds": round(seconds, 1), "waited_runs": waited_runs}
    )
    conn.execute(
        "INSERT INTO host_setting(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (RESULT_KEY, value),
    )


def last_result(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute("SELECT value FROM host_setting WHERE key = ?", (RESULT_KEY,)).fetchone()
    return None if row is None else dict(json.loads(row[0]))


class FullPath:
    def __init__(
        self,
        conn: sqlite3.Connection,
        jobs: Jobs,
        incoming_dir: Path,
        events: EventLog,
        alerts: RaisesAlerts | None,
        owner: str,
        *,
        clock: Callable[[], float] = time.time,
        timeout: float = TIMEOUT_SECONDS,
        read_timeout: float = READ_SECONDS,
        poll: float = 2.0,
        locale: Locale | None = None,
    ) -> None:
        self.read_timeout = read_timeout
        self.locale = locale
        self.conn = conn
        self.jobs = jobs
        self.incoming_dir = incoming_dir
        self.events = events
        self.alerts = alerts
        self.owner = owner
        self.clock = clock
        self.timeout = timeout
        self.poll = poll

    async def run(self, day: str) -> None:
        started = self.clock()
        token = "klepacheck" + secrets.token_hex(6)
        record = "selfcheck-" + token[len("klepacheck") :]
        result, step = "ok", None
        try:
            step = "delete"  # what a check cut short left
            self._sweep()
            step = "save"
            self._save(record, token)
            step = "read"
            state = await self._wait(record)
            if state == "queued":
                result = "waited"
            elif state != "done":
                result = "failed"
            else:
                step = "find"
                if not self._found(record, token):
                    result = "failed"
        except Exception as exc:  # any step that breaks is that step's failure; the error's type is logged
            self.events.log("full_path_error", {"step": step, "error": type(exc).__name__})
            result = "failed"
        try:
            deleted = self._delete(record)
        except Exception as exc:  # the final review's I3: recorded and alerted, never yesterday's ok
            self.events.log("full_path_error", {"step": "delete", "error": type(exc).__name__})
            deleted = False
        if not deleted and result != "failed":
            result, step = "failed", "delete"
        if result != "failed":
            step = None
        previous = last_result(self.conn) or {}
        waited_runs = int(previous.get("waited_runs", 0)) + 1 if result == "waited" else 0
        record_result(self.conn, self.clock(), result, step, self.clock() - started, waited_runs=waited_runs)
        self.events.log("full_path", {"result": result, "step": step})
        if result == "failed" and self.alerts is not None:
            word = step if self.locale is None else self.locale.service_text(f"full_path_step_{step}")
            self.alerts.raise_("full_path_failed", step=word)

    def _save(self, record: str, token: str) -> None:
        data = check_pdf(token)
        folder = self.incoming_dir / FOLDER
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = folder / f"{record}.pdf"
        path.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise OSError("the test file does not read back as written")
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size, sha256, "
                "received_at, channel, chat_id, message_id, update_id, authenticated_subject, ingest_key, state, "
                "copy_state, tags) VALUES (?, ?, 'file', ?, ?, ?, 'application/pdf', ?, ?, ?, 'core', 0, 0, 0, ?, ?, "
                "'stored', 'none', '[\"test\"]')",
                (record, SPACE, path.name, path.name, f"{FOLDER}/{path.name}", len(data), digest, utc_now_iso(),
                 self.owner, f"selfcheck:{token}"),
            )  # fmt: skip
            if not self.jobs.add(record, "pdf"):
                raise sqlite3.IntegrityError("the test record has a job already")

    async def _wait(self, record: str) -> str:
        """The job's end state; 'queued' when the queue never got to it in time, 'running' when its reading took
        longer than its own time. Queue time never counts against the reading."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout
        claimed: float | None = None
        while True:
            row = self.conn.execute("SELECT state FROM job WHERE evidence_id = ?", (record,)).fetchone()
            state = "missing" if row is None else str(row[0])
            if state == "running" and claimed is None:
                claimed = loop.time()
            if state not in ("queued", "running"):
                return state
            if state == "queued" and loop.time() >= deadline:
                return state
            if state == "running" and claimed is not None and loop.time() - claimed >= self.read_timeout:
                return state
            await asyncio.sleep(self.poll)

    def _found(self, record: str, token: str) -> bool:
        hits = find(self.conn, [SPACE], ("processed",), [token], 5)
        text = self.conn.execute(
            "SELECT group_concat(text, ' ') FROM evidence_text WHERE evidence_id = ?", (record,)
        ).fetchone()[0]
        return any(hit.evidence_id == record for hit in hits) and token in str(text or "")

    def _sweep(self) -> None:
        """Records a check cut short left behind; one whose reading still runs waits for the next check."""
        for row in self.conn.execute("SELECT id FROM evidence WHERE space_id = ?", (SPACE,)).fetchall():
            self._delete(str(row[0]))

    def _delete(self, record: str) -> bool:
        """The record with every row and its file; False when something is left (a reading that still runs)."""
        running = self.conn.execute(
            "SELECT 1 FROM job WHERE evidence_id = ? AND state = 'running'", (record,)
        ).fetchone()
        if running is not None:
            return False
        row = self.conn.execute("SELECT incoming_path FROM evidence WHERE id = ?", (record,)).fetchone()
        with transaction(self.conn):
            for table in _ROWS:
                self.conn.execute(f"DELETE FROM {table} WHERE evidence_id = ?", (record,))
            self.conn.execute("DELETE FROM evidence WHERE id = ? AND space_id = ?", (record, SPACE))
        if row is not None and row[0]:
            with contextlib.suppress(FileNotFoundError):
                (self.incoming_dir / str(row[0])).unlink()
        left = self.conn.execute("SELECT 1 FROM evidence WHERE id = ?", (record,)).fetchone()
        file_left = row is not None and row[0] and (self.incoming_dir / str(row[0])).exists()
        return left is None and not file_left
