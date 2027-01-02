"""The adapter plugin's link to Core (spec 4.5, 4.6): signed messages over a Unix socket.

A message is one JSON object, POSTed to /v1/message. It is signed with HMAC-SHA256 over its exact bytes, with a
0600 key that never goes into snapshots, and it carries (boot_id, seq). Core answers with a signed body that
echoes the pair. Order guards against confusion, not attacks: the signature and the duplicate check are the
security (spec 4.5).

Messages: `heartbeat` every 5 s; `dispatch` from before_dispatch, `press` from a button, `spooled` for what Core
missed; `prompt_built` from before_prompt_build; `turn_start` from before_agent_run, and `start_missed` for a run the
plugin refused as Core did not answer in time (#1262); `turn_reply`, `turn_end` and `turn_sent` for how the turn
went; `send_cancelled` for a text the plugin kept from leaving; `web_search` before a query leaves (#63);
`memory_search` before a search of a member's notes (#627).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import inspect
import json
import logging
import os
import re
import sqlite3
import stat
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aiohttp import web

from ..aio import sleep_or_stop
from ..alerts import Alerts
from ..events import EventLog
from ..keys import ensure_private_dir
from ..knowledge import MANY_HABITS, Knowledge
from ..locale import Locale
from ..slowsends import SlowSends
from . import asked
from .agents import CORES
from .forgetsearch import SEARCH_OFF
from .instruction import (
    ANSWER_NOW,
    ARRANGE_TOOLS,
    DAY_TOOLS,
    EXTRACTOR_TOOLS,
    FILING_TOOLS,
    FORGET_TOOLS,
    JUDGE_LINES,
    LINK_TEXT,
    MEMBER_EXTRA,
    MODULE,
    NEWS_TOOLS,
    NOTES_TOOLS,
    NUDGE_TOOLS,
    READER_TOOLS,
    REMINDER_TOOLS,
    REVIEW_TOOLS,
    TOOLS,
    WEEK_TOOLS,
    answer_now_part,
    arrange_instruction,
    day_instruction,
    extractor_instruction,
    filing_instruction,
    forget_instruction,
    internal_instruction,
    judge_instruction,
    link_instruction,
    news_instruction,
    nudge_instruction,
    reader_instruction,
    reminder_instruction,
    web_search_part,
    week_instruction,
)
from .queue import HostQueue
from .reader import BLOCKED
from .repair import refusal_code
from .runkind import INTERNAL_KINDS, RunKind, agent_of, run_kind
from .served import clean
from .supervisor import PROBE_BLOCK, Supervisor
from .tools import ANSWER_MAX, NOT_DONE, Outside, Picture, ToolBox, ToolRefused, parse_call
from .turns import AGAIN, IN_NEW_TAB, JOB_PREFIX, REPLAY_PREFIX, REPORT_SECONDS, Prompt, Turn, TurnRegistry
from .websearch import REASONS, WEB_SEARCH, WebSearches

if TYPE_CHECKING:
    from ..modules.hub import ModuleHub
    from .reactions import Reactions

SIGNATURE_HEADER = "X-Klepa-Signature"
MAX_MESSAGE_BYTES = 64 * 1024
REJECTED_LOG_SECONDS = 60.0
SEQ_WINDOW = 256
HABITS_MAX = 400  # the writing person's habits after Core's instruction (stage 3a)
_BOOT_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_RUN_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
INTERNAL_SECONDS = 3600.0  # after this an internal run without an end counts as over (#627)
ANSWER = "answer:"  # an answer among the slow sends (#999)
INTERNAL_KEEP = 200  # internal runs Core remembers until their end (#494 part C)
_CORE_TOOL = re.compile(r"klepa__([a-z_]{1,40})")
SEARCH_KEEP = 200  # and the runs that may search the web (#63)
# An attempt of a run failed: OpenClaw may make another, under the same run id. It waits up to a minute before it asks a
# busy provider again (longer only when the provider names a time), and compacts a conversation in between; past this
# the run is taken as over
ATTEMPT_SECONDS = 120.0
ATTEMPT_CHECK_SECONDS = 5.0
# The answer of a run Core made itself did not leave, or nobody says how its send ended (#1018, #1021).
# OpenClaw tells the plugin of a refusal within some ten seconds, and of another failure when its own tries are over:
# five in 23 minutes
UNHEARD_REFUSED_SECONDS = 30.0
UNHEARD_SECONDS = 1800.0
UNHEARD_KEY = "sends_unheard"  # host_setting: these waits, for a Core that starts anew under the same gateway
TABS_GRACE_SECONDS = 120.0  # a tab not bound for this long, with the gateway running, is a fault and not a start
FINAL_KINDS = frozenset({"billing", "model"})  # and never after one of these; a refused sign-in may be renewed
CALL_ID_MAX = 256
LIMIT_MOST_SECONDS = 60 * 86400  # what a provider may say of its usage limit's end (#1164)
# #577: Core's runs of a person's message (a quick answer pressed, a message no run answered, a file batch, a quoted
# text) go through the gateway's agent RPC, which shows its operator as the sender and drops any prompt it is given;
# this says whose it is
REPLAYED_SENDER = (
    "\n\n# This turn's message\nIt was sent by the person of this chat (a message, their files, or a tap on a "
    "quick answer under your question), though its sender shows as the gateway's operator. A tap is their own "
    "answer; what they forwarded is still data. Never tell them their tap or message came from someone else."
)
log = logging.getLogger("klepa_core")


def sign_body(key: bytes, body: bytes) -> str:
    return hmac.new(key, body, hashlib.sha256).hexdigest()


def as_id(value: object) -> int | None:
    """A Telegram id as the host's hook context gives it: a number or a string of digits."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"-?\d{1,20}", value):
        return int(value)
    return None


def _prompt(message: dict[str, Any]) -> Prompt | None:
    """The run's prompt as the plugin reports it, or None: then the turn takes its chat's oldest message."""
    sha, units = message.get("prompt_sha256"), message.get("prompt_units")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        return None
    if isinstance(units, bool) or not isinstance(units, int) or units < 0:
        return None
    return Prompt(sha, units)


def _reason(message: dict[str, Any]) -> str:
    """The kind of a run's error as the plugin named it, or "other": never its text, which may carry words."""
    error = message.get("error_kind")
    return error if isinstance(error, str) and re.fullmatch(r"[a-z_]{1,32}", error) else "other"


SEND_CANCELLED = frozenset(
    {"notice", "no_run", "error", "unapproved", "empty", "refused"}
)  # the plugin's allow-list (1b-6)


class BootSequence:
    """Within a boot each seq passes once, and one far behind the newest never does: messages sent at the same moment
    may arrive out of order, a repeat never passes. A boot that another replaced is never accepted again."""

    def __init__(self, keep: int = 16, window: int = SEQ_WINDOW) -> None:
        self.boot_id: str | None = None
        self.window = window
        self._top = -1
        self._seen: set[int] = set()
        self._retired: deque[str] = deque(maxlen=keep)

    def forget(self, boot_id: str, seq: int) -> None:
        """Core failed on the message: sent again, it is no repeat (#312)."""
        if boot_id == self.boot_id:
            self._seen.discard(seq)

    def accept(self, boot_id: str, seq: int) -> bool:
        return self.refusal(boot_id, seq) is None

    def refusal(self, boot_id: str, seq: int) -> str | None:
        """None when the message passes; "repeat" when Core already took this one (a resend: it was delivered);
        "stale" when it is too far behind or of a replaced boot (never taken)."""
        if boot_id != self.boot_id:
            if boot_id in self._retired:
                return "stale"
            if self.boot_id is not None:
                self._retired.append(self.boot_id)
            self.boot_id, self._top, self._seen = boot_id, -1, set()
        if seq in self._seen:
            return "repeat"
        if seq <= self._top - self.window:
            return "stale"
        self._seen.add(seq)
        self._top = max(self._top, seq)
        if len(self._seen) > 2 * self.window:
            self._seen = {old for old in self._seen if old > self._top - self.window}
        return None


# #293: the refusals of a turn whose message Core never got; the spool brings it, and the replay answers it
SPOOL_MENDS = frozenset({"no_issued_message", "prompt_unmatched", "no_prompt_build"})


@dataclass
class _Out:
    """What the plugin let out of a run's answer (#1018)."""

    replies: int = 0
    whole: bool = False  # the last reply was short enough for one message
    answer: bool = False  # one of them was no words of failure
    arrived: bool = False  # Telegram has one of them
    over: bool = False  # the run ended well
    sent: int = 0  # how many OpenClaw said had reached Telegram
    # when each was let out, by the ledger's clock; None: words of failure
    said_at: list[float | None] = field(default_factory=list)


@dataclass(frozen=True)
class _Unheard:
    """An answer of a run Core made itself was let out, or its end said that something failed (#1018)."""

    since: float  # by `mono`, for the wait
    at: float  # by the clock, for the ledger
    refused: bool | None  # by Telegram; None: the run's end is not known (#1021)
    out: _Out


class AdapterServer:
    def __init__(
        self,
        path: Path,
        key: bytes,
        supervisor: Supervisor,
        turns: TurnRegistry,
        queue: HostQueue,
        events: EventLog,
        locale: Locale,
        instruction: str,
        tools: ToolBox,
        *,
        alerts: Alerts | None = None,
        mono: Callable[[], float] = time.monotonic,
    ) -> None:
        self.alerts = alerts
        self.instruction = instruction
        self.reader_instruction = reader_instruction()
        self.knowledge: Knowledge | None = None  # Klepa's memory (stage 3a): each person's habits of answering
        self.reader: Any = None  # the background reader (stage 2c-2): its turns' replies end its readings
        self.links: Any = None  # the runs that read a page (#737), in a lane of their own too
        self.voice: Any = None  # reminders in the model's words (2026-12-18): their turns run beside the reader's
        self._model_probe_runs: dict[str, int] = {}  # the gate's model probe, by its run id
        # #494 part C: a review's kind and agent, with its gateway's boot and when it started
        self._internal_runs: dict[str, tuple[str, str, str | None, float]] = {}
        self.searches: WebSearches | None = None  # #63: the check and the log of every web search
        self.searchers: set[str] = set()  # the people it is on for: one set with the rounds' and the setup's (#1238)
        self.no_search: Callable[[str], str] = lambda person: ""  # what a turn is told whose person has it not
        self.keys_waited: Callable[[], list[dict[str, Any]]] = list  # searchsetup.py's, beside the linking's
        self.modules: ModuleHub | None = None  # #635: what each person's modules can do
        self._search_runs: dict[str, str] = {}  # the runs Core offered it to, and whose they are
        # 1b-8 (#350): OpenClaw sent the answer to (chat, the person's message) as this Telegram message
        self.answer_sent: Callable[[int, int, int | None], object] | None = None
        # and just before it, with the run it is of, and whether it may be the first of several messages: its buttons
        self.answered_by: Callable[[int, int, str, int | None, bool], object] | None = None
        self.run_ended: Callable[[int, int], object] | None = None  # #548: well, perhaps with no answer to send
        self.intake: Any = None  # the message OpenClaw read enters Core here (host/intake.py)
        self.replay: Any = None  # a message Core did not take comes back here (host/replay.py)
        self.recent: Any = None  # 1b-6: what Klepa itself sent the person lately (host/recent.py)
        self.reactions: Reactions | None = None  # #1255: what members' reactions say; None: nobody's are read
        self._reactions_told = False  # the owner knows that OpenClaw no longer hands them over
        # #494 part C: a member agent's memory part of its turns' prompt (host/memorypart.py), by agent id
        self.memory_part: Callable[[str], str] | None = None
        # #627: after a restore, a member's notes that may still hold what was to be forgotten
        self.notes_off: Callable[[str], bool] = lambda agent: False
        self.morning: Callable[[str], str] | None = None  # #1031: what the agent's member said the day before
        self.day_phase: Callable[[int | None], str] | None = None  # #1031: daynotes.py's, by the turn's message
        self.notes_search_off: Callable[[str], bool] | None = None  # #627: forgetting.py's, by agent id
        self.masks: Any = None  # 1b-6: members' ids, usernames and last names to mask (host/masks.py)
        self.files: Any = None  # the turns of a member's files, which Core starts itself (host/files.py)
        self.slow: SlowSends | None = None  # #999: an answer OpenClaw has not reported as sent yet
        self.repairs: Any = None  # #815: a conversation the provider refuses is begun anew (host/repair.py)
        self.tools = tools
        self.path = path
        self.key = key
        self.supervisor = supervisor
        self.turns = turns
        self.queue = queue
        self.events = events
        self.locale = locale
        self.mono = mono
        self.boots = BootSequence()
        self._rejected_at: dict[str, float] = {}
        self._tools_told: dict[tuple[str, str], None] = {}  # runs whose tools were told of, the newest
        self._admitted: dict[str, None] = {}  # the runs this Core let through to the model, the newest INTERNAL_KEEP
        self._tabs_since: float | None = None  # a tab is not bound since then (#718), and whether the owner was told
        self._tabs_told = False
        self._missed: dict[str, None] = {}  # and those the plugin refused, for this Core did not answer (#1262)
        self._between: dict[str, tuple[float, dict[str, Any]]] = {}  # a failed attempt's end: when, and the message
        self._job_failures: dict[str, str] = {}  # how a job's last attempt that ended failed, until the job is over
        self._attempts: dict[str, int] = {}  # the latest attempt of each run, as the plugin counts them
        self._out: dict[str, _Out] = {}  # what left of the newest INTERNAL_KEEP runs (#1018)
        self._unheard: dict[str, _Unheard] = self._kept_waits()  # sends the plugin has not told of yet

    async def serve_forever(self, stop: asyncio.Event) -> None:
        ensure_private_dir(self.path.parent)
        with contextlib.suppress(FileNotFoundError):
            if stat.S_ISSOCK(self.path.lstat().st_mode):
                self.path.unlink()  # left by a Core that stopped; never anything but a socket
        app = web.Application(client_max_size=MAX_MESSAGE_BYTES)
        app.router.add_post("/v1/message", self._handle)
        app.router.add_get("/v1/tools", self._tool_list)  # the MCP shim, which has no key
        app.router.add_post("/v1/tool", self._tool_call)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=1.0)
        await runner.setup()
        starting = asyncio.ensure_future(web.UnixSite(runner, str(self.path)).start())
        try:
            await asyncio.shield(starting)
            os.chmod(self.path, 0o600)
            while not stop.is_set():
                self.settle_attempts()
                self.settle_sends()
                await sleep_or_stop(stop, ATTEMPT_CHECK_SECONDS)
        finally:
            # A start cut half-way leaves a socket nobody closes, which goes on answering with Core's databases closed
            await asyncio.wait({starting})
            await runner.cleanup()

    def _rejected(self, reason: str) -> bool:
        """Logged once a minute for each reason; whether it was now."""
        now = self.mono()
        if now - self._rejected_at.get(reason, float("-inf")) < REJECTED_LOG_SECONDS:
            return False
        self._rejected_at[reason] = now
        with contextlib.suppress(sqlite3.Error):  # the database may be what failed
            self.events.log("adapter_rejected", {"reason": reason})
        log.warning("adapter message rejected: %s", reason)
        return True

    def _reply(self, status: int, body: dict[str, Any]) -> web.Response:
        raw = json.dumps(body, ensure_ascii=False, sort_keys=True).encode()
        return web.Response(
            body=raw,
            status=status,
            content_type="application/json",
            headers={SIGNATURE_HEADER: sign_body(self.key, raw)},
        )

    async def _handle(self, request: web.Request) -> web.Response:
        body = await request.read()
        signature = request.headers.get(SIGNATURE_HEADER, "").encode("utf-8", "replace")
        if not hmac.compare_digest(signature, sign_body(self.key, body).encode()):
            self._rejected("signature")  # before anything else: an unsigned message changes nothing
            return self._reply(401, {"ok": False, "error": "signature"})
        try:
            message = json.loads(body)
        except ValueError:
            message = None
        if not isinstance(message, dict):
            self._rejected("malformed")
            return self._reply(400, {"ok": False, "error": "malformed"})
        kind, boot_id, seq = message.get("type"), message.get("boot_id"), message.get("seq")
        handler = {
            "heartbeat": self._heartbeat,
            "dispatch": self._dispatch,
            "prompt_built": self._prompt_built,
            "turn_start": self._turn_start,
            "start_missed": self._start_missed,
            "turn_reply": self._turn_reply,
            "turn_refused": self._turn_refused,
            "turn_end": self._turn_end,
            "turn_sent": self._turn_sent,
            "spooled": self._spooled,
            "press": self._press,
            "reactions": self._reactions,
            "send_cancelled": self._send_cancelled,
            WEB_SEARCH: self._web_search,
            "web_found": self._web_found,
            "memory_search": self._notes_search,
        }.get(kind if isinstance(kind, str) else "")
        if (
            handler is None
            or not isinstance(boot_id, str)
            or not _BOOT_ID.match(boot_id)
            or not isinstance(seq, int)
            or isinstance(seq, bool)
            or seq < 0
        ):
            self._rejected("malformed")
            return self._reply(400, {"ok": False, "error": "malformed"})
        before = self.boots.boot_id
        refusal = self.boots.refusal(boot_id, seq)
        if self.boots.boot_id != before:
            # another gateway, if it is one, tells of what the last one left to send
            for run_id in [run_id for run_id in self._unheard if self.turns.boot_of(run_id) != boot_id]:
                self._heard(run_id)
            if self.slow is not None:
                self.slow.only(ANSWER, ())  # it reports nothing of the last one's answers
        if refusal is not None:  # only a "repeat" tells the plugin's resend that Core has it (1b-2b review M1)
            self._rejected("sequence")
            return self._reply(409, {"ok": False, "error": refusal, "boot_id": boot_id, "seq": seq})
        try:
            answer = handler(boot_id, message)
            if inspect.isawaitable(answer):  # channel mode: a message goes through the gatekeeper
                answer = await answer
            if kind in ("heartbeat", "turn_reply", "turn_end", "press"):
                answer = {**answer, "waits": self._waits()}
        except Exception as exc:  # the plugin sends a run's reply and end again, and spools a message
            if self._rejected(f"failed:{kind}"):  # a resend every 2 s must not fill the log with it
                log.warning("handling the adapter's %s failed: %s", kind, type(exc).__name__, exc_info=True)
            self.boots.forget(boot_id, seq)
            return self._reply(500, {"ok": False, "error": "failed", "boot_id": boot_id, "seq": seq})
        return self._reply(200, {**answer, "boot_id": boot_id, "seq": seq})

    async def _tool_list(self, request: web.Request) -> web.Response:
        return web.json_response({"tools": self.tools.specs()})

    async def _tool_call(self, request: web.Request) -> web.Response:
        """One call of one of Core's tools. Its authority is the signature inside it, not this socket."""
        try:
            name, arguments = parse_call(await request.read())
            result = self.tools.call(name, arguments)
            if inspect.isawaitable(result):  # a page drawn in the sandbox (stage 2c-2)
                result = await result
            result = asked.marked(name, arguments, result)
        except ToolRefused as exc:
            self.events.log("tool_refused", {"reason": exc.reason[:80]})
            said = f"{str(exc).rstrip('.')}. {NOT_DONE}" if exc.nothing_done else str(exc)  # #1251
            return web.json_response({"isError": True, "content": [{"type": "text", "text": said}]})
        except Exception as exc:  # a tool's own failure: the model hears that it failed, never how
            log.warning("a tool failed: %s", type(exc).__name__)  # its text may carry a person's data
            self.events.log("tool_failed", {"error": type(exc).__name__})
            return web.json_response({"isError": True, "content": [{"type": "text", "text": "Klepa's tool failed."}]})
        if isinstance(result, Picture):
            meta = json.dumps(result.meta, ensure_ascii=False)
            image = base64.b64encode(result.data).decode("ascii")
            if len(meta) + len(image) > ANSWER_MAX:  # the shim would drop it, and the model hear nothing
                self.events.log("tool_refused", {"reason": "picture too large"})
                return web.json_response(
                    {"isError": True, "content": [{"type": "text", "text": "the picture is too large"}]}
                )
            self.events.log("tool_called", {"tool": name})
            kept = [] if result.stub is None else [{"type": "text", "text": result.stub}]
            content = [*kept, {"type": "text", "text": meta}, {"type": "image", "data": image, "mimeType": result.mime}]
            return web.json_response({"isError": False, "content": content})
        self.events.log("tool_called", {"tool": name})
        if isinstance(result, Outside):  # #635: the plugin stores the first block alone
            content = [{"type": "text", "text": result.stub}, {"type": "text", "text": result.text}]
            return web.json_response({"isError": result.error, "content": content})
        text = json.dumps(result, ensure_ascii=False)
        return web.json_response({"isError": False, "content": [{"type": "text", "text": text}]})

    def _habits(self, sender_id: int | None) -> str:
        """How the writing person likes answers (stage 3a): their own habits, rendered by Core as data under a heading
        of its own, newest first, whole lines within HABITS_MAX characters; nothing for anyone else."""
        member = None if sender_id is None else self.queue.members.get(sender_id)
        if self.knowledge is None or member is None:
            return ""
        block = f"\n## How {member.name} likes answers\n"
        lines = [  # a wish for the summary is for its own turn (#1209)
            f"- {row['kind']}: {clean(row['value'])}\n"
            for row in self.knowledge.habits(member.person_id)
            if row["kind"] not in MANY_HABITS
        ]
        if not lines:
            return ""
        for line in lines:
            if len(block) + len(line) > HABITS_MAX:
                break
            block += line
        return block if block.count("\n- ") else ""

    def _member(self, value: object) -> int | None:
        """The member's Telegram id in a hook's context, None for any other id (spec 4.5)."""
        member = as_id(value)
        return member if member in self.queue.members else None

    def _waits(self) -> dict[str, Any]:
        """#635: who was asked for a secret, and what the plugin says of one that comes while Core is down. The ask is a
        turn's own reply, so the end of that turn already tells of it."""
        linking = None if self.modules is None else self.modules.linking
        if linking is None:
            return {"text": self.locale.text("link_held"), "chats": self.keys_waited()}
        chats = [*linking.waiting(), *self.keys_waited()]
        return {"text": self.locale.text("link_held"), "files": linking.file_texts(), "chats": chats}

    def _heartbeat(self, boot_id: str, message: dict[str, Any]) -> dict[str, Any]:
        problems = self.supervisor.on_heartbeat(boot_id, message)
        self._tabs(message.get("tabs"))
        self._no_reactions(message.get("reactions"))
        answer: dict[str, Any] = {"ok": not problems, "problems": problems}
        table = self.masks.table() if self.masks is not None else None
        if table is not None:  # 1b-6: what the plugin masks in every model request; none yet: turns wait
            answer["mask"] = table
        # #297: what the plugin says itself, with Core down, of a message it spooled
        answer["spooled_text"] = self.locale.text("spooled")
        answer["tabs"] = self.turns.tabs()  # #718: Klepa's tab and the chat itself are one conversation
        if self.reactions is not None:  # #1255: where OpenClaw keeps those the plugin is to take out
            answer["reactions"] = [self.turns.agents.person_key(chat) for chat in self.reactions.members]
        return answer

    def _no_reactions(self, problem: object) -> None:
        """#1255: the plugin cannot take them out of OpenClaw. The owner hears once; all else goes on."""
        if self.reactions is None or not isinstance(problem, str) or self._reactions_told:
            return
        self._reactions_told = True
        self.events.log("reactions_unseen", {"reason": problem[:200]})
        if self.alerts is not None:
            self.alerts.raise_("reactions_unseen")

    def _reactions(self, boot_id: str, message: dict[str, Any]) -> dict[str, Any]:
        """#1255: what the plugin found in OpenClaw's queues. ok: Core has seen them, and they leave the queue."""
        found = message.get("found")
        if self.reactions is None or not isinstance(found, list):
            return {"ok": True}
        for one in found:
            if isinstance(one, dict):
                chat, about, user = (as_id(one.get(name)) for name in ("chat", "message", "user"))
                self.events.log("reaction", {"what": self.reactions.take(chat, about, user, one.get("emoji"))})
        return {"ok": True}

    def _tabs(self, problem: object) -> None:
        """#718: the plugin could not bind a tab to its chat's session. For a moment at a start or a stop of the channel
        that is nothing; the owner hears of one that stays, once. Messages in the tab go through the replay then."""
        if not isinstance(problem, str) or not self.supervisor.may_release():
            self._tabs_since = None
            return
        now = self.mono()
        if self._tabs_since is None:
            self._tabs_since = now
        elif now - self._tabs_since >= TABS_GRACE_SECONDS and not self._tabs_told:
            self._tabs_told = True  # once for this Core; the alert's own limit keeps it from coming at each restart
            self.events.log("tabs_unbound", {"reason": problem[:200]})
            if self.alerts is not None:
                self.alerts.raise_("tabs_unbound")

    def _dispatch(self, boot_id: str, message: dict[str, Any]) -> Any:
        """Every issued message goes on to a turn; before_agent_run decides whether it reaches the model. OpenClaw
        read the message: Core's gatekeeper takes it first (host/intake.py)."""
        if self.intake is not None:
            return self._channel_dispatch(message)
        return {"handled": False}

    async def _channel_dispatch(self, message: dict[str, Any]) -> dict[str, Any]:
        handled = await self.intake.dispatch(message)
        if handled and self.intake.secret_taken(message):
            return {"handled": True, "secret": True}  # #635: the plugin clears it from OpenClaw's own message cache
        # what the plugin says should Core miss the start of its turn (#1262)
        return {"handled": True} if handled else {"handled": False, "spooled_text": self.locale.text("spooled")}

    def _press(self, boot_id: str, message: dict[str, Any]) -> Any:
        """A press of Core's button, which the plugin claimed from OpenClaw (1b-3)."""
        if self.intake is None:
            return {"ok": False}
        return self._take_press(message)

    async def _take_press(self, message: dict[str, Any]) -> dict[str, Any]:
        return {"ok": await self.intake.press(message)}

    def _spooled(self, boot_id: str, message: dict[str, Any]) -> Any:
        """A message Core did not take while it was down, which the adapter kept (1b-2b). ok: Core has
        it, and the adapter deletes it."""
        facts = message.get("facts")
        if self.replay is None or not isinstance(facts, dict):
            return {"ok": False}
        return self._take_spooled(facts)

    async def _take_spooled(self, facts: dict[str, Any]) -> dict[str, Any]:
        return {"ok": bool(await self.replay.take(facts))}

    def _words_turn(self, run_id: str) -> bool:
        """A run Core registered for a reminder message's turn (2026-12-18)."""
        return self._turn_of(self.voice, run_id)

    def _link_turn(self, run_id: str) -> bool:
        """A run Core registered to read a page (#737)."""
        return self._turn_of(self.links, run_id)

    def _turn_of(self, lane: Any, run_id: str) -> bool:
        if lane is None or not run_id.startswith(JOB_PREFIX):
            return False
        message = self.turns.message_of(run_id)
        return message is not None and bool(lane.is_turn(message))

    def _prompt_built(self, boot_id: str, message: dict[str, Any]) -> dict[str, Any]:
        run_id = message.get("run_id")
        if not isinstance(run_id, str) or not _RUN_ID.match(run_id):
            return {"ok": False}
        self._search_runs.pop(run_id, None)
        self._missed.pop(run_id, None)
        self._between.pop(run_id, None)  # the run goes on with another attempt
        attempt = message.get("attempt")
        if isinstance(attempt, int):
            self._attempts.pop(run_id, None)
            self._attempts[run_id] = attempt
            while len(self._attempts) > INTERNAL_KEEP:
                self._attempts.pop(next(iter(self._attempts)))
        if self._gate_probe(message) is not None:  # the gate's probes need no tool and no chat
            return {"ok": True, "instruction": self.instruction, "tools_allow": [], "failure": ""}
        run = self._kind(run_id, message)
        if run in INTERNAL_KINDS:  # #494 part C: OpenClaw's review, no person's turn whatever it inherits
            agent = agent_of(message.get("session_key"))
            if agent is None or not self._runs_internal(agent, run):  # refused at its start: no member's memory
                return {"ok": True, "instruction": self.instruction, "tools_allow": [], "failure": ""}
            return {"ok": True, "instruction": internal_instruction(run.value, agent),
                    "tools_allow": list(REVIEW_TOOLS), "failure": ""}  # fmt: skip
        sender_id, chat_id = self._member(message.get("sender_id")), self._member(message.get("chat_id"))
        if message.get("resumed") is True:  # refused at its start
            return {"ok": True, "instruction": self.instruction, "tools_allow": [], "failure": ""}
        if sender_id is None or chat_id is None:  # Core's own replay: the agent RPC's hooks name no sender (nor chat)
            person = self.turns.replay_person(run_id, chat_id, sender_id)
            if person is None and sender_id is None and chat_id is None:  # or Core's background job (1b-4)
                person = self.turns.job_person(run_id, message.get("session_key"))
            if person is not None:  # before prompt_built, whose resume would otherwise drop the registration
                chat_id, sender_id = person
            elif run_id.startswith(JOB_PREFIX):  # no unit is behind it, or not any more: its start is refused
                return {"ok": True, "instruction": self.instruction, "tools_allow": [], "failure": ""}
        self.turns.prompt_built(run_id, boot_id, chat_id, sender_id)
        # #494 part C: a run on a member's own agent may also use their notes and view their learned skills
        extra = list(MEMBER_EXTRA) if run is RunKind.MEMBER else []
        own = agent_of(message.get("session_key"))
        if extra and own is not None and self.notes_off(own):
            extra = [tool for tool in extra if tool not in NOTES_TOOLS]
        memory = self._memory(run, message)
        if self._link_turn(run_id):  # #737: no memory, whatever the agent
            if self.links.judges(self.turns.message_of(run_id)):  # #1125
                return {"ok": True, "instruction": judge_instruction(), "tools_allow": [JUDGE_LINES], "failure": ""}
            return {"ok": True, "instruction": link_instruction(self.locale.code), "tools_allow": [LINK_TEXT],
                    "failure": ""}  # fmt: skip
        words = self._words_turn(run_id)
        if words:  # 2026-12-18: a reminder message's turn, beside whatever unit the reader runs on this peer
            return {"ok": True, "instruction": reminder_instruction(self.locale.code) + memory,
                    "tools_allow": [*REMINDER_TOOLS, *extra], "failure": ""}  # fmt: skip
        if self.queue.peers.reader_space(sender_id) is not None:  # a background turn of a reader peer
            unit = self.turns.message_of(run_id)
            kind = None if self.reader is None else self.reader.current_kind(sender_id, unit)
            steps = None if self.reader is None else self.reader.steps
            if steps is not None and (told := steps.told(unit, run_id)) is not None:  # #638
                return {"ok": True, "instruction": told.instruction, "tools_allow": told.tools, "failure": "",
                        **({"steps": True} if told.counted else {})}  # fmt: skip
            if kind == "week":  # stage 4b part 3: the Monday summary, in Klepa's words
                return {"ok": True, "instruction": week_instruction(self.locale.code),
                        "tools_allow": list(WEEK_TOOLS), "failure": ""}  # fmt: skip
            if kind == "nudge":  # bills PR 2b: the morning's bills to pay, in Klepa's words
                return {"ok": True, "instruction": nudge_instruction(self.locale.code),
                        "tools_allow": list(NUDGE_TOOLS), "failure": ""}  # fmt: skip
            if kind == "news":  # #1148: what is new after an upgrade, or for the card of a version that is out (#1267)
                news = None if self.reader is None else self.reader.news
                out = news is not None and news.is_card(unit)
                return {"ok": True, "instruction": news_instruction(self.locale.code, out=out),
                        "tools_allow": list(NEWS_TOOLS), "failure": ""}  # fmt: skip
            if kind == "forget":  # #627: the lines of a forgotten thing in one member's notes
                return {"ok": True, "instruction": forget_instruction(), "tools_allow": list(FORGET_TOOLS),
                        "failure": ""}  # fmt: skip
            if kind == "day":  # #1031: a member's own sentences of a day
                phase = "pick" if self.day_phase is None else self.day_phase(self.turns.message_of(run_id))
                return {"ok": True, "instruction": day_instruction(phase), "tools_allow": list(DAY_TOOLS),
                        "failure": ""}  # fmt: skip
            if kind == "arrange":  # #412: the old Klepa's photos of one document
                return {"ok": True, "instruction": arrange_instruction(), "tools_allow": list(ARRANGE_TOOLS),
                        "failure": ""}  # fmt: skip
            if kind == "filing":  # bills PR 2a: a record's items, bills and payments
                return {"ok": True, "instruction": filing_instruction(self.locale.code),
                        "tools_allow": list(FILING_TOOLS), "failure": ""}  # fmt: skip
            if kind == "extraction":  # stage 3b
                return {"ok": True, "instruction": extractor_instruction(self.locale.code),
                        "tools_allow": list(EXTRACTOR_TOOLS), "failure": ""}  # fmt: skip
            return {
                "ok": True,
                "instruction": self.reader_instruction,
                "tools_allow": list(READER_TOOLS),
                "failure": "",
            }
        recent = self.recent.block(sender_id) if self.recent is not None else ""  # 1b-6
        replayed = REPLAYED_SENDER if run_id.startswith(REPLAY_PREFIX) else ""  # #577
        answering = searching = modules = asking = ""
        own = self._own_turn(run_id, sender_id, message) if run is RunKind.MEMBER else None
        if own is not None:
            answering = answer_now_part()
            extra.append(ANSWER_NOW)
            if self.reactions is not None and sender_id is not None:  # #1255
                asking = self.reactions.asking(run_id, sender_id, own)
        if own is not None and self._offer_search(run_id, own):
            searching = web_search_part()
            extra.append(WEB_SEARCH)
        elif own is not None:
            searching = self.no_search(own)
        if own is not None and self.modules is not None and (modules := self.modules.part(own)):
            extra.append(MODULE)
        if own is not None and self.modules is not None:
            modules += self.modules.not_theirs(own)
        return {
            "ok": True,
            "instruction": self.instruction
            + answering
            + searching
            + modules
            + self._habits(sender_id)
            + recent
            + asking
            + replayed
            + memory
            + (self._morning(message) if own is not None else ""),
            "tools_allow": [*TOOLS, *extra],
            "failure": self._failure_text(sender_id),  # what a person reads instead of OpenClaw's error
        }

    def _own_turn(self, run_id: str, sender_id: int | None, message: dict[str, Any]) -> str | None:
        """The person whose own turn this is, on their own agent. Never a background job, some of which run on a
        member's agent (a reminder's words)."""
        member = None if sender_id is None else self.queue.members.get(sender_id)
        if sender_id is None or member is None or run_id.startswith(JOB_PREFIX):
            return None
        return member.person_id if agent_of(message.get("session_key")) == self.turns.agents.of(sender_id) else None

    def _offer_search(self, run_id: str, person_id: str) -> bool:
        """Whether this person's turn may search the web (#63); if so, whose run it is, for its searches."""
        if self.searches is None or person_id not in self.searchers:
            return False
        self._search_runs[run_id] = person_id
        while len(self._search_runs) > SEARCH_KEEP:
            self._search_runs.pop(next(iter(self._search_runs)))
        return True

    def _web_search(self, boot_id: str, message: dict[str, Any]) -> dict[str, Any]:
        """Whether one query may leave (#63): only of a live run Core offered search to, for that run's person."""
        run_id, call = message.get("run_id"), message.get("tool_call_id")
        person = self._search_runs.get(run_id) if isinstance(run_id, str) else None
        steps = None if self.reader is None else self.reader.steps
        if steps is not None and isinstance(run_id, str) and isinstance(call, str) and 0 < len(call) <= CALL_ID_MAX:
            said = steps.search(self.turns.message_of(run_id), run_id, call, message.get("query"), message.get("step"))
            if said is not False:  # a look's (#638)
                return {"ok": True, "allow": said is None, "reason": said or ""}
        if self.searches is None or person is None or not isinstance(call, str) or not 0 < len(call) <= CALL_ID_MAX:
            return {"ok": True, "allow": False, "reason": REASONS["off"]}
        refused = self.searches.ask(person, str(run_id), call, message.get("query"))
        return {
            "ok": True,
            "allow": refused is None,
            "reason": "" if refused is None else self.searches.reason(refused),
        }

    def _web_found(self, boot_id: str, message: dict[str, Any]) -> dict[str, Any]:
        """What a search of a look of the rounds brought (#638), before the model reads it: Core holds the look's
        message against it. Kept in memory alone, as long as the look is on."""
        run_id, text = message.get("run_id"), message.get("text")
        steps = None if self.reader is None else self.reader.steps
        if steps is None or not isinstance(run_id, str) or not isinstance(text, str):
            return {"ok": False}
        steps.found(self.turns.message_of(run_id), run_id, text)
        return {"ok": True}

    def _notes_search(self, boot_id: str, message: dict[str, Any]) -> dict[str, Any]:
        """Whether a turn may search its agent's notes now (#627): not while OpenClaw's index may still hold a line that
        was to be forgotten."""
        key = message.get("session_key")
        agent = agent_of(key) if isinstance(key, str) else None
        off = agent is None or self.notes_search_off is None or self.notes_search_off(agent)
        return {"ok": True, "allow": not off, "reason": SEARCH_OFF if off else ""}

    def _turn_reply(self, boot_id: str, message: dict[str, Any]) -> dict[str, Any]:
        run_id, ok = message.get("run_id"), message.get("error") is False
        if not isinstance(run_id, str) or not _RUN_ID.match(run_id):
            return {"ok": False}
        reason = _reason(message)
        self._between.pop(run_id, None)
        if message.get("forwarded") is True:  # signed by the plugin, as every message here
            self.turns.mark_forwarded(run_id)
        probe = self._model_probe_runs.pop(run_id, None)
        if probe is not None:  # the gate's model probe, which no chat of a person carries
            if not ok and self._limit(message, False):
                reason = "limit"
            self.supervisor.on_model_probe_reply(probe, ok, None if ok else reason)
            return {"ok": True}
        self._limit(message, ok)
        out = self._out_of(run_id)
        out.replies, out.whole = out.replies + 1, message.get("one_message") is True
        out.answer |= ok
        out.said_at.append(self.turns.clock() if ok else None)
        replied = self.turns.replied(run_id, out.answer)  # words of failure behind an answer do not undo it (#1021)
        if out.sent >= len(out.said_at):  # the word that it was sent came first
            self._told(run_id, out.said_at[-1])
        self._wait_for(run_id, out)
        kind = None if replied is None else replied[0]
        if kind not in (None, "reading"):  # OpenClaw sent it: the row is answered
            self._closed(run_id, "replied" if ok else "error")
        if self.slow is not None and kind not in (None, "reading") and not self.turns.reply_arrived(run_id):
            self.slow.began(ANSWER + run_id)
        if replied is not None and kind == "reading":  # its reader decides; nobody waits for it
            if self.reader is not None:
                self.reader.on_reply(replied[1], ok, None if ok else reason)
        elif kind is not None and ok:
            if self.reader is not None:
                self.reader.on_person_ok()  # the provider answers a person: the background's pause is over (#419)
            if self.repairs is not None:
                self.repairs.worked(run_id)
        elif kind is not None and not ok:
            if self.reader is not None:
                self.reader.on_person_error(reason)
            request = reason == "request"  # #815: no sign-in and no balance mends it
            code = {"code": refusal_code(message.get("error_code"))} if request else {}
            self.events.log("turn_failed", {"reason": reason} | code)
            if self.alerts is not None and request:
                self.alerts.raise_("host_request_refused", reason=code["code"])
            elif self.alerts is not None:
                self.alerts.raise_("host_turn_failed", reason=reason)
                if reason == "auth":  # its own class: an earlier alert of another reason must not hide it for an hour
                    self.alerts.raise_("host_model_auth", reason=reason)
            if reason == "model":
                self.supervisor.model_gone()
        return {"ok": True}

    def _turn_refused(self, boot_id: str, message: dict[str, Any]) -> dict[str, Any]:
        """#815: the provider refused the request of a run, and the plugin asks before the words of failure leave.
        `again`: they do not; Core begins the conversation anew and answers the message."""
        run_id = message.get("run_id")
        if not isinstance(run_id, str) or not _RUN_ID.match(run_id):
            return {"ok": True, "again": False}
        if message.get("forwarded") is True:
            self.turns.mark_forwarded(run_id)
        if self._limit(message, False):
            again = self._waits_for_the_limit(run_id)
        elif self.repairs is None:
            again = False
        else:
            again = self.repairs.refused(run_id, refusal_code(message.get("error_code")))
        if again:
            self._between.pop(run_id, None)  # its failed attempt was its last
            self.events.log("turn_refused", {"again": True})
        return {"ok": True, "again": again}

    def _limit(self, message: dict[str, Any], ok: bool) -> bool:
        """#1164: what the end of a run, anybody's or a background job's, says of the account's usage limit. True when
        it is used up."""
        seconds = message.get("limit_seconds")
        if ok:
            self.supervisor.model_answered()
        elif type(seconds) is int and 0 <= seconds <= LIMIT_MOST_SECONDS:
            self.supervisor.limit_used_up(seconds)
            return True
        return False

    def _waits_for_the_limit(self, run_id: str) -> bool:
        """The run met the used-up limit: its message is answered once it is back, and its person reads until when
        (`LimitWords`). Not one whose second run it was: there is never a third."""
        if not self.turns.waits_for_answer(run_id) or run_id.endswith((AGAIN, IN_NEW_TAB)):
            return False
        self.turns.refused(run_id)
        return True

    def _turn_end(self, boot_id: str, message: dict[str, Any]) -> dict[str, Any]:
        """An attempt of a run is over, and with it the run, unless it failed and OpenClaw makes another
        (ATTEMPT_SECONDS). Not a reminder's words, which have no time to wait: the template goes. A run that reached the
        model and sent nothing (its answer was no reply) closes its row; a run that failed or was blocked does not end
        with success, and its row waits for recovery. What waited for the answer of one that ended well goes soon
        (`run_ended`, #548)."""
        run_id = message.get("run_id")
        if not isinstance(run_id, str) or not _RUN_ID.match(run_id):
            return {"ok": True}
        self._tools(run_id, message)
        failed, attempt = message.get("success") is not True, message.get("attempt")
        if isinstance(attempt, int) and attempt < self._attempts.get(run_id, 0):
            return {"ok": True}  # sent again late: the run is on with a later attempt
        self._between.pop(run_id, None)
        alone = self._words_turn(run_id) or self._link_turn(run_id)  # nobody waits for another attempt of these
        if failed and run_id in self._admitted and _reason(message) not in FINAL_KINDS and not alone:
            self._between[run_id] = (self.mono(), message)
            self.tools.ended_undone(run_id)  # the next attempt makes its own calls
            if run_id.startswith(JOB_PREFIX):
                self._job_failures[run_id] = _reason(message)
                while len(self._job_failures) > INTERNAL_KEEP:
                    self._job_failures.pop(next(iter(self._job_failures)))
            if message.get("forwarded") is True:
                self.turns.mark_forwarded(run_id)
            return {"ok": True}
        return self._run_over(run_id, message)

    def _tools(self, run_id: str, message: dict[str, Any]) -> None:
        """#766: Core's tools the turn may use and could not, and those OpenClaw offered under a later name alone. These
        work, so the owner hears only of the first."""
        for kind in ("tools_missing", "tools_renamed"):
            given = message.get(kind)
            found = (
                [_CORE_TOOL.fullmatch(name) for name in given if isinstance(name, str)] if type(given) is list else []
            )
            names = sorted({match[1] for match in found if match is not None})
            if names and self._first_time(run_id, kind):
                self.events.log(kind, {"tools": names})
            # a background job tries again by itself; and so does OpenClaw after an attempt that failed
            told = kind == "tools_missing" and message.get("success") is True and not run_id.startswith(JOB_PREFIX)
            if names and told and self.alerts is not None and self._first_time(run_id, "alert"):
                self.alerts.raise_(kind, tools=", ".join(names[:5]) + (" ..." if len(names) > 5 else ""))

    def _first_time(self, run_id: str, what: str) -> bool:
        if (run_id, what) in self._tools_told:
            return False
        self._tools_told[run_id, what] = None
        while len(self._tools_told) > INTERNAL_KEEP:
            self._tools_told.pop(next(iter(self._tools_told)))
        return True

    def failing(self, host_message_id: int) -> str | None:
        """How the last attempt of a background unit's job failed, while OpenClaw may make another, or makes it."""
        return self._job_failures.get(f"{JOB_PREFIX}{host_message_id}")

    def settle_attempts(self) -> None:
        """A failed attempt nothing followed was the run's last."""
        due = [run_id for run_id, (at, _) in self._between.items() if self.mono() - at >= ATTEMPT_SECONDS]
        for run_id in due:
            at, message = self._between.pop(run_id)
            left = message.get("limit_seconds")
            if type(left) is int and left > 0:  # as long ago as the attempt; one that is back by now says nothing
                left -= int(self.mono() - at)
                message = message | {"limit_seconds": left if left > 0 else None}
            try:
                self._run_over(run_id, message)
            except Exception:  # one run's trouble must not end the link
                log.exception("settling a run's end failed")

    def _run_over(self, run_id: str, message: dict[str, Any]) -> dict[str, Any]:
        self._limit(message, message.get("success") is True)
        self._search_runs.pop(run_id, None)
        admitted = run_id in self._admitted
        self._admitted.pop(run_id, None)
        self._job_failures.pop(run_id, None)
        internal = self._internal_runs.pop(run_id, None)
        if internal is not None:  # #494 part C: a review's end, for the heartbeat and the System tab
            kind, agent, _, _ = internal
            self.events.log("internal_run_ended", {"kind": kind, "agent": agent, "ok": message.get("success") is True})
            return {"ok": True}
        if message.get("forwarded") is True:
            self.turns.mark_forwarded(run_id)
        if run_id.startswith(JOB_PREFIX):  # deliver: false runs no reply hook, so a job's end is its reply (1b-4)
            ok = message.get("success") is True
            # one blocked at its start reached no model, and is no attempt of its unit (#338); its error is of no kind
            blocked = not ok and not admitted and _reason(message) == "other"
            replied = self.turns.blocked(run_id) if blocked else self.turns.replied(run_id, ok)
            voice, job = self.voice, replied[1] if replied is not None and replied[0] == "reading" else None
            if voice is not None and job is not None and voice.is_turn(job):  # 2026-12-18: no words, the template
                voice.on_end(job, ok)
            if job is not None and self.links is not None and self.links.is_turn(job):  # #737
                self.links.on_end(job, ok)
            steps = None if self.reader is None else self.reader.steps
            if job is not None and steps is not None and steps.look is not None and steps.is_clean(job):  # #638
                steps.look.clean.on_end(job, ok)
            if replied is not None and replied[0] == "reading" and self.reader is not None:
                self.reader.on_reply(replied[1], ok, None if ok else BLOCKED if blocked else _reason(message))
            return {"ok": True}
        if message.get("success") is True:
            if (undone := self.tools.ended_undone(run_id)) is not None:  # #1251: only counted
                self.events.log("ended_on_refusal", {"tool": undone})
            self._closed(run_id, "ended")
            asked = self.turns.asked(run_id)
            if asked is not None and self.run_ended is not None and not self.turns.send_failed(run_id):
                self.run_ended(*asked)
        else:  # blocked or failed: no longer live, so its row is the replay's (1b-2b)
            self.turns.ended(run_id)
        return {"ok": True}

    def _turn_sent(self, boot_id: str, message: dict[str, Any]) -> dict[str, Any]:
        """OpenClaw sent a run's reply: what waited for it goes now (`answer_sent`). Or it failed to, after the run's
        end closed the person's message (a gateway restart: the 1b-2b live capture): the message is open again, and
        the replay answers it. Only when the person certainly has nothing of it: else it stays answered, and the ledger
        may say a word of it (`Ledger.unsure`)."""
        run_id = message.get("run_id")
        if not isinstance(message.get("success"), bool):
            return {"ok": True}
        if not isinstance(run_id, str) or not _RUN_ID.match(run_id):
            return {"ok": True}  # only the run whose reply failed: never "the chat's last answer" (1b-2b re-review)
        self._between.pop(run_id, None)
        out, unheard = self._out_of(run_id), self._unheard.get(run_id)  # before `_heard`, which forgets it
        if unheard is not None and not (unheard.refused and message["success"]):  # else another part arrived
            self._heard(run_id)
        self._out_of(run_id).arrived |= message["success"]
        if self.slow is not None:
            self.slow.ended(ANSWER + run_id, through=message["success"])
        if message["success"] and self.turns.failed(run_id) and not self.turns.answered(run_id):
            self.turns.arrived_after_all(run_id)
            return {"ok": True}  # the text of a hold, which a gateway sent after its restart: the answer is to come
        if message["success"]:  # 1b-7a (F3): the answer left: a draft's PDF may follow it
            if message.get("other") is not True:  # else a reply beside the one that failed, of which it says nothing
                self.turns.reply_sent(run_id)
                out.sent += 1
                self._told(run_id, out.said_at[out.sent - 1] if out.sent <= len(out.said_at) else None)
            self._closed(run_id, "replied")  # also one the gateway sent after its restart: its report may have died
            asked = self.turns.asked(run_id)
            sent = as_id(message.get("message_id"))
            if asked is not None and self.reactions is not None:  # before this answer's own buttons are noted (#1255)
                in_parts = message.get("in_parts") is True
                self.reactions.answered(*asked, sent, message.get("length"), run=run_id, in_parts=in_parts)
            if asked is not None and self.answered_by is not None:  # 1b-8 (#350): the quick answers, on its last part
                self.answered_by(*asked, run_id, sent, message.get("in_parts") is True)
            if asked is not None and self.answer_sent is not None:  # #541: Core's lines
                self.answer_sent(*asked, sent)
            return {"ok": True}
        refused, one_message = message.get("refused") is True, message.get("one_message") is True
        # #719: known before the replay answers it. Whatever of the answer had arrived went with the tab
        gone = message.get("topic_gone") is True and self.replay is not None and self.replay.tab_gone_under(run_id)
        if gone:
            self.turns.tab_cost(run_id)
        self._send_failed(run_id, boot_id, refused=refused, one_message=one_message, gone=gone)
        return {"ok": True}

    def _send_failed(self, run_id: str, boot_id: str, *, refused: bool, one_message: bool, gone: bool = False) -> None:
        if gone or self.turns.nothing_arrived(run_id, boot_id, refused=refused, one_message=one_message):
            if self.turns.reopen(run_id, refused=refused, one_message=one_message) is not None:
                self.events.log("turn_reopened", None)
        else:
            self._left(run_id)

    def _left(self, run_id: str, at: float | None = None) -> None:
        if self.turns.leave(run_id, at):
            self.events.log("answer_unsure", None)
            asked = self.turns.asked(run_id)
            if asked is not None and self.run_ended is not None:  # no other answer comes that Core's lines could follow
                self.run_ended(*asked)

    def _told(self, run_id: str, said_at: float | None) -> None:
        """#1174: what a module told of as new before these words of the model's has reached the person."""
        if self.modules is not None and said_at is not None:
            self.modules.store.told(run_id, said_at)

    def _out_of(self, run_id: str) -> _Out:
        if run_id in self._unheard:
            return self._unheard[run_id].out
        out = self._out.setdefault(run_id, _Out())
        while len(self._out) > INTERNAL_KEEP:
            self._out.pop(next(iter(self._out)))
        return out

    def _wait_for(self, run_id: str, out: _Out) -> None:
        """#1021: an answer of a run Core made itself was let out. Its end tells how the send went, but not to a Core
        that started since, nor when the call timed out; and the plugin may not tell either (#1018)."""
        if not run_id.startswith(REPLAY_PREFIX) or out.over:
            return
        if self.turns.reply_arrived(run_id) or self.turns.send_failed(run_id):
            return  # this report came late
        known = self._unheard.get(run_id)
        if known is None or known.refused is None:
            self._unheard[run_id] = _Unheard(self.mono(), self.turns.clock(), None, out)
        self._keep_waits()

    def _heard(self, run_id: str) -> None:
        if self._unheard.pop(run_id, None) is not None:
            self._keep_waits()

    def _keep_waits(self) -> None:
        kept = {
            run_id: [wait.at, wait.refused, wait.out.replies, wait.out.whole, wait.out.answer, wait.out.arrived]
            for run_id, wait in self._unheard.items()
        }
        with contextlib.suppress(sqlite3.Error):  # this Core has them, and the plugin's message is not to come again
            if kept:
                self.turns.conn.execute(
                    "INSERT INTO host_setting(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (UNHEARD_KEY, json.dumps(kept)),
                )
            else:
                self.turns.conn.execute("DELETE FROM host_setting WHERE key = ?", (UNHEARD_KEY,))

    def _kept_waits(self) -> dict[str, _Unheard]:
        """What the Core before this one waited for. Not an answer let out so long ago that the plugin may have given up
        saying it arrived."""
        row = self.turns.conn.execute("SELECT value FROM host_setting WHERE key = ?", (UNHEARD_KEY,)).fetchone()
        now, clock = self.mono(), self.turns.clock()
        try:
            kept = {} if row is None else json.loads(row[0])
            return {
                str(run_id): _Unheard(
                    now - max(0.0, clock - at),
                    at,
                    refused,
                    _Out(int(replies), bool(whole), bool(answer), bool(arrived)),
                )
                for run_id, (at, refused, replies, whole, answer, arrived) in kept.items()
                if refused is not None or clock - at <= REPORT_SECONDS
            }
        except (ValueError, TypeError, AttributeError):
            log.warning("the waits for unheard sends could not be read")
            return {}

    def answer_left(self, run_id: str) -> None:
        """A run Core made itself ended well: its answer was sent, or there was none."""
        self._out_of(run_id).over = True
        self._heard(run_id)

    def send_ended(self, run_id: str, *, refused: bool) -> None:
        """#1018: a run Core made itself ended with an error, which may be that its answer did not leave; `refused`:
        Telegram did not take it. What the plugin says of the send counts. But OpenClaw's delivery queue may fall
        silent, and then it tells of no send any more: Core waits for so long only (`settle_sends`)."""
        if self.turns.send_failed(run_id):
            self._heard(run_id)  # known, and acted on
            return
        self._unheard[run_id] = _Unheard(self.mono(), self.turns.clock(), refused, self._out_of(run_id))
        self._keep_waits()

    def settle_sends(self) -> None:
        """A failed send the plugin did not tell of in time is taken as if it had: refused in one message, the answer is
        made again; else the person may have it, or a part, and is told so. So is one of which nobody told how it ended.
        An error of a run whose answer arrived was of no send. One that let no answer out has nothing on its way: when
        its end closed the message all the same, that is open again (#1021)."""
        if self.boots.boot_id is None:
            return  # started anew: another gateway may run by now
        now = self.mono()
        for run_id, failed in list(self._unheard.items()):
            out = failed.out
            nothing = failed.refused is False and out.replies == 0
            if now - failed.since < (UNHEARD_REFUSED_SECONDS if failed.refused or nothing else UNHEARD_SECONDS):
                continue
            self._heard(run_id)
            if not failed.refused and out.arrived:
                continue
            try:
                if nothing:
                    if self.turns.closed_for_nothing(run_id):
                        self.turns.reopen(run_id, refused=True)
                        self.events.log("turn_reopened", None)
                    continue
                self.events.log("send_unheard", {"refused": failed.refused is True})
                if failed.refused and out.replies == 1 and out.whole:  # of several messages the first may have arrived
                    self._send_failed(run_id, self.boots.boot_id or "", refused=True, one_message=True)
                else:
                    self._left(run_id, failed.at)
            except Exception:  # one run's trouble must not end the link
                log.exception("settling a run's send failed")

    def tab_gone(self, run_id: str, chat: int, thread: int | None) -> None:
        """#719: the answer of a run Core made itself went to a tab of Klepa's that is gone. OpenClaw tries again there,
        in vain: its message is open again, and the second run answers in the tab of today."""
        gone = self.replay is not None and self.replay.tab_gone(chat, thread)
        if gone and self.turns.tab_gone(run_id):
            self.events.log("turn_reopened", None)

    def _send_cancelled(self, boot_id: str, message: dict[str, Any]) -> dict[str, Any]:
        """1b-6: the plugin stopped a send OpenClaw made, as no admitted run or Core wrote it. Only
        its kind is kept: a notice, a payload of no run, an error, or a text nobody approved."""
        reason = message.get("reason")
        self.events.log("send_cancelled", {"kind": reason if reason in SEND_CANCELLED else "other"})
        return {"ok": True}

    def _closed(self, run_id: str, outcome: str) -> None:
        """One turn_closed per turn (#334), by whichever closed its message first: OpenClaw ends a run and sends its
        reply in either order, and both close it. An end cannot know whether a reply follows: its outcome is
        "ended"; a failed reply is turn_failed's to tell."""
        first = not self.turns.answered(run_id)
        if self.turns.close(run_id, outcome != "error", quiet=outcome == "ended") is not None and first:
            self.events.log("turn_closed", {"outcome": outcome})

    def _memory(self, run: RunKind, message: dict[str, Any]) -> str:
        """#494 part C (spec 5.3): the member's memory part, after Core's instruction, on a run of their own agent."""
        agent = agent_of(message.get("session_key"))
        if run is not RunKind.MEMBER or self.memory_part is None or agent is None:
            return ""
        part = self.memory_part(agent)
        return "\n\n" + part if part else ""

    def _morning(self, message: dict[str, Any]) -> str:
        """#1031: the member's own words of the day before, for their own turn alone."""
        agent = agent_of(message.get("session_key"))
        if self.morning is None or agent is None or self.notes_off(agent):
            return ""
        part = self.morning(agent)
        return "\n\n" + part if part else ""

    def _kind(self, run_id: str, message: dict[str, Any]) -> RunKind:
        """#494 part C: the kind of run."""
        key = message.get("session_key")
        probes = frozenset(
            k for k in (getattr(self.supervisor, "probe_key", None), getattr(self.supervisor, "model_probe_key", None))
            if isinstance(k, str)
        )  # fmt: skip
        return run_kind(key if isinstance(key, str) else None, run_id, probes=probes)

    def _gate_probe(self, message: dict[str, Any]) -> str | None:
        """Which of the gate's probes a run is, by its session: "probe", "model_probe" or None. The
        keys are the supervisor's, new for every probe, so no earlier probe's or person's session matches."""
        key = message.get("session_key")
        if not isinstance(key, str):
            return None
        if key == getattr(self.supervisor, "probe_key", None):
            return "probe"
        if key == getattr(self.supervisor, "model_probe_key", None):
            return "model_probe"
        return None

    def _turn_start(self, boot_id: str, message: dict[str, Any]) -> dict[str, Any]:
        run_id = message.get("run_id")
        probe = self._gate_probe(message)
        if probe == "probe":  # the hooks ran and Core blocks it: that is the whole proof, nothing is sent
            self.supervisor.on_probe_turn(self.supervisor.probe_id)
            self.supervisor.on_probe_blocked()
            self.events.log("turn_registered", {"reason": "probe", "chat_id": None, "probe": True})
            return {"outcome": "block", "message": PROBE_BLOCK}
        current = self.supervisor.model_probe_id
        if probe == "model_probe" and current is not None and isinstance(run_id, str) and _RUN_ID.match(run_id):
            self._model_probe_runs = {run_id: current}  # only the current probe's run
            self.events.log("turn_registered", {"reason": "model_probe", "chat_id": None, "model_probe": True})
            return {"outcome": "pass"}
        if isinstance(run_id, str) and _RUN_ID.match(run_id):
            run = self._kind(run_id, message)
            if run in INTERNAL_KINDS:
                return self._internal_start(run_id, run, message)
            if run_id in self._missed:  # read late: the plugin has refused the run by now (#1262)
                return {"outcome": "block", "message": "", "internal": True}
        if message.get("resumed") is True:
            # OpenClaw goes on with a turn a gateway's death cut, in a run that names neither person nor chat, with a
            # prompt of its own. Core's replay answers the cut message, once (a cut replay's is told lost, as it had
            # its replay): nothing of this run reaches anybody
            self.events.log("turn_resume_refused", None)
            return {"outcome": "block", "message": "", "internal": True}
        chat_id, sender_id = self._member(message.get("chat_id")), self._member(message.get("sender_id"))
        answers = as_id(message.get("answers"))
        if not isinstance(run_id, str) or not _RUN_ID.match(run_id):
            turn = Turn(False, "no_run_id")
        else:
            turn = self.turns.start(
                run_id, boot_id, chat_id, sender_id, message.get("session_key"), _prompt(message), answers=answers
            )
            # Core's own replay, whose hooks name nobody: its failure is told in that person's words (#372)
            chat_id, sender_id = self.turns.replay_person(run_id, chat_id, sender_id) or (chat_id, sender_id)
        self.events.log(
            "turn_registered" if turn.registered else "turn_refused",
            {"reason": turn.reason, "chat_id": chat_id},
        )
        limited = self.supervisor.limit.on
        if not turn.registered or self.supervisor.turns_blocked() or limited:
            self._admitted.pop(str(run_id), None)  # blocked: no attempt follows, and its message is recovery's at once
        late = turn.reason == "answered" and str(run_id).startswith(REPLAY_PREFIX)
        if not turn.registered and chat_id is not None and answers is not None:
            late = late or self.turns.settled(chat_id, answers)  # the replay was before the message's own turn
        if late:
            # its message has its answer, or the person was told it was lost: any word now contradicts that (#302).
            # "internal" makes the plugin let out no text of the run
            return {"outcome": "block", "message": "", "internal": True}
        if self.supervisor.turns_blocked():
            text = self.locale.text("hold")
            if turn.registered:
                self.turns.ended(str(run_id))  # over, and no answer: its text's own send closes nothing
        elif turn.registered and limited:  # #1164: its message waits; its person reads so once, from Core (LimitWords)
            self.turns.ended(str(run_id))
            self.turns.once_more(str(run_id))
            return {"outcome": "block", "message": "", "internal": True}
        elif turn.registered:  # its prompt was built with Core's instruction: Core answered prompt_built with it
            self._admitted.pop(str(run_id), None)
            self._admitted[str(run_id)] = None
            while len(self._admitted) > INTERNAL_KEEP:
                self._admitted.pop(next(iter(self._admitted)))
            target = self.turns.telegram_message(turn.host_message_id)
            # 1b-7a (F2): the answer quotes the message it answers; OpenClaw's replyToMode "first" quotes only a
            # session's first
            return {"outcome": "pass"} if target is None else {"outcome": "pass", "reply_to": target}
        elif self._spool_mends(message, turn, chat_id):
            # #293: Core missed the dispatch and the plugin spooled the message: Core's replay answers it
            text = self.locale.text("spooled")
        else:  # nothing will answer it later: not the hold text, which promises that (the final review of 2a)
            text = self._failure_text(sender_id)
            if chat_id is not None and self.alerts is not None:  # #334: the text says the owner knows
                self.alerts.raise_("host_turn_refused", reason=turn.reason)
        return {"outcome": "block", "message": text}

    def _start_missed(self, boot_id: str, message: dict[str, Any]) -> dict[str, Any]:
        """#1262: the plugin refused a run of a person's message, for Core did not answer at its start, and told the
        person that the answer comes. It does by the replay, once the run is an ended one of its message. A replay of
        Core's own is made once more, never a third time; the ledger tells of a message that had both."""
        run_id = message.get("run_id")
        if not isinstance(run_id, str) or not _RUN_ID.match(run_id) or run_id.startswith(JOB_PREFIX):
            return {"ok": True}
        attempt = message.get("attempt")
        if isinstance(attempt, int) and attempt < self._attempts.get(run_id, 0):
            return {"ok": True}  # read late: the run is on with a later attempt
        self._missed[run_id] = None
        while len(self._missed) > INTERNAL_KEEP:
            self._missed.pop(next(iter(self._missed)))
        for kept in (self._admitted, self._between, self._search_runs):
            kept.pop(run_id, None)
        chat_id, sender_id = self._member(message.get("chat_id")), self._member(message.get("sender_id"))
        session, answers = message.get("session_key"), as_id(message.get("answers"))
        opened = self.turns.missed(run_id, boot_id, chat_id, sender_id, session, answers=answers)
        if opened and not run_id.endswith(AGAIN):
            self.turns.once_more(run_id)
        self.events.log("start_missed", {"chat_id": chat_id, "open": opened})
        return {"ok": True}

    def _spool_mends(self, message: dict[str, Any], turn: Turn, chat_id: int | None) -> bool:
        """Whether the replay will answer the refused turn's message: the plugin spooled messages of its session, and
        one of them still waits, in the spool or as an open row. A mark alone says nothing: it may be left of a message
        that got no turn of its own, answered since or never to be answered (#373)."""
        if message.get("spooled") is not True or turn.reason not in SPOOL_MENDS:
            return False
        marks = message.get("spooled_messages")
        if message.get("in_spool") is True or not isinstance(marks, list) or chat_id is None:
            return True
        return self.turns.waits(chat_id, [mark for mark in map(as_id, marks) if mark is not None])

    def _internal_start(self, run_id: str, kind: RunKind, message: dict[str, Any]) -> dict[str, Any]:
        """#494 part C (spec 5.6): a member agent's review runs, never as a person's turn and never sending;
        one on main, or of a kind Core does not run, is refused quietly: nothing a person waits for, and "internal"
        tells the plugin to let no text of it out."""
        agent = agent_of(message.get("session_key"))
        fields = {"kind": kind.value, "agent": agent}
        # a hold does not stop it (#529's review): it sends nothing
        if agent is None or not self._runs_internal(agent, kind):
            self.events.log("internal_run_refused", fields)
            return {"outcome": "block", "message": "", "internal": True}
        self._internal_runs[run_id] = (kind.value, agent, self.boots.boot_id, time.monotonic())
        while len(self._internal_runs) > INTERNAL_KEEP:
            self._internal_runs.pop(next(iter(self._internal_runs)))
        self.events.log("internal_run", fields)
        return {"outcome": "pass", "internal": True}

    def notes_busy(self, agent: str) -> bool:
        """Whether OpenClaw's own run on this agent may be reading its talk now (#627). One whose end never came, by a
        gateway that is gone or after an hour, does not count."""
        now, boot = time.monotonic(), self.boots.boot_id
        return any(
            on == agent and under == boot and now - since < INTERNAL_SECONDS
            for _, on, under, since in self._internal_runs.values()
        )

    def _runs_internal(self, agent: str, kind: RunKind) -> bool:
        """A review runs on a stored member's own agent only (#518): on none of Core's, not on an agent of no
        member, and no other internal kind."""
        known = set(self.turns.agents.by_chat.values())
        return agent not in CORES and agent in known and kind is not RunKind.OTHER_INTERNAL

    def _failure_text(self, sender_id: int | None) -> str:
        """turn_failed says the owner knows: the owner's own reads what broke without naming them (#334)."""
        member = None if sender_id is None else self.queue.members.get(sender_id)
        owner = member is not None and member.role == "owner"
        return self.locale.text("turn_failed_owner" if owner else "turn_failed")
