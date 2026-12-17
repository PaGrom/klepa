"""An old Klepa (OpenClaw 2026.10.x) as the move reads it: `openclaw.json`, `state/openclaw.sqlite` with only the
tables and columns the move touches, a workspace with USER.md and MEMORY.md. Every value is synthetic."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

ZONE = "Europe/Belgrade"

_TABLES = (
    """CREATE TABLE cron_jobs (
        store_key TEXT NOT NULL, job_id TEXT NOT NULL, declaration_key TEXT, owner_agent_id TEXT, name TEXT NOT NULL,
        description TEXT, enabled INTEGER NOT NULL, agent_id TEXT, payload_kind TEXT NOT NULL, job_json TEXT NOT NULL,
        state_json TEXT NOT NULL DEFAULT '{}', runtime_updated_at_ms INTEGER, schedule_identity TEXT,
        sort_order INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL, PRIMARY KEY (store_key, job_id)) STRICT""",
    """CREATE TABLE secret_store_entries (
        scope_kind TEXT NOT NULL, scope_id TEXT NOT NULL, name TEXT NOT NULL, value TEXT NOT NULL, kind TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL, updated_by TEXT, deleted_at_ms INTEGER,
        allowed_hosts TEXT, PRIMARY KEY (scope_kind, scope_id, name)) STRICT""",
    """CREATE TABLE delivery_queue_entries (
        queue_name TEXT NOT NULL, id TEXT NOT NULL, status TEXT NOT NULL, entry_kind TEXT, session_key TEXT,
        channel TEXT, target TEXT, account_id TEXT, retry_count INTEGER NOT NULL DEFAULT 0, last_attempt_at INTEGER,
        last_error TEXT, recovery_state TEXT, platform_send_started_at INTEGER, entry_json TEXT NOT NULL,
        enqueued_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, failed_at INTEGER,
        PRIMARY KEY (queue_name, id)) STRICT""",
    """CREATE TABLE task_runs (
        task_id TEXT NOT NULL PRIMARY KEY, runtime TEXT NOT NULL, owner_key TEXT NOT NULL, scope_kind TEXT NOT NULL,
        task TEXT NOT NULL, status TEXT NOT NULL, delivery_status TEXT NOT NULL, notify_policy TEXT NOT NULL,
        created_at INTEGER NOT NULL) STRICT""",
)


def _session(to: int) -> str:
    return f"agent:main:telegram:direct:{to}"


def cron_job(
    job_id: str,
    expr: str,
    *,
    to: int | None,
    message: str = "Remind about the thing",
    tz: str | None = ZONE,
    enabled: bool = True,
    next_ms: int | None = None,
    status: str | None = None,
    via: str = "session",
) -> dict[str, Any]:
    """`via`: the person in the session key, or only in `delivery.to` ("telegram:<id>"), as both occur."""
    schedule: dict[str, Any] = {"kind": "cron", "expr": expr}
    if tz is not None:
        schedule["tz"] = tz
    row = _agent_turn(job_id, schedule, to, message, enabled, next_ms, status)
    if via == "delivery" and to is not None:
        del row["job"]["sessionKey"]
        row["job"]["delivery"] |= {"channel": "telegram", "to": f"telegram:{to}"}
    return row


def every_job(job_id: str, every_ms: int, *, to: int, anchor_ms: int, next_ms: int, message: str = "Every") -> dict:
    schedule = {"kind": "every", "everyMs": every_ms, "anchorMs": anchor_ms}
    return _agent_turn(job_id, schedule, to, message, True, next_ms, None)


def at_job(job_id: str, at_iso: str, *, to: int, enabled: bool = True, message: str = "Once") -> dict[str, Any]:
    return _agent_turn(job_id, {"kind": "at", "at": at_iso}, to, message, enabled, None, None)


def command_job(job_id: str, expr: str, *, next_ms: int | None = None) -> dict[str, Any]:
    job = {
        "id": job_id,
        "name": f"check {job_id}",
        "enabled": True,
        "schedule": {"kind": "cron", "expr": expr, "tz": ZONE},
        "payload": {"kind": "command", "argv": ["/bin/sh", "check.sh"]},
        "delivery": {"mode": "announce"},
    }
    return {"job": job, "payload_kind": "command", "state": {"nextRunAtMs": next_ms} if next_ms else {}}


def heartbeat_job(job_id: str) -> dict[str, Any]:
    job = {
        "id": job_id,
        "name": "heartbeat",
        "enabled": True,
        "schedule": {"kind": "every", "everyMs": 1_800_000},
        "payload": {"kind": "heartbeat"},
    }
    return {"job": job, "payload_kind": "heartbeat", "state": {}}


def _agent_turn(
    job_id: str,
    schedule: dict[str, Any],
    to: int | None,
    message: str,
    enabled: bool,
    next_ms: int | None,
    status: str | None,
) -> dict[str, Any]:
    job: dict[str, Any] = {
        "id": job_id,
        "name": f"job {job_id}",
        "enabled": enabled,
        "schedule": schedule,
        "sessionTarget": "main",
        "payload": {"kind": "agentTurn", "message": message},
        "delivery": {"mode": "announce"},
    }
    if to is not None:
        job["sessionKey"] = _session(to)
    state: dict[str, Any] = {}
    if next_ms is not None:
        state["nextRunAtMs"] = next_ms
    if status is not None:
        state["lastStatus"] = status
    return {"job": job, "payload_kind": "agentTurn", "state": state}


def make_old(
    root: Path,
    *,
    jobs: list[dict[str, Any]] = (),  # type: ignore[assignment]
    allow: list[int] = (),  # type: ignore[assignment]
    token: str = "123:SYNTHETIC-secret",
    token_mode: str = "store",
    busy: bool = False,
    workspace_files: dict[str, str] | None = None,
    instructions: dict[int, str] | None = None,
    primary: str = "openai/gpt-test",
) -> Path:
    """The old Klepa's root (`~/.openclaw` shaped), its workspace beside it."""
    (root / "state").mkdir(parents=True, exist_ok=True)
    workspace = root.parent / "vault"
    workspace.mkdir(exist_ok=True)
    for name, text in (workspace_files or {}).items():
        (workspace / name).write_text(text, encoding="utf-8")
    telegram: dict[str, Any] = {"enabled": True, "allowFrom": [str(i) for i in allow], "dmPolicy": "allowlist"}
    if token_mode == "inline":
        telegram["botToken"] = token
    elif token_mode == "file":
        (root / "bot.token").write_text(token + "\n")
        telegram["tokenFile"] = str(root / "bot.token")
    else:
        telegram["botToken"] = {"source": "store", "provider": "default", "id": "TELEGRAM_BOT_TOKEN"}
    telegram["direct"] = {str(i): {"systemPrompt": text} for i, text in (instructions or {}).items()}
    config = {
        "agents": {"defaults": {"workspace": str(workspace), "model": {"primary": primary, "fallbacks": []}}},
        "channels": {"telegram": telegram},
    }
    (root / "openclaw.json").write_text(json.dumps(config, indent=2))
    with closing(sqlite3.connect(root / "state" / "openclaw.sqlite")) as conn:
        for table in _TABLES:
            conn.execute(table)
        if token_mode == "store":
            conn.execute(
                "INSERT INTO secret_store_entries VALUES ('team', '', 'TELEGRAM_BOT_TOKEN', ?, 'secret', 1, 1, NULL, "
                "NULL, NULL)",
                (token,),
            )
        for order, row in enumerate(jobs):
            put_job(conn, row, order)
        if busy:
            conn.execute(
                "INSERT INTO delivery_queue_entries(queue_name, id, status, entry_json, enqueued_at, updated_at) "
                "VALUES ('outbound', 'd1', 'pending', '{}', 1, 1)"
            )
            conn.execute("INSERT INTO task_runs VALUES ('t1', 'agent', 'o', 'session', 'task', 'running', 'none', "
                         "'silent', 1)")  # fmt: skip
        conn.commit()
    return root


def put_job(conn: sqlite3.Connection, row: dict[str, Any], order: int = 0) -> None:
    job = row["job"]
    conn.execute(
        "INSERT OR REPLACE INTO cron_jobs(store_key, job_id, name, enabled, payload_kind, job_json, state_json, "
        "sort_order, updated_at) VALUES ('main', ?, ?, ?, ?, ?, ?, ?, 1)",
        (
            job["id"],
            job["name"],
            int(job["enabled"]),
            row["payload_kind"],
            json.dumps(job),
            json.dumps(row["state"]),
            order,
        ),
    )


def change_job(root: Path, row: dict[str, Any]) -> None:
    """The old Klepa changed a job (or added one)."""
    with closing(sqlite3.connect(root / "state" / "openclaw.sqlite")) as conn:
        put_job(conn, row)
        conn.commit()
