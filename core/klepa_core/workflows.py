"""Stage 5: workflows the family teaches by example (design 2026-12-06-klepa-stage5-workflows-design.md).

A workflow is a named list of steps of fixed kinds. The model proposes it from the person's own words; the approver
switches it on (the owner for the shared space, the person for their own); Core runs the active version on a press.
A new version supersedes the one before; a rollback brings that one back. Past runs stay as they were.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Callable, Mapping
from typing import Any

from .db import transaction
from .events import EventLog

STEP_KINDS = ("label", "send", "remind", "pack", "summary")
TRIGGER_STEPS = {"document": ("label", "send", "remind", "summary"), "request": ("pack",)}
MAX_STEPS = 6
NAME_CHARS = 60
DESCRIBE_CHARS = 120
LABEL_CHARS = 100
QUERY_CHARS = 60
MAX_QUERIES = 8
MAX_BEFORE_DAYS = 60
PROPOSAL_SECONDS = 7 * 86400
KNOWN_FILLS = ("date", "year", "sender")
_FILL = re.compile(r"\{(\w+)\}")
_ON = re.compile(r"(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])")


class WorkflowError(ValueError):
    """A workflow or its steps that Core will not keep; the reason is short English for the model."""


def _line(value: object, limit: int, what: str) -> str:
    text = " ".join(str(value or "").split())
    if not text or len(text) > limit:
        raise WorkflowError(f"{what} is one line of at most {limit} characters")
    return text


def _member(step: Mapping[str, Any], space: str, members: Mapping[str, str]) -> str:
    to = str(step.get("to", ""))
    if to not in members:
        raise WorkflowError(f"{step['kind']}: 'to' must be a member's person id")
    if space.startswith("personal:") and to != space.removeprefix("personal:"):
        raise WorkflowError("a personal workflow sends and reminds only its own person")
    return to


def check_steps(
    trigger: str, steps: list[dict[str, Any]], *, space: str, members: Mapping[str, str]
) -> list[dict[str, Any]]:
    """The steps as Core keeps them, or WorkflowError. Checked when proposed and again at every run."""
    allowed = TRIGGER_STEPS.get(trigger)
    if allowed is None:
        raise WorkflowError("trigger is 'document' or 'request'")
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        raise WorkflowError(f"a workflow has 1 to {MAX_STEPS} steps")
    kept: list[dict[str, Any]] = []
    for step in steps:
        kind = step.get("kind") if isinstance(step, dict) else None
        if kind not in allowed:
            raise WorkflowError(f"a {trigger} workflow's steps are: {', '.join(allowed)}")
        if kind == "label":
            kept.append({"kind": kind, "text": _line(step.get("text"), LABEL_CHARS, "a label")})
        elif kind == "send":
            kept.append({"kind": kind, "to": _member(step, space, members)})
        elif kind == "remind":
            days = step.get("before_days", 0)
            if not isinstance(days, int) or isinstance(days, bool) or not 0 <= days <= MAX_BEFORE_DAYS:
                raise WorkflowError(f"remind: before_days is 0 to {MAX_BEFORE_DAYS}")
            kept.append({"kind": kind, "to": _member(step, space, members), "before_days": days})
        elif kind == "summary":
            on = str(step.get("on", ""))
            if not _ON.fullmatch(on):
                raise WorkflowError("summary: 'on' is MM-DD")
            kept.append({"kind": kind, "on": on})
        else:  # pack
            queries = step.get("queries")
            if not isinstance(queries, list) or not 1 <= len(queries) <= MAX_QUERIES:
                raise WorkflowError(f"pack: 1 to {MAX_QUERIES} queries")
            kept.append({"kind": kind, "queries": [_line(q, QUERY_CHARS, "a query") for q in queries]})
    if sum(step["kind"] == "summary" for step in kept) > 1:
        raise WorkflowError("at most one summary")
    return kept


def fill_ins(steps: list[dict[str, Any]]) -> list[str]:
    """What the model fills in when it offers: a label's placeholders Core does not fill itself."""
    names: list[str] = []
    for step in steps:
        if step["kind"] == "label":
            for name in _FILL.findall(step["text"]):
                if name not in KNOWN_FILLS and name not in names:
                    names.append(name)
    return names


def approver(space: str, owner: str) -> str:
    """Who switches a workflow on and rolls it back (the owner's choice A, 2026-12-06)."""
    return space.removeprefix("personal:") if space.startswith("personal:") else owner


class Workflows:
    def __init__(
        self,
        conn: sqlite3.Connection,
        events: EventLog,
        *,
        owner: str,
        members: Mapping[str, str],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = conn
        self.events = events
        self.owner = owner
        self.members = members
        self.clock = clock

    def propose(
        self,
        person: str,
        space: str,
        name: str,
        trigger: str,
        describe: str | None,
        steps: list[dict[str, Any]],
    ) -> tuple[int, int]:
        """A new workflow, or a new version of the space's workflow of that name; it waits for its approver."""
        name = _line(name, NAME_CHARS, "a name")
        describe = None if describe in (None, "") else _line(describe, DESCRIBE_CHARS, "'describe'")
        kept = check_steps(trigger, steps, space=space, members=self.members)
        now = self.clock()
        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT id, trigger FROM workflow WHERE space_id = ? AND name = ?", (space, name)
            ).fetchone()
            if row is None:
                workflow_id = int(
                    self.conn.execute(
                        "INSERT INTO workflow(space_id, owner_person_id, name, trigger, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (space, person, name, trigger, now),
                    ).lastrowid
                    or 0
                )
            elif row["trigger"] != trigger:
                raise WorkflowError("a workflow keeps its trigger; give a new one another name")
            else:
                workflow_id = int(row["id"])
            version = int(
                self.conn.execute(
                    "SELECT COALESCE(MAX(version), 0) + 1 FROM workflow_version WHERE workflow_id = ?", (workflow_id,)
                ).fetchone()[0]
            )
            self.conn.execute(
                "INSERT INTO workflow_version(workflow_id, version, steps, describe, state, proposed_by, proposed_at) "
                "VALUES (?, ?, ?, ?, 'proposed', ?, ?)",
                (workflow_id, version, json.dumps(kept), describe, person, now),
            )
        self.events.log("workflow_proposed", {"workflow": workflow_id, "version": version})
        return workflow_id, version

    def space_of(self, workflow_id: int) -> str | None:
        row = self.conn.execute("SELECT space_id FROM workflow WHERE id = ?", (workflow_id,)).fetchone()
        return None if row is None else str(row[0])

    def decide(self, workflow_id: int, version: int, person: str, yes: bool) -> bool:
        """The approver switches a proposed version on (the one before is superseded) or rejects it."""
        space = self.space_of(workflow_id)
        if space is None or person != approver(space, self.owner):
            return False
        now = self.clock()
        with transaction(self.conn):
            if yes:
                self.conn.execute(
                    "UPDATE workflow_version SET state = 'superseded' WHERE workflow_id = ? AND state = 'active' "
                    "AND EXISTS (SELECT 1 FROM workflow_version WHERE workflow_id = ? AND version = ? "
                    "AND state = 'proposed')",
                    (workflow_id, workflow_id, version),
                )
            claimed = self.conn.execute(
                "UPDATE workflow_version SET state = ?, decided_at = ? "
                "WHERE workflow_id = ? AND version = ? AND state = 'proposed'",
                ("active" if yes else "rejected", now, workflow_id, version),
            ).rowcount
        if claimed:
            self.events.log("workflow_decided", {"workflow": workflow_id, "version": version, "yes": yes})
        return bool(claimed)

    def rollback(self, workflow_id: int, person: str) -> int | None:
        """The approver brings back the newest version superseded before the active one."""
        space = self.space_of(workflow_id)
        if space is None or person != approver(space, self.owner):
            return None
        with transaction(self.conn):
            active = self.conn.execute(
                "SELECT version FROM workflow_version WHERE workflow_id = ? AND state = 'active'", (workflow_id,)
            ).fetchone()
            if active is None:
                return None
            before = self.conn.execute(
                "SELECT MAX(version) FROM workflow_version WHERE workflow_id = ? AND state = 'superseded' "
                "AND version < ?",
                (workflow_id, active[0]),
            ).fetchone()[0]
            if before is None:
                return None
            self.conn.execute(
                "UPDATE workflow_version SET state = 'rolled_back' WHERE workflow_id = ? AND version = ?",
                (workflow_id, active[0]),
            )
            self.conn.execute(
                "UPDATE workflow_version SET state = 'active' WHERE workflow_id = ? AND version = ?",
                (workflow_id, before),
            )
        self.events.log("workflow_rolled_back", {"workflow": workflow_id, "to": int(before)})
        return int(before)

    def active(self, workflow_id: int) -> tuple[int, list[dict[str, Any]]] | None:
        row = self.conn.execute(
            "SELECT version, steps FROM workflow_version WHERE workflow_id = ? AND state = 'active'", (workflow_id,)
        ).fetchone()
        return None if row is None else (int(row["version"]), list(json.loads(row["steps"])))

    def visible(self, person: str) -> list[sqlite3.Row]:
        """The shared space's workflows and the person's own, each with its active version (if any)."""
        return list(
            self.conn.execute(
                "SELECT w.id, w.space_id, w.name, w.trigger, v.version, v.steps, v.describe "
                "FROM workflow w LEFT JOIN workflow_version v ON v.workflow_id = w.id AND v.state = 'active' "
                "WHERE w.space_id IN ('shared', ?) ORDER BY w.id",
                (f"personal:{person}",),
            )
        )

    def drop_stale(self) -> int:
        """Proposals nobody decided within a week are dropped."""
        dropped = self.conn.execute(
            "UPDATE workflow_version SET state = 'dropped' WHERE state = 'proposed' AND proposed_at < ?",
            (self.clock() - PROPOSAL_SECONDS,),
        ).rowcount
        if dropped:
            self.events.log("workflow_proposals_dropped", {"count": dropped})
        return int(dropped)
