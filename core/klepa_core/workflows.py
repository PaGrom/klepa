"""Stage 5: workflows the family teaches by example (design 2026-12-06-klepa-stage5-workflows-design.md).

A workflow is a named list of steps of fixed kinds. The model proposes it from the person's own words; the approver
switches it on (the owner for the shared space, the person for their own); Core runs the active version on a press.
A new version supersedes the one before; a rollback brings that one back. Past runs stay as they were.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from datetime import time as time_of_day
from pathlib import Path
from typing import Any

from .config import Member
from .db import transaction
from .events import EventLog
from .gatekeeper.outbox import Outbox
from .knowledge import ASKED_REMINDER_KINDS, Knowledge, of_its_record
from .locale import Locale
from .merge import reindex, resolve
from .names import sanitize_original_name
from .originals import READABLE, original_document, stems
from .recurrence import Rule
from .reminders import ReminderRefused, Reminders
from .search import find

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
MARK_WORKFLOWS = 20  # the most document workflows an attachment's mark names
KNOWN_FILLS = ("date", "year", "sender")
FILL_CHARS = 40  # a fill-in the model gives when it offers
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
        raise WorkflowError(f"{step['kind']}: 'to' must be a member of the family")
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
            days = 0 if step.get("before_days") is None else step["before_days"]  # null is as if left out (#208)
            if not isinstance(days, int) or isinstance(days, bool) or not 0 <= days <= MAX_BEFORE_DAYS:
                raise WorkflowError(f"remind: before_days is 0 to {MAX_BEFORE_DAYS}")
            kept.append({"kind": kind, "to": _member(step, space, members), "before_days": days})
        elif kind == "summary":
            on = str(step.get("on") or "")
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

    def listing(self, person: str) -> str | None:
        """The document workflows the person may run, by id, name and «when» (at most 20); None when there are none."""
        rows = [row for row in self.visible(person) if row["trigger"] == "document" and row["version"] is not None]
        if not rows:
            return None
        return "; ".join(
            f"workflow {row['id']} «{row['name']}»" + (f": {row['describe']}" if row["describe"] else "")
            for row in rows[:MARK_WORKFLOWS]
        )

    def mark(self, person: str) -> str | None:
        """What the model reads under a person's attachment: the document workflows it may offer."""
        named = self.listing(person)
        if named is None:
            return None
        return (
            f"workflows the person may run on a file like this: {named}. When a file above is one of these, offer it "
            "with workflows action offer (the workflow and the record); Core puts the button under your answer"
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


# ---- running -----------------------------------------------------------------------------------------------------
WAIT_SECONDS = 86400.0  # a remind step waits this long for the record's date to be found
REMIND_AT = time_of_day(9, 0)
SUMMARY_AT = time_of_day(9, 5)  # the daily job of the yearly summaries
SUMMARY_ITEMS = 50
SUMMARY_CHARS = 3500  # one Telegram message, with room for the line around the items
SUMMARY_LATE_DAYS = 7  # a summary Core was down for comes this many days late at most


def _summary_day(on: str, today: date) -> date | None:
    """The latest day `on` (MM-DD) fell on, today or before; 29 February in other years is the 28th."""
    month, day = (int(part) for part in on.split("-"))
    for year in (today.year, today.year - 1):
        try:
            when = date(year, month, day)
        except ValueError:
            when = date(year, month, 28)
        if when <= today:
            return when
    return None


@dataclass(frozen=True)
class StepResult:
    kind: str
    ok: bool
    detail: str  # what the run line says of it: a label, a name, "waiting", "no_date", "refused", ...


def _arrival(row: sqlite3.Row, tz: tzinfo) -> date:
    """The day the record came, in the family's zone."""
    if row["message_date"]:
        return datetime.fromtimestamp(int(row["message_date"]), tz).date()
    return datetime.fromisoformat(str(row["received_at"]).replace("Z", "+00:00")).astimezone(tz).date()


class Runner:
    """Core runs a workflow's active version itself, step by step, each checked again as of now: the rights of the
    episode it was learnt in are never carried (#47139)."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        workflows: Workflows,
        outbox: Outbox,
        reminders: Reminders | None,
        knowledge: Knowledge | None,
        incoming_dir: Path,
        members: Mapping[str, Member],
        locale: Locale,
        *,
        tz: tzinfo,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = conn
        self.workflows = workflows
        self.outbox = outbox
        self.reminders = reminders
        self.knowledge = knowledge
        self.incoming_dir = incoming_dir
        self.members = members
        self.locale = locale
        self.tz = tz
        self.clock = clock

    def _names(self) -> dict[str, str]:
        return {person: member.name for person, member in self.members.items()}

    def record(self, person: str, record_id: str) -> sqlite3.Row | None:
        """The record as the person may see it now: shared or their own, in a readable state."""
        row: sqlite3.Row | None = self.conn.execute(
            f"SELECT * FROM evidence WHERE id = ? AND space_id IN ('shared', ?) "
            f"AND state IN ({','.join('?' * len(READABLE))})",
            (resolve(self.conn, record_id), f"personal:{person}", *READABLE),
        ).fetchone()
        return row

    def _say(self, key: str, chat_id: int, text: str) -> None:
        self.outbox.enqueue_text(key, chat_id, text)

    def run(
        self,
        workflow_id: int,
        person: str,
        chat_id: int,
        record_id: str | None = None,
        fills: Mapping[str, str] | None = None,
    ) -> list[StepResult]:
        """Runs the version active now on the record (a document workflow) or for the person (a request). The person
        hears one line: what was done, and what was refused and why."""
        flow = self.conn.execute("SELECT * FROM workflow WHERE id = ?", (workflow_id,)).fetchone()
        pinned = self.workflows.active(workflow_id)
        if flow is None or pinned is None or flow["space_id"] not in ("shared", f"personal:{person}"):
            return []
        version, steps = pinned
        name = str(flow["name"])
        row = None
        if flow["trigger"] == "document":
            row = None if record_id is None else self.record(person, record_id)
            if row is None:
                self._say(f"workflow:none:{secrets.token_hex(8)}", chat_id,
                          self.locale.text("workflow_unavailable").format(name=name))  # fmt: skip
                return [StepResult(step["kind"], False, "unavailable") for step in steps]
            done = self.conn.execute(
                "SELECT 1 FROM workflow_run WHERE workflow_id = ? AND version = ? AND record_id = ?",
                (workflow_id, version, row["id"]),
            ).fetchone()
            if done is not None:
                self._say(f"workflow:again:{secrets.token_hex(8)}", chat_id,
                          self.locale.text("workflow_already_done").format(name=name))  # fmt: skip
                return []
        checked: list[dict[str, Any] | None] = []
        for step in steps:  # each step against today's members: one that names someone gone is refused alone
            try:
                checked.append(check_steps(str(flow["trigger"]), [step], space=str(flow["space_id"]),
                                           members=self._names())[0])  # fmt: skip
            except WorkflowError:
                checked.append(None)
        if all(step is None for step in checked):
            refused = [StepResult(step["kind"], False, "refused") for step in steps]
            self._say(f"workflow:none:{secrets.token_hex(8)}", chat_id, self._line(name, refused))
            return refused
        now = self.clock()
        with transaction(self.conn):
            run_id = int(
                self.conn.execute(
                    "INSERT INTO workflow_run(workflow_id, version, record_id, person_id, started_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (workflow_id, version, None if row is None else row["id"], person, now),
                ).lastrowid
                or 0
            )
            if row is not None:  # what the workflow collects for its summary, whatever the record is named
                tags = list(json.loads(row["tags"] or "[]"))
                if f"wf:{workflow_id}" not in tags:
                    tags.append(f"wf:{workflow_id}")
                    self.conn.execute("UPDATE evidence SET tags = ? WHERE id = ?", (json.dumps(tags), row["id"]))
        results: list[StepResult] = []
        waiting: list[dict[str, Any]] = []
        for n, (step, kept) in enumerate(zip(steps, checked, strict=True)):
            if kept is None:
                results.append(StepResult(step["kind"], False, "refused"))
                continue
            step = kept
            try:
                outcome = self._step(step, n, run_id, name, person, chat_id, row, dict(fills or {}))
            except Exception as exc:  # one step that breaks is that step's failure; the rest go on
                self.workflows.events.log(
                    "workflow_step_error", {"run": run_id, "step": n, "error": type(exc).__name__}
                )
                outcome = [StepResult(step["kind"], False, "refused")]
            for result in outcome:
                if result.detail == "waiting":
                    waiting.append({"n": len(results), "to": step["to"], "before_days": step["before_days"],
                                    "until": now + WAIT_SECONDS})  # fmt: skip
                results.append(result)
        self.conn.execute(
            "UPDATE workflow_run SET ended_at = ?, result = ? WHERE id = ?",
            (self.clock(), json.dumps({"steps": [r.__dict__ for r in results], "waiting": waiting}), run_id),
        )
        self.workflows.events.log("workflow_run", {"workflow": workflow_id, "version": version, "run": run_id})
        self._say(f"workflow:run:{run_id}", chat_id, self._line(name, results))
        return results

    def _line(self, name: str, results: list[StepResult]) -> str:
        parts = [self._word(result) for result in results]
        return self.locale.text("workflow_done").format(name=name, steps="; ".join(part for part in parts if part))

    def _word(self, result: StepResult) -> str:
        text = self.locale.text
        if result.detail in ("refused", "unavailable"):
            return text("workflow_step_refused").format(step=text(f"workflow_kind_{result.kind}"))
        if result.kind == "label":
            key = "workflow_step_label" if result.ok else "workflow_step_label_kept"
            return text(key).format(label=result.detail)
        if result.kind == "send":
            return text("workflow_step_send").format(who=result.detail)
        if result.kind == "remind":
            if result.detail == "waiting":
                return text("workflow_step_waiting")
            if result.detail == "no_date":
                return text("workflow_step_no_date")
            return text("workflow_step_remind").format(when=result.detail)
        if result.kind == "pack":
            key = "workflow_step_pack" if result.ok else "workflow_step_not_found"
            return text(key).format(item=result.detail)
        return text("workflow_step_summary").format(on=result.detail)

    def _step(
        self,
        step: dict[str, Any],
        n: int,
        run_id: int,
        name: str,
        person: str,
        chat_id: int,
        row: sqlite3.Row | None,
        fills: dict[str, str],
    ) -> list[StepResult]:
        kind = step["kind"]
        if kind == "pack":
            return self._pack(step, run_id, person, chat_id)
        assert row is not None
        if kind == "label":
            return [self._label(step, row, fills)]
        if kind == "send":
            return [self._send(step, run_id, name, person, row)]
        if kind == "remind":
            return [self._remind(step["to"], int(step["before_days"]), person, row, waited=False)]
        return [StepResult("summary", True, str(step["on"]))]

    def filled(self, text: str, row: sqlite3.Row, fills: Mapping[str, str]) -> str | None:
        """A label's text with its placeholders filled for this record; None when one is missing or it is too long."""
        arrived = _arrival(row, self.tz)
        sender = self.members.get(str(row["authenticated_subject"]))
        values = {"date": arrived.isoformat(), "year": str(arrived.year), "sender": sender.name if sender else ""}
        values |= {key: " ".join(str(value).split())[:FILL_CHARS] for key, value in fills.items()}
        if any(not values.get(field) for field in _FILL.findall(text)):
            return None
        label = " ".join(_FILL.sub(lambda match: values[match.group(1)], text).split())
        return label if label and len(label) <= LABEL_CHARS else None

    def _label(self, step: dict[str, Any], row: sqlite3.Row, fills: dict[str, str]) -> StepResult:
        label = self.filled(step["text"], row, fills)
        if label is None:
            return StepResult("label", False, "refused")
        if row["label"] and (row["label_by"] or "person") != "workflow":  # a name the person gave stays
            return StepResult("label", False, str(row["label"]))
        with transaction(self.conn):
            self.conn.execute("UPDATE evidence SET label = ?, label_by = 'workflow' WHERE id = ?", (label, row["id"]))
            reindex(self.conn, str(row["id"]))
        return StepResult("label", True, label)

    def _send(self, step: dict[str, Any], run_id: int, name: str, person: str, row: sqlite3.Row) -> StepResult:
        to = str(step["to"])
        member = self.members.get(to)
        space = str(row["space_id"])
        if member is None or space not in ("shared", f"personal:{to}"):
            return StepResult("send", False, "refused")
        document = original_document(row, self.incoming_dir)
        if document is None:
            return StepResult("send", False, "refused")
        sender = self.members[person].name if person in self.members else person
        line = self.locale.text("workflow_forwarded").format(sender=sender, name=name, file=document["name"])
        key = f"workflow:{run_id}:{to}:{row['id']}"
        with transaction(self.conn):
            self.outbox.enqueue_text(key + ":line", member.telegram_id, line)
            self.outbox.enqueue_document(key, member.telegram_id, document)
            if self.knowledge is not None:  # the recipient was given the record, as by send_original
                self.knowledge.disclose(person=to, run_id=f"workflow:{run_id}", tool="workflow", kind="record",
                                        item=str(row["id"]), space=space)  # fmt: skip
        return StepResult("send", True, member.name)

    def _date(self, record_id: str) -> sqlite3.Row | None:
        """The record's nearest date still ahead, as remembered from it (its current, shown version)."""
        today = datetime.fromtimestamp(self.clock(), self.tz).date().isoformat()
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT key, version, field_value FROM fact WHERE source_evidence_id = ? AND superseded_by IS NULL "
            "AND status != 'hidden' AND conflict_with IS NULL AND field_kind LIKE 'date%' AND field_kind NOT LIKE ? "
            "AND field_value GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' AND field_value > ? "
            f"AND {of_its_record()} "
            "ORDER BY field_value LIMIT 1",
            (record_id, ASKED_REMINDER_KINDS, today),
        ).fetchone()
        return row

    def _reading(self, record_id: str) -> bool:
        """Its text or facts may still come: the record is read, or its facts not yet taken from its text (the final
        review's I2: a photo pressed at once has no extraction yet)."""
        busy = self.conn.execute(
            "SELECT 1 FROM job WHERE evidence_id = ? AND state IN ('queued', 'running') "
            "UNION ALL SELECT 1 FROM reading WHERE evidence_id = ? AND state IN ('queued', 'running') "
            "UNION ALL SELECT 1 FROM extraction WHERE evidence_id = ? AND state IN ('queued', 'running') "
            "UNION ALL SELECT 1 FROM evidence_text t WHERE t.evidence_id = ? AND NOT EXISTS "
            "(SELECT 1 FROM extraction x WHERE x.evidence_id = t.evidence_id) LIMIT 1",
            (record_id, record_id, record_id, record_id),
        ).fetchone()
        return busy is not None

    def _remind(self, to: str, before: int, person: str, row: sqlite3.Row, *, waited: bool) -> StepResult:
        # the same rule as send: a reminder names the record and its date (the final review's I1)
        if self.reminders is None or to not in self.members or str(row["space_id"]) not in ("shared", f"personal:{to}"):
            return StepResult("remind", False, "refused")
        found = self._date(str(row["id"]))
        if found is None:
            if not waited and self._reading(str(row["id"])):
                return StepResult("remind", True, "waiting")
            return StepResult("remind", False, "no_date")
        day = date.fromisoformat(str(found["field_value"])) - timedelta(days=before)
        today = datetime.fromtimestamp(self.clock(), self.tz).date()
        day = max(day, today + timedelta(days=1)) if day <= today else day
        what = row["label"] or sanitize_original_name(row["original_name"] or row["disk_name"])
        text = self.locale.text("workflow_remind_text").format(file=what, date=found["field_value"])
        try:
            created = self.reminders.create(
                creator=person,
                recipients=[to],
                text=text,
                rule=Rule("once"),
                start=day,
                at=REMIND_AT,
                exact=False,
                night_ok=False,
                private=str(row["space_id"]) != "shared",
                run_id=None,
                fact=(str(found["key"]), int(found["version"])),
                source="workflow",
            )
        except ReminderRefused:
            return StepResult("remind", False, "refused")
        return StepResult("remind", True, self.reminders.when(created.first))

    def _pack(self, step: dict[str, Any], run_id: int, person: str, chat_id: int) -> list[StepResult]:
        """Each query's best record the person may see, sent to them; what is not found is named."""
        results: list[StepResult] = []
        spaces = ("shared", f"personal:{person}")
        for n, query in enumerate(step["queries"]):
            hits = find(self.conn, spaces, READABLE, stems(query), 1)
            row = None if not hits else self.record(person, hits[0].evidence_id)
            document = None if row is None else original_document(row, self.incoming_dir)
            if row is None or document is None:
                results.append(StepResult("pack", False, query))
                continue
            with transaction(self.conn):
                self.outbox.enqueue_document(f"workflow:{run_id}:pack:{n}", chat_id, document)
                if self.knowledge is not None:
                    self.knowledge.disclose(person=person, run_id=f"workflow:{run_id}", tool="workflow",
                                            kind="record", item=str(row["id"]), space=str(row["space_id"]))  # fmt: skip
            results.append(StepResult("pack", True, str(document["name"])))
        return results

    def due(self) -> int:
        """Remind steps that waited for their record's date: set once it is found; told when none comes."""
        settled = 0
        now = self.clock()
        for run in self.conn.execute(
            "SELECT * FROM workflow_run WHERE result LIKE '%\"waiting\": [{%' ORDER BY id"
        ).fetchall():
            result = json.loads(run["result"])
            row = self.record(str(run["person_id"]), str(run["record_id"]))
            still: list[dict[str, Any]] = []
            for wait in result["waiting"]:
                if row is None:
                    continue
                outcome = self._remind(str(wait["to"]), int(wait["before_days"]), str(run["person_id"]), row,
                                       waited=True)  # fmt: skip
                if outcome.detail == "no_date" and self._reading(str(row["id"])) and now < float(wait["until"]):
                    still.append(wait)
                    continue
                result["steps"][int(wait["n"])] = outcome.__dict__
                if outcome.ok:
                    settled += 1
                flow = self.conn.execute("SELECT name FROM workflow WHERE id = ?", (run["workflow_id"],)).fetchone()
                member = self.members.get(str(run["person_id"]))
                if member is not None and flow is not None:
                    self._say(f"workflow:late:{run['id']}:{wait['n']}", member.telegram_id,
                              self._line(str(flow["name"]), [outcome]))  # fmt: skip
            result["waiting"] = still
            self.conn.execute("UPDATE workflow_run SET result = ? WHERE id = ?", (json.dumps(result), run["id"]))
        return settled

    def summaries(self, day: str) -> int:
        """The daily job: each active workflow whose summary falls today sends its person the records it collected
        that year (the previous one for a date in January to March), once a year."""
        today = date.fromisoformat(day)
        sent = 0
        rows = self.conn.execute(
            "SELECT w.id, w.name, w.space_id, v.version, v.steps, v.proposed_by FROM workflow w "
            "JOIN workflow_version v ON v.workflow_id = w.id AND v.state = 'active' ORDER BY w.id"
        ).fetchall()
        for row in rows:
            on = next((step["on"] for step in json.loads(row["steps"]) if step["kind"] == "summary"), None)
            due = None if on is None else _summary_day(str(on), today)
            if due is None or not 0 <= (today - due).days <= SUMMARY_LATE_DAYS:
                continue
            year = due.year - 1 if due.month <= 3 else due.year
            space = str(row["space_id"])
            person = space.removeprefix("personal:") if space.startswith("personal:") else str(row["proposed_by"])
            member = self.members.get(person)
            done = self.conn.execute(
                "SELECT 1 FROM workflow_run WHERE workflow_id = ? AND record_id IS NULL AND result = ?",
                (row["id"], json.dumps({"summary": year})),
            ).fetchone()
            if member is None or done is not None:
                continue
            items = []
            for record in self.conn.execute(
                f"SELECT * FROM evidence WHERE tags LIKE ? AND space_id IN ('shared', ?) "
                f"AND state IN ({','.join('?' * len(READABLE))}) ORDER BY received_at",
                (f'%"wf:{row["id"]}"%', f"personal:{person}", *READABLE),
            ):
                arrived = _arrival(record, self.tz)
                if arrived.year == year:
                    what = record["label"] or sanitize_original_name(record["original_name"] or record["disk_name"])
                    items.append(f"• {what} — {arrived.isoformat()}")
            name = str(row["name"])
            if items:
                shown: list[str] = []
                for item in items[:SUMMARY_ITEMS]:
                    if sum(len(line) + 1 for line in shown) + len(item) > SUMMARY_CHARS:
                        break
                    shown.append(item)
                if len(shown) < len(items):
                    shown.append("…")
                text = self.locale.text("workflow_summary").format(
                    name=name, year=year, count=len(items), items="\n".join(shown)
                )
            else:
                text = self.locale.text("workflow_summary_empty").format(name=name, year=year)
            now = self.clock()
            with transaction(self.conn):
                self.conn.execute(
                    "INSERT INTO workflow_run(workflow_id, version, record_id, person_id, started_at, ended_at, "
                    "result) VALUES (?, ?, NULL, ?, ?, ?, ?)",
                    (row["id"], row["version"], person, now, now, json.dumps({"summary": year})),
                )
                self._say(f"workflow:summary:{row['id']}:{year}", member.telegram_id, text)
            sent += 1
        return sent

    async def on_day(self, day: str) -> None:
        """The daily job's form of `summaries`."""
        self.summaries(day)
