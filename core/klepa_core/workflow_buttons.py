"""Stage 5: the buttons of workflows (design 2026-12-06-klepa-stage5-workflows-design.md).

The approver's card switches a proposed version on or rejects it, and a back card rolls one back; an offer's button
runs the active version on a record. A card or an offer joins the model's answer to the person's message when it is
for that person, and goes alone to the approver otherwise. Every press is one use, by its own person only.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import sqlite3
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from .buttons import callback_data
from .config import Member
from .db import transaction
from .gatekeeper.outbox import Outbox
from .host.outbox import Addendum
from .locale import Locale
from .workflows import Runner, WorkflowError, Workflows, approver, fill_ins

ACTION = "wf:"  # wf:on|no:<workflow>:<version>, wf:back:<workflow>:<active version>, wf:run:<record>
BUTTON_TTL_SECONDS = 7 * 86400.0  # a proposal waits a week for its approver
OFFER_AFTER_SECONDS = 86400.0  # a record read later is offered only this soon after it came
SAY_WAIT_SECONDS = 120.0  # a line no answer took goes alone
TICK_SECONDS = 30.0


class OfferRefused(ValueError):
    """An offer Core will not make; the reason is short English for the model."""


Button = tuple[str, str, str]  # row id (sent as callback_data(id)), action, text


class WorkflowButtons:
    def __init__(
        self,
        conn: sqlite3.Connection,
        outbox: Outbox,
        workflows: Workflows,
        runner: Runner,
        locale: Locale,
        *,
        members: Mapping[str, Member],
        owner: str,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = conn
        self.outbox = outbox
        self._acted = False
        self.workflows = workflows
        self.runner = runner
        self.locale = locale
        self.members = members
        self.owner = owner
        self.clock = clock
        self._unsaid: dict[tuple[int, int], list[tuple[float, str, list[Button]]]] = {}

    # ---- what the cards say -------------------------------------------------------------------------------------
    def _name(self, person: str) -> str:
        member = self.members.get(person)
        return member.name if member is not None else person

    def steps_in_words(self, steps: list[dict[str, Any]], labels: Mapping[int, str] | None = None) -> str:
        """The steps as the person reads them; a label is shown filled in when the offer knows its record."""
        text = self.locale.text
        words = []
        for n, step in enumerate(steps):
            kind = step["kind"]
            if kind == "label":
                words.append(text("workflow_plan_label").format(label=(labels or {}).get(n, step["text"])))
            elif kind == "send":
                words.append(text("workflow_plan_send").format(who=self._name(step["to"])))
            elif kind == "remind":
                words.append(text("workflow_plan_remind").format(who=self._name(step["to"]), days=step["before_days"]))
            elif kind == "pack":
                words.append(text("workflow_plan_pack").format(items=", ".join(step["queries"])))
            else:
                words.append(text("workflow_plan_summary").format(on=step["on"]))
        return "; ".join(words)

    def _version(self, workflow_id: int, version: int) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT w.name, w.space_id, w.trigger, v.steps, v.describe, v.proposed_by, v.state FROM workflow w "
            "JOIN workflow_version v ON v.workflow_id = w.id WHERE w.id = ? AND v.version = ?",
            (workflow_id, version),
        ).fetchone()
        return row

    # ---- telling ------------------------------------------------------------------------------------------------
    def _chat(self, person: str) -> int | None:
        member = self.members.get(person)
        return None if member is None else member.telegram_id

    def _markup(self, buttons: list[Button]) -> dict[str, Any]:
        return {
            "inline_keyboard": [[{"text": label, "callback_data": callback_data(data)}] for data, _, label in buttons]
        }

    def _register(self, key: str, chat_id: int, buttons: list[Button]) -> None:
        for data, action, _ in buttons:
            self.conn.execute(
                "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
                (data, action, chat_id, key, self.clock() + BUTTON_TTL_SECONDS),
            )

    def _alone(self, chat_id: int, text: str, buttons: list[Button], reply_to: int | None = None) -> None:
        key = f"workflow:say:{secrets.token_hex(8)}"
        with transaction(self.conn):
            self.outbox.enqueue_text(key, chat_id, text, reply_to=reply_to,
                                     reply_markup=self._markup(buttons) if buttons else None)  # fmt: skip
            self._register(key, chat_id, buttons)

    def _tell(self, chat_id: int, reply_to: int | None, text: str, buttons: list[Button] | None = None) -> None:
        """Under the model's answer to this message, or alone when there is none to join."""
        if reply_to is None:
            self._alone(chat_id, text, buttons or [])
            return
        self._unsaid.setdefault((chat_id, reply_to), []).append((self.clock(), text, buttons or []))

    def addendum(self, chat_id: int, reply_to: int | None) -> Addendum | None:
        """Core's lines and buttons for the model's answer to this message, once; the buttons are registered with the
        key the answer is queued under."""
        items = self._unsaid.pop((chat_id, reply_to), []) if reply_to is not None else []
        if not items:
            return None
        buttons = [button for _, _, each in items for button in each]
        text = "\n".join(line for _, line, _ in items)
        if not buttons:
            return Addendum(text)
        return Addendum(text, markup=self._markup(buttons), placed=lambda key: self._register(key, chat_id, buttons))

    def say_now(self, chat_id: int, reply_to: int, sent_message_id: int) -> None:
        """Channel mode (#541): OpenClaw sent the model's answer to this message, which takes no addendum; Core's lines
        and cards for it go alone at once, under the person's message."""
        items = self._unsaid.get((chat_id, reply_to), [])
        while items:  # each leaves the list once it is queued: a failed send leaves the rest to say_unsaid
            _, text, buttons = items[0]
            self._alone(chat_id, text, buttons, reply_to)
            items.pop(0)
        self._unsaid.pop((chat_id, reply_to), None)

    def say_unsaid(self, older_than: float = SAY_WAIT_SECONDS) -> int:
        said = 0
        for (chat_id, reply_to), items in list(self._unsaid.items()):
            for item in [item for item in items if self.clock() - item[0] >= older_than]:
                self._alone(chat_id, item[1], item[2], reply_to)
                items.remove(item)
                said += 1
            if not items:
                del self._unsaid[(chat_id, reply_to)]
        return said

    def _waits(self, chat_id: int, reply_to: int | None, name: str, who: str) -> None:
        line = self.locale.text("workflow_sent_for_approval").format(name=name, who=self._name(who))
        self._tell(chat_id, reply_to, line)

    # ---- the approver's cards -----------------------------------------------------------------------------------
    def card(self, workflow_id: int, version: int, asker: str, chat_id: int, reply_to: int | None) -> None:
        """The approver's card for a proposed version: under the answer when the asker approves, else alone in the
        approver's chat, and the asker hears where it went."""
        row = self._version(workflow_id, version)
        if row is None:
            return
        who = approver(str(row["space_id"]), self.owner)
        when = row["describe"] or self.locale.text(f"workflow_when_{row['trigger']}")
        text = self.locale.text("workflow_card").format(
            name=row["name"], version=version, when=when, steps=self.steps_in_words(json.loads(row["steps"]))
        )
        buttons = [
            (secrets.token_hex(16), f"{ACTION}on:{workflow_id}:{version}", self.locale.text("workflow_yes")),
            (secrets.token_hex(16), f"{ACTION}no:{workflow_id}:{version}", self.locale.text("workflow_no")),
        ]
        if who == asker:
            self._tell(chat_id, reply_to, text, buttons)
            return
        chat = self._chat(who)
        if chat is not None:
            self._alone(chat, text, buttons)
        self._waits(chat_id, reply_to, str(row["name"]), who)

    def back(self, workflow_id: int, asker: str, chat_id: int, reply_to: int | None) -> None:
        """The approver's card to bring back the version before the active one; WorkflowError when there is none."""
        flow = self.conn.execute("SELECT name, space_id FROM workflow WHERE id = ?", (workflow_id,)).fetchone()
        active = self.workflows.active(workflow_id)
        before = None
        if active is not None:
            before = self.conn.execute(
                "SELECT MAX(version) FROM workflow_version WHERE workflow_id = ? AND state = 'superseded' "
                "AND version < ?",
                (workflow_id, active[0]),
            ).fetchone()[0]
        if flow is None or active is None or before is None:
            raise WorkflowError("there is no earlier version to go back to")
        who = approver(str(flow["space_id"]), self.owner)
        text = self.locale.text("workflow_back_card").format(name=flow["name"], version=before)
        buttons = [(secrets.token_hex(16), f"{ACTION}back:{workflow_id}:{active[0]}",
                    self.locale.text("workflow_back_button"))]  # fmt: skip
        if who == asker:
            self._tell(chat_id, reply_to, text, buttons)
            return
        chat = self._chat(who)
        if chat is not None:
            self._alone(chat, text, buttons)
        self._waits(chat_id, reply_to, str(flow["name"]), who)

    # ---- the offer ----------------------------------------------------------------------------------------------
    def _offer(
        self, workflow_id: int, record_id: str, person: str, fills: Mapping[str, str]
    ) -> tuple[str, list[Button]]:
        """The offer's text and button, its row kept; OfferRefused when it cannot be made."""
        flow = self.conn.execute("SELECT * FROM workflow WHERE id = ?", (workflow_id,)).fetchone()
        pinned = self.workflows.active(workflow_id)
        if flow is None or flow["space_id"] not in ("shared", f"personal:{person}"):
            raise OfferRefused("no such workflow")
        if flow["trigger"] != "document" or pinned is None:
            raise OfferRefused("only a document workflow that is on is offered")
        row = self.runner.record(person, record_id)
        if row is None:
            raise OfferRefused("no such record")
        version, steps = pinned
        wanted = [name for name in fill_ins(steps) if not str(fills.get(name) or "").strip()]
        if wanted:
            raise OfferRefused(f"fill in from the file: {', '.join(wanted)}")
        kept = {name: str(fills[name]) for name in fill_ins(steps)}  # what the run applies, and nothing else
        labels: dict[int, str] = {}
        for n, step in enumerate(steps):
            if step["kind"] == "label":
                label = self.runner.filled(step["text"], row, kept)
                if label is None:
                    raise OfferRefused("the name does not fit: keep the fill-ins short")
                labels[n] = label
        try:
            with transaction(self.conn):
                self.conn.execute(
                    "INSERT INTO workflow_offer(record_id, workflow_id, version, fills, person_id, created_at, state) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'offered')",
                    (row["id"], workflow_id, version, json.dumps(kept), person, self.clock()),
                )
        except sqlite3.IntegrityError:
            raise OfferRefused("a workflow was already offered for this record") from None
        text = self.locale.text("workflow_offer").format(name=flow["name"], steps=self.steps_in_words(steps, labels))
        button = (secrets.token_hex(16), f"{ACTION}run:{row['id']}", self.locale.text("workflow_offer_button"))
        return text, [button]

    def offer(
        self, workflow_id: int, record_id: str, person: str, chat_id: int, reply_to: int | None,
        fills: Mapping[str, str] | None = None,
    ) -> None:  # fmt: skip
        """Under the model's answer to the message that brought the record: «do as last time?» with its button."""
        text, buttons = self._offer(workflow_id, record_id, person, dict(fills or {}))
        self._tell(chat_id, reply_to, text, buttons)

    def offer_alone(self, workflow_id: int, record_id: str, fills: Mapping[str, str] | None = None) -> None:
        """After a background reading: the offer goes to the member who sent the record, as a message of its own, for a
        record that came from them through Telegram within a day (design, builder check 3)."""
        row = self.conn.execute(
            "SELECT id, channel, authenticated_subject, received_at FROM evidence WHERE id = ?", (record_id,)
        ).fetchone()
        sender = None if row is None else str(row["authenticated_subject"])
        chat = None if sender is None else self._chat(sender)
        if row is None or sender is None or chat is None or row["channel"] != "telegram":
            raise OfferRefused("only a record a member sent through Telegram is offered")
        came = datetime.fromisoformat(str(row["received_at"]).replace("Z", "+00:00")).timestamp()
        if self.clock() - came > OFFER_AFTER_SECONDS:
            raise OfferRefused("the record came too long ago to offer")
        text, buttons = self._offer(workflow_id, str(row["id"]), sender, dict(fills or {}))
        self._alone(chat, text, buttons)

    # ---- presses ------------------------------------------------------------------------------------------------
    def _claim(self, button: sqlite3.Row, actions: tuple[str, ...]) -> bool:
        marks = ",".join("?" * len(actions))
        return bool(
            self.conn.execute(
                f"UPDATE button_action SET used_at = ? WHERE outbound_key = ? AND action IN ({marks}) "
                "AND used_at IS NULL",
                (str(self.clock()), button["outbound_key"], *actions),
            ).rowcount
        )

    def _say(self, chat_id: int, text: str) -> None:
        self.outbox.enqueue_text(f"workflow:said:{secrets.token_hex(8)}", chat_id, text)

    def pressed(self, button: sqlite3.Row, person: str | None) -> bool:
        """One of the workflow buttons, pressed by its own person: True when it was theirs and answered; then its
        message's spent buttons grey, this one ticked (#183)."""
        self._acted = False  # set when the press did what its button says, not "the workflow changed meanwhile"
        answered = self._pressed(button, person)
        used = self.conn.execute("SELECT used_at FROM button_action WHERE id = ?", (button["id"],)).fetchone()
        if used is not None and used[0] is not None:  # spent: greyed, ticked only when it did its thing
            key, chat = str(button["outbound_key"]), int(button["chat_id"])
            self.outbox.retire_buttons(key, chat, str(button["id"]) if answered and self._acted else None)
        return answered

    def _pressed(self, button: sqlite3.Row, person: str | None) -> bool:
        kind, _, rest = str(button["action"]).removeprefix(ACTION).partition(":")
        if person is None:
            return False
        if kind == "run":
            return self._run_pressed(button, person, rest)
        try:
            workflow_id, version = (int(part) for part in rest.split(":"))
        except ValueError:
            return False
        space = self.workflows.space_of(workflow_id)
        if space is None or person != approver(space, self.owner):
            return False
        chat_id = int(button["chat_id"])
        if kind == "back":
            if not self._claim(button, (str(button["action"]),)):
                return False
            flow = self.conn.execute("SELECT name FROM workflow WHERE id = ?", (workflow_id,)).fetchone()
            active = self.workflows.active(workflow_id)
            back = None if active is None or active[0] != version else self.workflows.rollback(workflow_id, person)
            self._acted = back is not None
            key = "workflow_changed" if back is None else "workflow_rolled_back"
            self._say(chat_id, self.locale.text(key).format(name=flow["name"], version=back))
            return True
        if kind not in ("on", "no"):
            return False
        if not self._claim(button, (f"{ACTION}on:{workflow_id}:{version}", f"{ACTION}no:{workflow_id}:{version}")):
            return False
        row = self._version(workflow_id, version)
        assert row is not None
        if not self.workflows.decide(workflow_id, version, person, kind == "on"):
            self._say(chat_id, self.locale.text("workflow_changed").format(name=row["name"], version=version))
            return True
        self._acted = True
        text = self.locale.text("workflow_approved" if kind == "on" else "workflow_rejected").format(
            name=row["name"], version=version
        )
        self._say(chat_id, text)
        asker = self._chat(str(row["proposed_by"]))
        if asker is not None and asker != chat_id:
            self._say(asker, text)
        return True

    def _run_pressed(self, button: sqlite3.Row, person: str, record_id: str) -> bool:
        offer = self.conn.execute("SELECT * FROM workflow_offer WHERE record_id = ?", (record_id,)).fetchone()
        if offer is None or offer["person_id"] != person:
            return False
        if not self._claim(button, (str(button["action"]),)):
            return False
        chat_id = int(button["chat_id"])
        workflow_id = int(offer["workflow_id"])
        pinned = self.workflows.active(workflow_id)
        claimed = self.conn.execute(
            "UPDATE workflow_offer SET state = ? WHERE record_id = ? AND state = 'offered'",
            ("run" if pinned is not None and pinned[0] == offer["version"] else "expired", record_id),
        ).rowcount
        if not claimed:
            return False
        if pinned is None or pinned[0] != offer["version"]:
            flow = self.conn.execute("SELECT name FROM workflow WHERE id = ?", (workflow_id,)).fetchone()
            self._say(chat_id, self.locale.text("workflow_changed").format(name=flow["name"], version=offer["version"]))
            return True
        self.runner.run(workflow_id, person, chat_id, record_id, json.loads(offer["fills"]))
        self._acted = True
        return True

    # ---- the loop -----------------------------------------------------------------------------------------------
    def tick(self) -> None:
        self.say_unsaid()
        self.runner.due()
        self.workflows.drop_stale()

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self.tick()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), TICK_SECONDS)
