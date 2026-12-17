"""The old Klepa as the move reads it: its config (`openclaw.json`), its jobs, its bot token and its queues, from its
own database opened read-only. Nothing here writes to the old Klepa."""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

GATEWAY_LABEL = "ai.openclaw.gateway"  # OpenClaw's own launch agent
SOURCES = ("USER.md", "MEMORY.md")  # the workspace's notes about the people, read for habits and facts


class OldKlepaError(Exception):
    """No old Klepa there, or its config cannot be read."""


@dataclass(frozen=True)
class OldJob:
    job_id: str
    name: str
    enabled: bool
    payload_kind: str
    job: dict[str, Any]
    state: dict[str, Any]
    fingerprint: str  # of what the job is, not of its runs: a run changes only the state


def _fingerprint(enabled: bool, job: dict[str, Any]) -> str:
    text = json.dumps({"enabled": enabled, "job": job}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _object(text: str | None) -> dict[str, Any]:
    with contextlib.suppress(ValueError, TypeError):
        value = json.loads(text or "{}")
        if isinstance(value, dict):
            return value
    return {}


class OldKlepa:
    def __init__(self, root: Path, config: dict[str, Any]) -> None:
        self.root = root
        self.config = config
        self.database = root / "state" / "openclaw.sqlite"

    @staticmethod
    def open(root: Path) -> OldKlepa:
        try:
            config = json.loads((root / "openclaw.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise OldKlepaError(f"no old Klepa config at {root}: {type(exc).__name__}") from None
        if not isinstance(config, dict):
            raise OldKlepaError(f"the old Klepa config at {root} is not an object")
        return OldKlepa(root, config)

    @contextlib.contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """The old database, read-only: a write raises."""
        if not self.database.exists():
            raise OldKlepaError(f"no old Klepa database at {self.database}")
        conn = sqlite3.connect(f"{self.database.as_uri()}?mode=ro", uri=True)
        try:
            yield conn
        finally:
            conn.close()

    def _telegram(self) -> dict[str, Any]:
        channels = self.config.get("channels")
        telegram = channels.get("telegram") if isinstance(channels, dict) else None
        return telegram if isinstance(telegram, dict) else {}

    def jobs(self) -> list[OldJob]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT job_id, name, enabled, payload_kind, job_json, state_json FROM cron_jobs "
                "ORDER BY sort_order, job_id"
            ).fetchall()
        jobs = []
        for job_id, name, enabled, payload_kind, job_json, state_json in rows:
            job = _object(job_json)
            jobs.append(
                OldJob(
                    str(job_id),
                    str(name),
                    bool(enabled),
                    str(payload_kind),
                    job,
                    _object(state_json),
                    _fingerprint(bool(enabled), job),
                )
            )
        return jobs

    def allowed_ids(self) -> list[int]:
        allowed = self._telegram().get("allowFrom")
        if not isinstance(allowed, list):
            return []
        return [int(item) for item in allowed if str(item).strip().lstrip("-").isdigit()]

    def instructions(self) -> dict[int, str]:
        direct = self._telegram().get("direct")
        if not isinstance(direct, dict):
            return {}
        found = {}
        for key, value in direct.items():
            prompt = value.get("systemPrompt") if isinstance(value, dict) else None
            if str(key).lstrip("-").isdigit() and isinstance(prompt, str) and prompt.strip():
                found[int(key)] = prompt
        return found

    def _defaults(self) -> dict[str, Any]:
        agents = self.config.get("agents")
        defaults = agents.get("defaults") if isinstance(agents, dict) else None
        return defaults if isinstance(defaults, dict) else {}

    def workspace(self) -> Path | None:
        workspace = self._defaults().get("workspace")
        return Path(workspace) if isinstance(workspace, str) and workspace else None

    def primary_model(self) -> str | None:
        model = self._defaults().get("model")
        primary = model.get("primary") if isinstance(model, dict) else model
        return primary if isinstance(primary, str) and primary else None

    def sources(self) -> dict[str, str]:
        """The texts habits and facts may be taken from: the workspace's notes and each person's instructions."""
        found = {}
        workspace = self.workspace()
        for name in SOURCES:
            if workspace is not None:
                with contextlib.suppress(OSError, UnicodeDecodeError):
                    found[name] = (workspace / name).read_text(encoding="utf-8")
        for telegram_id, prompt in self.instructions().items():
            found[f"instructions:{telegram_id}"] = prompt
        return found

    def token(self) -> str | None:
        """The bot's token as the old Klepa keeps it: inline, in a file, or in its secret store. Never printed."""
        value = self._telegram().get("botToken")
        if isinstance(value, str) and value.strip():
            return value.strip()
        file = self._telegram().get("tokenFile")
        if isinstance(file, str) and file:
            with contextlib.suppress(OSError, UnicodeDecodeError):
                text = Path(file).expanduser().read_text(encoding="utf-8").strip()
                return text or None
        if isinstance(value, dict) and value.get("source") == "store" and isinstance(value.get("id"), str):
            with contextlib.suppress(sqlite3.Error, OldKlepaError), self.connect() as conn:
                row = conn.execute(
                    "SELECT value FROM secret_store_entries WHERE scope_kind = 'team' AND scope_id = '' AND name = ? "
                    "AND deleted_at_ms IS NULL",
                    (value["id"],),
                ).fetchone()
                if row is not None and str(row[0]).strip():
                    return str(row[0]).strip()
        return None

    def delivered(self) -> int:
        """How many messages the old Klepa has delivered: a new one after `--back` says it answers again."""
        with self.connect() as conn:
            try:
                return int(conn.execute("SELECT COUNT(*) FROM delivery_queue_entries WHERE status = 'completed'")
                           .fetchone()[0])  # fmt: skip
            except sqlite3.OperationalError:
                return 0

    def busy(self) -> list[str]:
        """What the old Klepa is still doing: deliveries not done, tasks running. Empty when it is quiet."""
        checks = (
            ("deliveries pending", "SELECT COUNT(*) FROM delivery_queue_entries WHERE status NOT IN "
             "('completed', 'failed')"),
            ("tasks running", "SELECT COUNT(*) FROM task_runs WHERE status IN ('queued', 'running')"),
        )  # fmt: skip
        reasons = []
        with self.connect() as conn:
            for reason, sql in checks:
                try:
                    count = int(conn.execute(sql).fetchone()[0])
                except sqlite3.OperationalError:  # an OpenClaw without that table has nothing of it
                    continue
                if count:
                    reasons.append(f"{reason}: {count}")
        return reasons
