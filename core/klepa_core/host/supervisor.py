"""Supervision of the host gateway (spec 4.6, D26, D20).

States:
- STARTING: the gateway runs, but gets no messages and sends nothing until it passes the start gate (the spec's
  "start" paragraph): a full heartbeat within 30 s, the gateway ready, and the live probe. Its turns register, so
  an answer the host repeats after a restart waits and then goes out once;
- RUNNING: the host gets messages while the heartbeat is at most 15 s old, and its sends leave on the same
  condition. A short pause delays answers without an alarm;
- HOLD: after three minutes without a heartbeat, or the owner's Pause. No new messages for the host, its sends
  are held, turns are blocked, and people get a fixed reply;
- STOPPED: a failed check that HOLD does not cure. For people it looks like HOLD.

RUNNING belongs to one boot of the gateway: a new boot_id passes the gate again. `mono` stops while the Mac
sleeps, so a sleep never looks like a silent adapter.

A usage limit of the account's that is used up is no state (host/limits.py): the gateway is RUNNING and sends, and only
people's turns wait (`answers`).
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import sqlite3
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from ..aio import sleep_or_stop, until_stopped
from ..alerts import Alerts
from ..db import transaction
from ..events import EventLog
from ..signing import canonical_json
from .agents import MAIN
from .ledger import after_pause
from .limits import Limit, LimitWords, left
from .queue import HostQueue

log = logging.getLogger(__name__)

REQUIRED_HOOKS = frozenset(
    {
        "before_dispatch",
        "before_prompt_build",
        "before_agent_run",
        "before_tool_call",
        "reply_payload_sending",
        "message_sending",  # OpenClaw's own notices after a restart never reach the person
    }
)
# What OpenClaw read and how each run ended reach Core through these as well; and since #494 part C
# what OpenClaw stores (a person's message, Core's tool results) is masked by the last two.
CHANNEL_HOOKS = frozenset(
    {"message_received", "llm_input", "agent_end", "message_sent", "before_message_write", "tool_result_persist"}
)
# The plugin lists this once OpenClaw took its press handler for klepa: buttons (1b-3)
PRESS_REGISTRATION = "interactive:klepa"
STRIP_REGISTRATION = "transforms:files"  # 1b-5: no raw file content reaches the model
RENDER_REGISTRATION = "render:telegram"  # 1b-7a: OpenClaw's renderer checks every reply's defused text
# What the adapter returns for the probe's turn, and what the host must then write to the probe's chat: the
# host's "Your message could not be sent: …" (spike report, point 15) proves the turn was blocked.
PROBE_BLOCK = "Klepa start probe: this turn is blocked on purpose."
# spec 7.1: the model stays under the proxy. A CLI runtime leaves it; openai/<id> on OpenClaw's own runtime does not.
FORBIDDEN_MODEL_PREFIXES = ("claude-cli/", "openai-codex/", "codex")
RESTARTS_AFTER_EXIT = 3  # a gateway that exits this often within the window is stopped, not started again
RESTART_WINDOW_SECONDS = 600.0
CRASHES_SECONDS = 3600.0  # a second crash within this of the first is told; and that it is over, once it was up as long
CRASHES_TOLD_SECONDS = 6 * 3600.0  # and not again for this long, unless it had stayed up in between
CRASHES = "exited_repeatedly"
NOT_UP = ("startupz", "no_heartbeat")  # the start's time was over before the gateway was up
PAUSED_STEADY_SECONDS = 30.0  # about what the gate takes: a paused gateway that beats this long is well (#842)
PAUSED_LOOK_SECONDS = 10.0
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_GATE_STEP_SECONDS = 0.05


class GatewayState(StrEnum):
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    HOLD = "HOLD"
    STOPPED = "STOPPED"


@dataclass(frozen=True)
class Expectations:
    """What a full heartbeat carries (spec 4.2). Plan 1c-2 adds the plugin hash, the reference policy, the model
    and the runtime; until then a heartbeat must still be well formed and name every required hook."""

    hooks: frozenset[str] = REQUIRED_HOOKS
    plugin_sha256: str | None = None
    policy: Mapping[str, Any] = field(default_factory=dict)
    model: str | None = None
    runtime: str | None = None
    version: str | None = None  # the OpenClaw release the adapter was proven with (spec 14.1)


PROBE_AGAIN_MOST = 12.0  # a gateway that recovers is to be found soon


@dataclass(frozen=True)
class HostTiming:
    # a full heartbeat within this of the start. The spec's 30 s (4.6) cut healthy gateways off on a busy Mac: four
    # starting at once took up to 30.2 s, one alone 7 to 13 (#554)
    first_heartbeat: float = 60.0
    # A gateway that is still coming up is no failure (#840): its 60 s count from when it has started, and all of it,
    # its first heartbeat and "started", has this long. A busy Mac took 32 s for one import of OpenClaw's alone
    start_most: float = 300.0
    slow_start: float = 120.0  # after this long the owner reads that it takes longer than usual
    probe: float = 60.0  # the live probe: a gateway back from a long outage may wait 30 s before it polls again
    # A gateway that replaces a dead one (OpenClaw 2026.10) holds the probe chat for about a minute while the dead
    # process's lease on its interrupted send runs out; its owner record goes stale after 90 s.
    probe_after_exit: float = 150.0
    probe_again: float = 3.0  # a probe OpenClaw refused is made again after this, then twice as long (PROBE_AGAIN_MOST)
    probe_fair: float = 20.0  # what one made again gets at the least: only then is no answer the hooks' silence
    # The model probe: OpenClaw itself retries a busy provider for about 80 s within one turn before it reports the
    # error, so the probe waits longer, and asks once more after a pause when the model erred or was silent.
    model_probe: float = 150.0
    model_retries: tuple[float, ...] = (30.0,)
    release_within: float = 15.0  # the channel is open, and turns run, only while the heartbeat is this fresh
    hold_after: float = 180.0  # HOLD after three minutes without a heartbeat
    process_check: float = 2.0  # how often Core asks launchd about its own gateway's process
    channel_status: float = 30.0  # how often Core asks OpenClaw whether its Telegram channel runs
    tick: float = 1.0
    # Repair step 1 (spec 9.4): Core restarts its own gateway when it is STOPPED, or held because its adapter fell
    # silent, at most this many times within the window; then it is the owner's.
    repair_delay: float = 120.0
    hold_repair_after: float = 300.0
    repair_attempts: int = 3
    repair_window: float = 6 * 3600.0

    def probe_budget(self, reason: str | None) -> float:
        """How long the live probe may take, by why the gateway is starting."""
        replaced = ("exited", "new_process", "new_boot", "login", "repair")
        return self.probe_after_exit if reason in replaced else self.probe


def _owner_cures(reason: str | None) -> bool:
    """A failure only the owner cures: the model refused the token or there is none (`host login`), or the account
    no longer has the configured model (the owner's pick)."""
    return reason in ("model_auth", "model") or (reason is not None and "no model token" in reason)


class GatewayUnknown(Exception):
    """The gateway's state could not be read this time; never a reason to restart it."""


class GatewayControl(Protocol):
    """How Core starts, stops and watches the gateway. Core's own gateway runs under launchd (host/gateway.py)."""

    async def start(self) -> str | None:
        """Run the gateway from Core's current files; None once it was started or already runs them, else why not."""

    async def stop(self) -> None: ...

    async def process(self) -> object | None:
        """The running gateway process, as something that compares equal only to itself; None when none runs.
        Raises GatewayUnknown when the answer cannot be read."""

    async def started(self) -> bool:
        """One look: the gateway says that it has started."""

    async def ready(self, within: float | None = None) -> str | None:
        """None once the gateway reports ready, else the reason it is not, after so many seconds at the most."""

    def login_state(self) -> str | None:
        """ "busy" while the owner's host login holds OpenClaw's state, "stopped" once after it stopped the gateway,
        else None."""


CHANNEL_START_TRIES = 3  # failed starts of the channel in a row before the host stops with an alert
CHANNEL_RETRY_SECONDS = 10.0  # then 20 s: a channel that will not start is not asked every second
CHANNEL_LOSSES = 3  # the channel stopping by itself this often within the window stops the host with an alert
CHANNEL_LOSS_WINDOW_SECONDS = 600.0


class ChannelControl(Protocol):
    """The gate on the family bot's token (host/channel.py)."""

    is_open: bool
    quiet: bool  # closed for sure: Core may peek at the owner's System tab (#322)

    def scrub(self) -> None: ...

    async def open(self) -> bool: ...

    async def close(self) -> bool: ...

    async def running(self) -> bool | None: ...


async def _quietly(call: Awaitable[Any]) -> Any:
    """A call of the gate's nobody waits for."""
    try:
        return await call
    except Exception:
        return None


async def _answered(call: Awaitable[Any]) -> Any:
    """A probe's RPC: its answer, or how it failed. OpenClaw fails the run when the provider refused it (#540), and
    that failure is the probe's answer, not silence."""
    try:
        return await call
    except Exception as exc:
        return {"error": str(exc)}


# OpenClaw makes the run's session, reads it again before it takes the turn, and refuses the run when that read does not
# find it current. Seen live on a gateway that had listened for four seconds (#706); why it did not is not known
NOT_ADMITTED = "not durably admitted"


def _refusal(run: asyncio.Task[Any]) -> str | None:
    """How a probe's call failed; None while it runs, or when it was answered. The caller knows whether a turn came."""
    answer = run.result() if run.done() and not run.cancelled() else None
    if not isinstance(answer, Mapping) or not isinstance(answer.get("error"), str):
        return None
    return "not_admitted" if NOT_ADMITTED in answer["error"] else "other"


# The code OpenClaw appends to a failed run's message ("... | 401": its failover status for the provider's refusal).
# A string code or none reads as silence (#540), but for a limit's: that one proves that the provider answers (#1164)
_STATUS = re.compile(r"\|\s*(\d{3})\s*$", re.MULTILINE)
# OpenClaw's failover statuses as Core's kinds, as the plugin maps their reasons (index.ts): auth 401, auth_permanent
# 403 and session_expired 410 are a sign-in; model_not_found 404 the model's own; the rest the provider's error
_STATUS_KINDS = {"401": "auth", "403": "auth", "410": "auth", "404": "model"}


# The provider's words for a code, or OpenClaw's for a provider that refused the run before this one
_RATE_LIMIT = re.compile(
    r"\|\s*(?:rate_limit\w*|usage_not_included|auth_profile_cooldown)\s*$|needs a short break|is in cooldown",
    re.MULTILINE,
)


def _limit_left(answer: Mapping[str, Any] | None) -> int | None:
    """What the model probe's failure says of the account's usage limit (`limits.left`)."""
    if not isinstance(answer, Mapping):
        return None
    if isinstance(answer.get("error"), str):
        return left(answer["error"])
    errors = [p.get("text") for p in _payloads(answer) or [] if isinstance(p, Mapping) and p.get("isError") is True]
    return next((seconds for seconds in map(left, errors) if seconds is not None), None)


def _payloads(answer: Mapping[str, Any]) -> list[Any] | None:
    result = answer.get("result")
    payloads = answer.get("payloads", result.get("payloads") if isinstance(result, Mapping) else None)
    return payloads if isinstance(payloads, list) else None


def _model_outcome(answer: Mapping[str, Any] | None) -> str:
    """The model probe's outcome from the agent RPC's own answer (deliver: false): "ok" for a text that is no error,
    "auth" for a run the provider refused for its sign-in, "model" for a missing model, "limit" for a usage limit that
    is used up, "other" for another error, "silent" for no answer. A failed RPC is the provider's answer only with
    OpenClaw's status in it, or the words of a limit: a call that timed out stays silence."""
    if _limit_left(answer) is not None:
        return "limit"
    if isinstance(answer, Mapping) and isinstance(answer.get("error"), str):
        told = answer["error"].rsplit(" failed: ", 1)[-1]
        status = _STATUS.search(told)
        if status is None:
            return "rate_limit" if _RATE_LIMIT.search(told) is not None else "silent"
        return _STATUS_KINDS.get(status.group(1), "other")
    if not isinstance(answer, Mapping):
        return "silent"
    payloads = _payloads(answer)
    if not payloads:
        return "silent"
    if any(isinstance(p, Mapping) and p.get("isError") is True for p in payloads):
        return "other"
    texts = [p.get("text") for p in payloads if isinstance(p, Mapping)]
    return "ok" if any(isinstance(t, str) and t.strip() for t in texts) else "silent"


def _same(a: object, b: object) -> bool:
    try:
        return canonical_json(a) == canonical_json(b)  # also tells true from 1
    except (TypeError, ValueError):
        return False


def _named(value: object, wanted: str | None) -> bool:
    return isinstance(value, str) and bool(value) and wanted in (None, value)


def check_heartbeat(payload: Mapping[str, Any], expect: Expectations) -> list[str]:
    """What is wrong with a heartbeat, as key names only."""
    problems: list[str] = []
    hooks = payload.get("registrations")
    if not isinstance(hooks, list) or not all(isinstance(hook, str) for hook in hooks):
        problems.append("registrations")
    else:
        problems += [f"hook:{name}" for name in sorted(expect.hooks - set(hooks))]
    digest = payload.get("plugin_sha256")
    well_formed = isinstance(digest, str) and _SHA256.match(digest) is not None
    if not well_formed or expect.plugin_sha256 not in (None, digest):
        problems.append("plugin_sha256")
    policy = payload.get("policy")
    if not isinstance(policy, dict):
        problems.append("policy")
    else:
        problems += [
            f"policy:{key}"
            for key, value in sorted(expect.policy.items())
            if key not in policy or not _same(policy[key], value)
        ]
    model, runtime = payload.get("model"), payload.get("runtime")
    if not _named(model, expect.model) or str(model).lower().startswith(FORBIDDEN_MODEL_PREFIXES):
        problems.append("model")
    if not _named(runtime, expect.runtime):
        problems.append("runtime")
    if expect.version is not None and payload.get("version") != expect.version:
        problems.append("version")
    return problems


class Supervisor:
    def __init__(
        self,
        conn: sqlite3.Connection,
        queue: HostQueue,
        events: EventLog,
        *,
        alerts: Alerts | None = None,
        expect: Expectations | None = None,
        control: GatewayControl,
        channel: ChannelControl,
        timing: HostTiming | None = None,
        on_hold: Callable[[], object] | None = None,
        mono: Callable[[], float] = time.monotonic,
    ) -> None:
        self.conn = conn
        self.queue = queue
        self.events = events
        self.alerts = alerts
        # The account no longer has the configured model: the service bot offers the owner the account's models, and
        # the owner's press picks the next one (2026-12-08). Unset: an alert says so.
        self.on_model_gone: Callable[[], None] | None = None
        # Whether the account still offers the configured model: False when its list lacks it, None when unknown.
        # Called off the event loop; it asks OpenClaw.
        self.model_offered: Callable[[], bool | None] | None = None
        self.expect = expect or Expectations()
        self.control = control
        self.timing = timing or HostTiming()
        self.on_hold = on_hold
        # OpenClaw has the family bot's token only while the gate stands (host/channel.py)
        self.channel = channel
        # #1264: after a restore the people's talks begin anew first. Set by the app
        self.channel_waits: Callable[[], bool] = lambda: False
        self._channel_checked = float("-inf")
        self._quiet_checked = float("-inf")  # when Core last looked for a gateway behind a closed, unquiet gate
        # The gate's probes are agent RPC runs (deliver: false) on sessions of their own, new for every probe; the
        # adapter knows them by these keys. Set by the app.
        self.agent_probe: Callable[[str, float], Awaitable[Mapping[str, Any] | None]] | None = None
        self.forget_session: Callable[[str], Awaitable[object]] | None = None
        self._forgets: set[asyncio.Task[Any]] = set()
        self.probe_key: str | None = None
        self.model_probe_key: str | None = None
        # #494: the agent the model probe runs on: a member's, whose sign-in is inherited from main
        self.model_probe_agent = MAIN
        self._agent_probes = 0
        self._channel_process: object | None = None  # the gateway process the channel was opened in
        self._channel_failures = 0  # starts of the channel that failed in a row
        self._channel_retry_at = float("-inf")
        self.skip_old: Callable[[float, float], int] | None = None  # Skipped.at_resume (host/skipped.py)
        self.limit = Limit(conn)  # #1164: the account's usage limit, while it is used up
        self.limit_words: LimitWords | None = None
        self._limit_seconds = 0  # what the last model probe that met it said
        self._limit_look: asyncio.Task[str | None] | None = None
        self._channel_losses: deque[float] = deque()  # when the channel stopped by itself (monotonic)
        self.mono = mono
        row = conn.execute("SELECT value FROM host_setting WHERE key='paused'").fetchone()
        self.paused = row is not None and row[0] == "1"
        self.state = GatewayState.HOLD if self.paused else GatewayState.STARTING
        self.reason: str | None = "paused" if self.paused else None
        self.boot_id: str | None = None  # the boot of the latest valid heartbeat
        self.seen_boot: str | None = None  # the boot of the latest heartbeat, valid or not
        self.gated_boot: str | None = None  # the boot that passed the start gate
        self.failed_boot: str | None = None  # the boot that failed it
        self.last_heartbeat: float | None = None
        self.probe_id: int | None = None
        self.model_probe_id: int | None = None  # the second probe: one real model call (stage 2)
        self._model_reply: tuple[bool, str] | None = None  # how the model probe's turn ended: answered, error's kind
        self.gated_process: object | None = None  # the gateway process that passed the gate
        self._stopped = False  # Core stopped its gateway after a failed check; it stays down until Resume
        self._start_wanted = False
        self._process_checked = float("-inf")
        self._exits: deque[float] = deque()  # when it went by itself, in the last hour: an exit, or a crash
        self._in_a_row = 0  # and how often since it last passed the gate, however long each start took
        self._crashes_told: float | None = None
        self._owner_knows = False  # they read of the crashes: only then they read that it is over
        self._up_since = float("-inf")  # when it last passed the gate
        self._paused_boot: tuple[str, float] | None = None  # the boot that beats during the pause, and since when
        self._paused_well: str | None = None  # the boot that was found well in it
        self._paused_looked = float("-inf")
        self._probe_turn: int | None = None  # the probe whose turn the adapter reported
        self._probe_blocked: int | None = None  # the probe whose block the host then wrote to its chat
        self._problems: dict[str, list[str]] = {}
        self._stop_reason: str | None = None
        self._repairs: deque[float] = deque()  # when repair step 1 restarted the gateway (monotonic)
        self._repairing: str | None = None  # why the gateway failed, while a repair of it is under way
        self._gave_up = False  # the attempts are spent: the owner's Resume decides
        self._held_since: float | None = None
        self._stopping = False  # Core stops its gateway now
        self.last_failure: str | None = None  # why the gate failed last, until it runs: the brief's, for an upgrade
        self.upgrading: Callable[[], bool] = lambda: False  # an upgrade that began before Core did is under way
        self._untold: tuple[str, dict[str, object]] | None = None  # what the owner was not told during it
        self._new_start()

    def _new_start(self) -> None:
        """A start begins: how long it takes counts from here."""
        self._start_began = self.mono()
        self._start_process: object | None = None  # the first process seen in it
        self._start_looked = float("-inf")
        self._coming_up_at = self._start_began  # when it was last seen coming up
        self._has_started = False
        self._start_over = False  # it has started, or that process is gone: nothing more to wait for
        self._slow_told = False
        self._start_crashes = 0

    # ---- inputs --------------------------------------------------------------------------------------------------
    def on_heartbeat(self, boot_id: str, payload: Mapping[str, Any]) -> list[str]:
        if self._stopping:  # the last word of the one that failed, and maybe not its very last (#840)
            self.failed_boot = boot_id
            return []
        self.seen_boot = boot_id
        problems = check_heartbeat(payload, self.expect)
        if problems != self._problems.get(boot_id):  # log a change, not every beat
            if len(self._problems) >= 16:
                self._problems.clear()
            self._problems[boot_id] = problems
            if problems:
                data: dict[str, object] = {"boot_id": boot_id, "problems": problems[:10]}
                if "version" in problems:  # which was found and which was wanted (1c-2's deferred minor)
                    found = payload.get("version")
                    data |= {
                        "version": found if isinstance(found, str) else None,
                        "wanted_version": self.expect.version,
                    }
                self.events.log("heartbeat_rejected", data)
        if problems:
            if boot_id == self.gated_boot and self.state in (GatewayState.RUNNING, GatewayState.HOLD):
                self._stop_reason = f"heartbeat:{problems[0]}"
            return problems
        self.last_heartbeat = self.mono()
        if self.boot_id not in (None, boot_id):
            self._crashed()
        if self.state is GatewayState.STARTING and self._has_started and self.boot_id not in (None, boot_id):
            self._new_start()  # it had started, and another came in its place
        self.boot_id = boot_id
        if self.paused:
            return []
        if self.state is GatewayState.RUNNING and boot_id != self.gated_boot:
            self._set(GatewayState.STARTING, "new_boot")
        elif self.state is GatewayState.HOLD:
            if boot_id == self.gated_boot:
                self._set(GatewayState.RUNNING, None)
            else:
                self._set(GatewayState.STARTING, "new_boot")
        elif self.state is GatewayState.STOPPED and boot_id != self.failed_boot:
            self._set(GatewayState.STARTING, "new_boot")
        return []

    def _crashed(self) -> None:
        """Another gateway beats in place of one that Core neither stopped nor started again: that one died, and
        launchd had the next up, maybe before Core looked (#762, #844). One such crash heals by itself, and is only
        logged; the owner hears of the second, and too many stop the gateway, in the gate as after it."""
        self.events.log("host_crashed", {"state": self.state.value})
        self._start_crashes += 1
        if self._gone_again():
            self._stop_reason = CRASHES
        elif len(self._exits) > 1:
            self._tell_crashes()

    def _gone_again(self) -> bool:
        """The gateway went by itself. True when starting it again does not help: the third time in ten minutes, or in
        a row, for on a busy Mac three starts take longer."""
        now = self.mono()
        self._exits.append(now)
        self._in_a_row += 1
        while now - self._exits[0] > CRASHES_SECONDS:
            self._exits.popleft()
        if len(self._exits) == 1:
            self._in_a_row = 1  # an hour without: no gate would end the row while the owner's Pause lasts
        lately = sum(now - at <= RESTART_WINDOW_SECONDS for at in self._exits)
        return max(lately, self._in_a_row) >= RESTARTS_AFTER_EXIT

    def _of_the_crashes(self, reason: str) -> bool:
        """A start that failed belongs to the crashes: on a busy Mac its time is over before the third of them. The
        owner reads of one trouble, whichever came first; what only they can cure is told as ever."""
        if _owner_cures(reason) or self.state is not GatewayState.STARTING:
            return False
        if reason.startswith(("start:", "heartbeat:")):  # no crash, and the reason names what is wrong
            return False
        if reason in NOT_UP and self._start_crashes:
            return True
        return self._crashes_told is not None and (self._in_a_row > 0 or self._repairing == CRASHES)

    def _tell_crashes(self) -> None:
        now = self.mono()
        if self._repairing is not None:
            self._repairing = CRASHES  # whatever failed first: it is well again only once it stays up
        if self._crashes_told is None or now - self._crashes_told > CRASHES_TOLD_SECONDS:
            self._crashes_told = now
            self._tell("host_crashing")

    def on_probe_turn(self, host_message_id: int | None) -> None:
        """The adapter reported before_prompt_build and before_agent_run for the probe, and the turn was blocked."""
        if host_message_id is not None and host_message_id == self.probe_id:
            self._probe_turn = host_message_id

    def on_probe_blocked(self) -> None:
        """The host wrote the probe's block to the probe's chat: the turn ended there, without the model."""
        if self.probe_id is not None and self._probe_turn == self.probe_id:
            self._probe_blocked = self.probe_id

    def model_gone(self) -> None:
        """The model said it does not exist: at the gate, or in a person's turn."""
        if self.on_model_gone is not None:
            self.on_model_gone()
        elif self.alerts is not None:
            self.alerts.raise_("host_model_unavailable", reason="model")

    def on_model_probe_reply(self, host_message_id: int, ok: bool, kind: str | None) -> None:
        """The model probe's turn replied: the model's answer, or OpenClaw's report of the model's error and its kind.
        A reply to another probe, an earlier one delivered late, changes nothing."""
        if host_message_id == self.model_probe_id and self._model_reply is None:
            self._model_reply = (ok, kind or "other")

    def limit_used_up(self, seconds: int) -> None:
        """The provider said that the account's usage limit is used up, to the gate or to a turn (`Limit.used_up`)."""
        if not self.limit.used_up(seconds):
            return
        self.events.log("model_limited", {"minutes": seconds // 60})
        if self.limit_words is not None:
            self.limit_words.owner()

    def model_answered(self) -> None:
        """A turn got its answer: a limit that was used up may be back."""
        self.limit.look_soon()

    def pause(self) -> None:
        """The owner's Pause (spec 9.5): HOLD until Resume, across restarts too."""
        if not self.paused:
            self._save("paused_at", str(time.time()))
        self._save("paused", "1")
        self.paused = True
        self._set(GatewayState.HOLD, "paused")

    def resume(self) -> None:
        """Resume always passes the start gate again, and gives a boot that failed it another try."""
        paused_at = self.conn.execute("SELECT value FROM host_setting WHERE key = 'paused_at'").fetchone()
        with transaction(self.conn):  # both or neither: a pause is given back once
            now = time.time()
            if self.skip_old is not None:  # #323: what waited over a day is not answered, and its sender told
                self.skip_old(float(paused_at[0]) if self.paused and paused_at is not None else now, now)
            if self.paused and paused_at is not None:  # #345: what the pause blocked gets the time it took back
                after_pause(self.conn, float(paused_at[0]), now)
            self._save("paused", "0")
        self.paused = False
        self.failed_boot = None
        self.gated_boot = None
        self._repairs.clear()  # the owner looked: repair gets its attempts back
        self._channel_losses.clear()  # those of the pause do not count against the host now
        self._exits.clear()
        self._in_a_row = 0
        self._crashes_told = None
        self._gave_up = False
        self._repairing = None
        if self._stopped:
            self._start_wanted = True  # a gateway Core stopped is started again
        self._spooled_anew(time.time())
        self._set(GatewayState.STARTING, "resumed")

    def _spooled_anew(self, now: float) -> None:
        """What was held is replayed: its ten minutes start now (review of 1b-3)."""
        self.conn.execute(
            "UPDATE host_message SET spooled_at = ? WHERE spooled_at IS NOT NULL AND answered_at IS NULL "
            "AND missed_at IS NULL AND replayed_at IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = host_message.id)",
            (now,),
        )

    # ---- decisions -----------------------------------------------------------------------------------------------
    def heartbeat_fresh(self) -> bool:
        return self.last_heartbeat is not None and self.mono() - self.last_heartbeat <= self.timing.release_within

    def may_release(self) -> bool:
        """The host's sends leave only from a gateway that passed the start gate, while its heartbeat is fresh
        (spec 4.2). A restarted gateway's answers wait the few seconds of its gate: its hooks are not proven yet."""
        return self.state is GatewayState.RUNNING and self.heartbeat_fresh()

    def turns_blocked(self) -> bool:
        return self.state in (GatewayState.HOLD, GatewayState.STOPPED)

    @property
    def answers(self) -> bool:
        """People's turns run: the gateway does, and the account's usage limit is not used up."""
        return self.state is GatewayState.RUNNING and not self.limit.on

    @property
    def gave_up(self) -> bool:
        """Repair's attempts are spent: only the owner's Resume brings the gateway back, also from HOLD."""
        return self._gave_up

    def describe(self) -> str:
        """The service text key of the state, for the status card."""
        if self.state is GatewayState.HOLD:
            return "host_paused" if self.paused else "host_hold"
        return f"host_{self.state.value.lower()}"

    # ---- the loop ------------------------------------------------------------------------------------------------
    async def run(self, stop: asyncio.Event) -> None:
        # Core's own gateway: load it, or reload it when Core's files for it changed; a current one keeps running.
        self._start_wanted = True
        try:
            await self._channel_at_start()
            await self._loop(stop)
        finally:
            self.channel.scrub()  # whatever ends Core, the token does not stay on disk

    async def _loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await self._sync_channel()
            self._tell_kept()
            if self._stop_reason is not None:
                reason, self._stop_reason = self._stop_reason, None
                await self._fail(reason)
            elif self._start_wanted:
                self._start_wanted = False
                await until_stopped(stop, self._start_gateway())
                continue
            elif self.state is GatewayState.STARTING:
                await until_stopped(stop, self._gate())
                continue
            else:
                await self._watch()
            await sleep_or_stop(stop, self.timing.tick)
        self._drop_look()
        # Core stops: nothing polls the family bot until it is back, and its messages wait at Telegram (review I4)
        if self.channel.is_open and not await self._close_channel():
            await self.control.stop()

    async def _start_gateway(self) -> None:
        try:
            problem = await self.control.start()
        except Exception as exc:  # a start that went wrong in any way failed: the owner hears of it, as of any other
            problem = type(exc).__name__
        if problem is not None:
            await self._fail(f"start: {problem}")
            return
        self._stopped = False
        # what runs now is judged by what it says from here on; one that was not replaced beats again within seconds
        self.seen_boot = self.boot_id = self.failed_boot = None
        self.last_heartbeat = None
        self._new_start()

    async def _watch_process(self) -> bool:
        """Core's own gateway: one that exited is started again, and a new process passes the gate again (spec
        4.6). True when the state changed."""
        if self._stopped:
            return False
        now = self.mono()
        if now - self._process_checked < self.timing.process_check:
            return False
        self._process_checked = now
        try:
            process = await self.control.process()
        except GatewayUnknown:
            return False
        login = self.control.login_state() if process is None else None
        if login is not None:
            # The owner's own stop, to store a token: no alert, and it is no crash. While login holds OpenClaw's state
            # Core starts nothing; once it is done, the gateway starts again with the token.
            self._start_wanted = login == "stopped"
            if not self.paused:
                self._forget_boots()  # its last heartbeat is still fresh, and no word of a gateway that runs
                self._set(GatewayState.STARTING, "login")
            return True
        if process is None:
            if self._gone_again():
                self._stop_reason = CRASHES
                return True
            self._tell("host_exited")
            self._start_wanted = True
            if not self.paused:
                self.gated_boot = None
                self._set(GatewayState.STARTING, "exited")
            return True
        if self.state is GatewayState.RUNNING and process != self.gated_process:
            self.gated_boot = None
            self._set(GatewayState.STARTING, "new_process")
            return True
        return False

    async def _watch(self) -> None:
        if await self._watch_process():
            return
        now = self.mono()
        silent = self.last_heartbeat is None or now - self.last_heartbeat > self.timing.hold_after
        if self.state is GatewayState.RUNNING and silent:
            self._set(GatewayState.HOLD, "silent")
            if self.alerts is not None:
                self.alerts.raise_("host_silent")
        if await self._repair_if_due(now):
            return
        crashed = self._crashes_told is not None or self._owner_knows or self._repairing == CRASHES
        if crashed and self.state is GatewayState.RUNNING and now - self._up_since >= CRASHES_SECONDS:
            self._crashes_told = None
            self._repaired("host_crashes_over" if self._owner_knows else None)
            self._owner_knows = False
        if self.state is GatewayState.RUNNING and self.limit.on:
            self._watch_limit()
        if self.paused and self.state is GatewayState.HOLD:
            await self._look_while_paused(now)
        if self.state in (GatewayState.HOLD, GatewayState.STOPPED) and self.on_hold is not None:
            self.on_hold()

    def _watch_limit(self) -> None:
        """#1164: whoever waits reads until when, and the model is asked whether the limit is back. Beside the loop, for
        a model that takes its time must not keep the channel open behind a silent plugin."""
        look = self._limit_look
        if look is not None and look.done():
            self._limit_look = None
            outcome = None if look.cancelled() or look.exception() is not None else look.result()
            if outcome == "limit":
                self.limit_used_up(self._limit_seconds)
            elif outcome is not None and self.limit.ends_with(outcome):
                self._limit_over()
                return
            else:
                self.limit.look_later()
        if self.limit_words is not None:
            self.limit_words.people()
        if self._limit_look is None and self.limit.due() and self.heartbeat_fresh():
            ask = self._ask_model(self.boot_id, GatewayState.RUNNING)
            self._limit_look = asyncio.get_running_loop().create_task(ask)

    def _drop_look(self) -> None:
        if self._limit_look is not None:
            self._limit_look.cancel()
            self._limit_look = None

    def _limit_over(self) -> None:
        """The limit is back: what waited for it is answered, as after the owner's Pause (`resume`)."""
        self._drop_look()
        with transaction(self.conn):
            now = time.time()
            since = self.limit.over()
            if self.skip_old is not None:
                self.skip_old(since, now)
            after_pause(self.conn, since, now)
            self._spooled_anew(now)
        self.events.log("model_limit_over", {"minutes": int((now - since) // 60)})

    async def _look_while_paused(self, now: float) -> None:
        """No gate runs during the owner's Pause: it comes with Resume. What can be seen without a turn is looked at
        once for each boot: a full heartbeat for a while, the gateway started, and no hook refused."""
        boot = self.boot_id
        if boot is None or boot == self._paused_well or not self.heartbeat_fresh():
            return
        if self._paused_boot is None or self._paused_boot[0] != boot:
            self._paused_boot = (boot, now)
        if now - self._paused_boot[1] < PAUSED_STEADY_SECONDS or now - self._paused_looked < PAUSED_LOOK_SECONDS:
            return
        self._paused_looked = now
        try:
            problem = await self.control.ready(0.0)
        except Exception as exc:
            problem = f"ready: {type(exc).__name__}"
        self.last_failure = problem  # for an upgrade's log
        if problem is None and boot == self.boot_id:
            self._paused_well = boot

    def well_while_paused(self) -> bool:
        """The owner's Pause lasts, and the gateway of the present boot is well as far as can be seen in it."""
        well = self.boot_id is not None and self.boot_id == self._paused_well
        return self.paused and self.state is GatewayState.HOLD and well and self.heartbeat_fresh()

    # ---- the channel (v3 phase 1b, design §6) ----------------------------------------------------------------------
    async def _sync_channel(self) -> None:
        """The channel is open exactly while the plugin's heartbeat is fresh and the gateway is RUNNING, or paused by
        the owner: paused, Core answers the family itself and turns stay blocked, and in one-bot mode Resume comes
        through the channel (1b-3). It closes within a tick of the heartbeat going stale, long before HOLD; a stop
        OpenClaw does not confirm stops the gateway itself. While `channel_waits` it stays closed, unless paused."""
        channel = self.channel
        running = self.state is GatewayState.RUNNING and not self.channel_waits()
        wanted = self.heartbeat_fresh() and (running or self.paused)
        now = self.mono()
        if not channel.is_open and not channel.quiet:
            await self._settle_quiet(now)
        if wanted and not channel.is_open:
            if now < self._channel_retry_at:
                return
            self._channel_checked = now
            try:  # the process this start is in, before the start: a failed one may still leave the channel running
                self._channel_process = await self.control.process()
            except GatewayUnknown:
                self._channel_process = None
            if await channel.open():
                self._channel_failures = 0
                return
            self._channel_failures += 1
            if self._channel_failures >= CHANNEL_START_TRIES:  # the owner hears of it, and repair takes over
                self._channel_failures = 0
                self._stop_reason = "channel_start"
            else:
                self._channel_retry_at = now + CHANNEL_RETRY_SECONDS * 2 ** (self._channel_failures - 1)
        elif not wanted and channel.is_open:
            if not await self._close_channel():
                self._stop_reason = "channel_stop_unconfirmed"
        elif wanted and now - self._channel_checked >= self.timing.channel_status:
            self._channel_checked = now
            if await channel.running() is False:  # it stopped by itself: closed, and the gate decides again
                self.events.log("channel_lost", None)
                if not await self._close_channel():
                    self._stop_reason = "channel_stop_unconfirmed"
                    return
                self._channel_losses.append(now)
                while now - self._channel_losses[0] > CHANNEL_LOSS_WINDOW_SECONDS:
                    self._channel_losses.popleft()
                again = len(self._channel_losses) >= CHANNEL_LOSSES
                if again:
                    self._channel_losses.clear()
                if self.paused:  # a channel lost while paused opens again; it is no failure of the gate's gateway
                    if again and self.alerts is not None:  # but Resume comes through it: the owner hears (#323)
                        self.alerts.raise_("channel_lost_paused")
                    return
                if again:
                    self._stop_reason = "channel_lost"
                    return
                self.gated_boot = None
                self._set(GatewayState.STARTING, "channel_lost")

    async def _settle_quiet(self, now: float) -> None:
        """A closed channel whose stop nobody confirmed is quiet once no gateway runs, e.g. after a forced stop: the
        owner's System tab is peeked again (#322; review of 1b-7b-3, I1). Looked at once per status interval."""
        if now - self._quiet_checked < self.timing.channel_status:
            return
        self._quiet_checked = now
        try:
            process = await self.control.process()
        except GatewayUnknown:
            return
        if process is None:
            self.channel.scrub()
            self.channel.quiet = True

    async def _channel_at_start(self) -> None:
        """Core starts: no gateway it runs keeps the token. With none running the file is only removed (its launcher
        removes it again); one that outlived Core is stopped quietly unless it confirms the stop (live run of 1b-1)."""
        try:
            process = await self.control.process()
        except GatewayUnknown:
            process = "unknown"
        if process is None:
            self.channel.scrub()
            self.channel.quiet = True  # no gateway runs: nothing polls the family bot
            return
        if not await self.channel.close():
            self.events.log("channel_stop_forced", {"at": "start"})
            await self.control.stop()

    async def _close_channel(self) -> bool:
        """Close the channel: True once it is stopped, or the gateway process it ran in is gone, with the token in
        its memory; the next process starts with the file deleted (review of 1b-1, I2)."""
        if await self._channel_gateway_gone():
            self.channel.scrub()
            self.channel.is_open = False
            self.channel.quiet = True  # the gateway that held the token is gone
            self._channel_process = None
            self.events.log("channel_closed", {"gateway": "gone"})
            return True
        closed = await self.channel.close() or await self._channel_gateway_gone()
        if closed:
            self._channel_process = None
        return closed

    async def _channel_gateway_gone(self) -> bool:
        try:
            process = await self.control.process()
        except GatewayUnknown:
            return False
        return process is None or (self._channel_process is not None and process != self._channel_process)

    # ---- repair step 1 (spec 9.4) --------------------------------------------------------------------------------
    def _repairable(self) -> float | None:
        """When a broken gateway may be repaired, measured from the monotonic time it broke; None when repair is
        not Core's to do: the owner's Pause, an expired token, or the attempts spent."""
        if self.paused or self._gave_up:
            return None
        if self.state is GatewayState.STOPPED and not _owner_cures(self.reason):
            return self.timing.repair_delay
        if self.state is GatewayState.HOLD and self.reason == "silent":
            return self.timing.hold_repair_after
        return None

    async def _repair_if_due(self, now: float) -> bool:
        delay = self._repairable()
        if delay is None or self._held_since is None or now < self._held_since + delay:
            return False  # the delay counts from when this failure began
        if self.control.login_state() == "busy":
            return False  # host login holds OpenClaw's state: a restart now would break it; no attempt spent
        while self._repairs and now - self._repairs[0] > self.timing.repair_window:
            self._repairs.popleft()
        if len(self._repairs) >= self.timing.repair_attempts:
            self._gave_up = True
            reason = self.reason or self._repairing or "unknown"  # the failure there now (#161)
            self._repairing = None  # a later recovery is no repair of Core's
            self.events.log("repair_gave_up", {"reason": reason, "attempts": len(self._repairs)})
            if reason == CRASHES:
                self._tell("host_crashes_go_on")
            else:
                self._tell("repair_gave_up", reason=reason, attempts=len(self._repairs))
            return False
        await self._repair(now)
        return True

    async def _repair(self, now: float) -> None:
        """Stop the gateway and start it again: the start writes Core's files for it again, the plugin among them,
        and the gateway passes the whole start gate."""
        self._repairs.append(now)
        if self._repairing is None:
            self._repairing = self.reason or "unknown"
        self.events.log("repair_attempt", {"reason": self.reason, "attempt": len(self._repairs)})
        self.failed_boot = None
        self.gated_boot = None
        self._in_a_row = 0
        await self._stop_gateway()
        if self.paused:  # the owner pressed Pause while it stopped: Pause wins, and the gateway stays down
            self._stopped = True
            self._repairing = None
            return
        self._stopped = False
        self._start_wanted = True
        self._set(GatewayState.STARTING, "repair")

    def _candidate(self) -> bool:
        return (
            self.boot_id is not None
            and self.boot_id != self.failed_boot
            and self.heartbeat_fresh()
            and not self._problems.get(self.boot_id)
        )

    async def _gate(self) -> None:
        """The start gate (spec 4.6). Anything that changes the state or the boot ends it; the loop decides again."""
        while not self._candidate():
            if self.state is not GatewayState.STARTING or self._stop_reason is not None:
                return
            if await self._login_over():
                return
            if not await self._still_time():
                if self._candidate() or self.state is not GatewayState.STARTING or self._stop_reason is not None:
                    continue  # it came during the look
                problems = self._problems.get(self.seen_boot or "")
                await self._fail(f"heartbeat:{problems[0]}" if problems else "no_heartbeat", waited=True)
                return
            await asyncio.sleep(_GATE_STEP_SECONDS)
        boot = self.boot_id
        while True:
            try:
                left = self._start_began + self.timing.start_most - self.mono()
                problem = await self.control.ready(max(left, 0.0))
            except Exception as exc:  # a check that could not run has not passed
                problem = f"ready: {type(exc).__name__}"
            if self.state is not GatewayState.STARTING:
                return
            if problem is None:  # seen here alone when its first heartbeat came before "started"
                self._start_over = self._has_started = True
            in_time = problem is None or await self._still_time()
            if self.state is not GatewayState.STARTING:
                return
            if self.boot_id != boot and in_time:  # another boot begins the gate anew, never the time of the start
                return
            if problem != "startupz" or not in_time:
                break
            await asyncio.sleep(_GATE_STEP_SECONDS)
        if self.state is not GatewayState.STARTING:
            return
        if problem is not None:
            await self._fail(problem)
            return
        if not await self._hooks_answer(boot):
            return
        # One real call of the model through the egress proxy: a token that stopped working fails here, at the gate,
        # and the owner hears of it before a person's question meets it. A model that erred otherwise or was silent is
        # asked again after a pause: a provider busy after a night's restart is no reason to stop.
        outcome: str | None = None
        for pause in (0.0, *self.timing.model_retries):
            if not await self._pause(pause, boot):
                return
            asked = self.limit.clock()
            outcome = await self._ask_model(boot)
            if outcome is None:
                return  # the state or the boot changed
            if outcome not in ("ok", "auth") and self.limit.heard_at >= asked:
                outcome = "limit"  # the plugin told of this run's end what the call did not
            # a missing model does not come back by asking again, nor does a used-up limit within a start's time
            if outcome in ("ok", "auth", "model", "limit"):
                break
        if outcome == "auth":
            await self._fail("model_auth", alert="host_model_auth")
            return
        if outcome == "refused":
            await self._fail("probe_refused")
            return
        if outcome == "silent":
            await self._fail("model_silent")  # a person would meet silence: the hold text is better
            return
        if outcome == "limit":  # the way to the model works, and she goes on by herself once it is back (#1164)
            self._drop_look()  # one from before this start says nothing new
            self.limit_used_up(self._limit_seconds)
        elif self.limit.since is not None and self.limit.ends_with(outcome or ""):
            self._limit_over()
        elif self.limit.since is not None:
            self.limit.go_on()
        if outcome == "model" and self.on_model_gone is not None:
            self.model_gone()
        elif outcome not in ("ok", "limit") and self.alerts is not None:
            # The model path works and the provider refuses: the host runs, and people get Core's apology for each
            # message until the provider answers again, without waiting for the owner's Resume.
            self.alerts.raise_("host_model_unavailable", reason=outcome)
        try:
            self.gated_process = await self.control.process()
        except GatewayUnknown:  # the next readable answer is a process the gate has not seen: it runs once more
            self.gated_process = None
        self.gated_boot = boot
        self._channel_failures, self._channel_retry_at = 0, float("-inf")  # an earlier gateway's failed starts (#280)
        self._set(GatewayState.RUNNING, None)

    async def _still_time(self) -> bool:
        """This start is not over its time. It gets the first heartbeat's from when it has started, or was last seen
        coming up, and never more than `start_most` in all."""
        await self._look_at_start()
        self._tell_kept()
        now = self.mono()
        if not self._start_over and not self._slow_told and now - self._start_began >= self.timing.slow_start:
            self._slow_told = True
            if self.alerts is not None:
                self.alerts.raise_("host_slow")
        return now < min(self._coming_up_at + self.timing.first_heartbeat, self._start_began + self.timing.start_most)

    async def _look_at_start(self) -> None:
        """The process this start brought up, the first one seen, runs and has not said that it has started: it is
        coming up. Launchd's answer that cannot be read stands for the last one."""
        now = self.mono()
        if self._start_over or now - self._start_looked < self.timing.process_check:
            return
        self._start_looked = now
        try:
            process = await self.control.process()
        except GatewayUnknown:
            process = self._start_process
        if process is None and self._start_process is None:
            return  # launchd has not brought it up yet
        if self._start_process is None:
            self._start_process = process
        if process != self._start_process:
            self._start_over = True
            return
        try:
            self._start_over = self._has_started = await self.control.started()
        except Exception as exc:  # a look that could not be taken has seen nothing
            log.warning("cannot see whether the gateway has started: %s", type(exc).__name__)
        self._coming_up_at = self.mono()

    async def _hooks_answer(self, boot: str | None) -> bool:
        """The hook probe: the plugin saw its turn, and blocked it. One OpenClaw refused is made again, soon, within the
        same time (#706). False when the start ended here: it failed, or the state or the boot changed."""
        budget = self.timing.probe_budget(self.reason)
        until, again = self.mono() + budget, self.timing.probe_again  # no probe is begun after it
        deadline = until  # the present one's
        others = 0  # refusals that may be the model's: not of a run whose session was not there
        offered: bool | None = None  # whether the account's list has the model, once it was read
        run = self._issue_probe("probe", budget)
        try:
            while self._probe_blocked != self.probe_id:
                if self.state is not GatewayState.STARTING or self.boot_id != boot:
                    return False
                unseen = self._probe_turn != self.probe_id
                refusal = _refusal(run) if unseen else None
                over = self.mono() >= deadline
                if refusal is None and not over:
                    await asyncio.sleep(_GATE_STEP_SECONDS)
                    continue
                if refusal is not None:
                    self.events.log("probe_refused", {"probe": "hook", "reason": refusal})
                    others += refusal == "other"
                    over = self.mono() + again >= until  # no time for another
                # a second refusal, or none that tells why: the list may tell. The first may be a call that only failed
                if unseen and refusal != "not_admitted" and offered is None and (over or others == 2):
                    asked = self.mono()
                    offered = await self._model_offered()
                    until += self.mono() - asked  # the list may take a minute: not the probe's time
                    if self.state is not GatewayState.STARTING or self.boot_id != boot:
                        return False
                    if offered is False:
                        await self._fail("model", alert=None)
                        self.model_gone()
                        return False
                if self._probe_blocked == self.probe_id:
                    break  # the turn came while the list was asked
                if over:
                    await self._fail("probe" if refusal is None else "probe_refused")
                    return False
                if not await self._pause(again, boot):
                    return False
                again = min(2 * again, PROBE_AGAIN_MOST)
                self._end_probe("probe", run)
                deadline = max(until, self.mono() + self.timing.probe_fair)
                run = self._issue_probe("probe", deadline - self.mono())
            return True
        finally:
            self._end_probe("probe", run)

    async def _pause(self, seconds: float, boot: str | None, state: GatewayState = GatewayState.STARTING) -> bool:
        """Wait, unless the state or the boot changes first."""
        deadline = self.mono() + seconds
        while self.mono() < deadline:
            if self.state is not state or self.boot_id != boot:
                return False
            await asyncio.sleep(_GATE_STEP_SECONDS)
        return self.state is state and self.boot_id == boot

    async def _ask_model(self, boot: str | None, state: GatewayState = GatewayState.STARTING) -> str | None:
        """One model probe: "ok", the kind of the model's error, "silent" after the probe's budget, "refused" when
        OpenClaw took none of its runs, or None when the state or the boot changed meanwhile."""
        self._model_reply, self._limit_seconds = None, 0
        until, again = self.mono() + self.timing.model_probe, self.timing.probe_again  # no probe is begun after it
        deadline = until  # the present one's
        run = self._issue_probe("model_probe", self.timing.model_probe)
        try:
            while self._model_reply is None:
                if self.state is not state or self.boot_id != boot:
                    return None
                if _refusal(run) == "not_admitted":  # the model was never asked (#706)
                    self.events.log("probe_refused", {"probe": "model", "reason": "not_admitted"})
                    if self.mono() + again >= until:
                        return "refused"
                    if not await self._pause(again, boot, state):
                        return None
                    again = min(2 * again, PROBE_AGAIN_MOST)
                    self._end_probe("model_probe", run)
                    deadline = self.mono() + self.timing.model_probe  # the model gets its whole time to answer
                    run = self._issue_probe("model_probe", self.timing.model_probe)
                    continue
                if run.done():  # the RPC answered before the plugin told how the turn ended
                    self._limit_seconds = _limit_left(run.result()) or 0
                    return _model_outcome(run.result())
                if self.mono() >= deadline:
                    return "silent"
                await asyncio.sleep(_GATE_STEP_SECONDS)
            ok, kind = self._model_reply
            return "ok" if ok else kind
        finally:
            self._end_probe("model_probe", run)

    def _issue_probe(self, kind: str, budget: float) -> asyncio.Task[Mapping[str, Any] | None]:
        """A probe of the gate: an agent RPC run on a session of its own (the probe's run is blocked, the model probe's
        admitted with no tool)."""
        assert self.agent_probe is not None
        self._agent_probes += 1
        probe_id = -self._agent_probes  # never a person's message
        name = "klepa-probe" if kind == "probe" else "klepa-modelprobe"
        agent = MAIN if kind == "probe" else self.model_probe_agent
        key = f"agent:{agent}:{name}:{secrets.token_hex(6)}"
        if kind == "probe":
            self.probe_id, self.probe_key = probe_id, key
        else:
            self.model_probe_id, self.model_probe_key = probe_id, key
        call = self.agent_probe(key, budget)
        return asyncio.create_task(_answered(call))

    def _end_probe(self, kind: str, run: asyncio.Task[Mapping[str, Any] | None]) -> None:
        key = self.probe_key if kind == "probe" else self.model_probe_key
        run.cancel()
        if key is not None and self.forget_session is not None:  # the probe's session is no history of anyone
            task = asyncio.get_running_loop().create_task(_quietly(self.forget_session(key)))
            self._forgets.add(task)  # the loop holds a task only weakly
            task.add_done_callback(self._forgets.discard)
        if kind == "probe":
            self.probe_id, self.probe_key = None, None
        else:
            self.model_probe_id, self.model_probe_key = None, None

    async def _model_offered(self) -> bool | None:
        """For a probe whose turn never came: OpenClaw refuses a model it does not know before any hook runs (live
        trial, 2026-12-08). The account's list tells that from a broken gateway; None when it cannot be read."""
        if self.model_offered is None:
            return None
        try:
            return await asyncio.to_thread(self.model_offered)
        except Exception:  # a list that could not be read tells nothing
            return None

    async def _fail(self, reason: str, alert: str | None = "host_failed", *, waited: bool = False) -> None:
        if self._stop_reason is not None:
            return  # the loop stops it for that one, which came first: it crashed while the gate looked
        if await self._stopped_by_login():
            return  # host login stopped the gateway under the gate: it starts again, quietly
        if waited and (self._candidate() or self.state is not GatewayState.STARTING):
            return  # the heartbeat the gate waited for came during that look, or the owner's Pause
        self.last_failure = reason
        log.warning("the gateway did not pass its check: %s", reason)  # a rollback of an upgrade puts the events back
        if reason != CRASHES and self._of_the_crashes(reason):
            self.events.log("host_start_failed", {"reason": reason, "crashes": self._start_crashes})
            reason = CRASHES
        self.failed_boot = self.boot_id
        self.gated_boot = None
        self._set(GatewayState.STOPPED, reason)
        if reason == CRASHES:
            if self.paused:  # nothing is repaired in it: the owner reads what to press
                self._tell("host_crashes_go_on")
            else:
                self._tell_crashes()
        elif alert is not None:
            self._tell(alert, reason=reason)
        self._stopped = True
        await self._stop_gateway()

    async def _stop_gateway(self) -> None:
        self._stopping = True
        try:
            await self.control.stop()
        finally:
            self._stopping = False

    def _tell(self, alert: str, **fields: object) -> None:
        """An alert of the gateway's failure. During an upgrade it is kept back, for the upgrade tells its own end
        (#840), unless only the owner can cure it."""
        if self.alerts is None:
            return
        reason = fields.get("reason")
        if self.upgrading() and not _owner_cures(reason if isinstance(reason, str) else None):
            self._untold = (alert, fields)
            return
        self._untold = None
        self._raise(alert, fields)

    def _tell_kept(self) -> None:
        """The upgrade is over and the gateway still does not run: the owner hears it now."""
        if self.upgrading() or self._untold is None or self.alerts is None:  # asked first: once over, it stays over
            return
        (alert, fields), self._untold = self._untold, None
        self._raise(alert, fields)

    def _raise(self, alert: str, fields: Mapping[str, object]) -> None:
        if self.alerts is not None and self.alerts.raise_(alert, **fields) and alert.startswith("host_crash"):
            self._owner_knows = True

    async def _stopped_by_login(self) -> bool:
        try:
            gone = await self.control.process() is None
        except GatewayUnknown:
            return False
        login = self.control.login_state() if gone else None
        if login is None:
            return False
        self._start_wanted = login == "stopped"
        self._forget_boots()
        self._process_checked = 0.0  # the gate looks at once, and has it started when login is done
        self._set(GatewayState.STARTING, "login")
        self._new_start()
        return True

    def _forget_boots(self) -> None:
        """The gateway is gone: what it said last is not the word of the next one."""
        self.seen_boot = self.boot_id = self.failed_boot = self.gated_boot = None
        self.last_heartbeat = None

    async def _login_over(self) -> bool:
        """The gate waits after host login stopped the gateway, and nobody has started one yet: Core starts it as soon
        as login is done, not after the whole time of a start. While login goes on (a sign-in by a device code takes
        minutes) no start's time runs."""
        now = self.mono()
        if self.reason != "login" or self._start_process is not None:
            return False
        if now - self._process_checked < self.timing.process_check:
            return False
        self._process_checked = now
        try:
            gone = await self.control.process() is None
        except GatewayUnknown:
            return False
        if not gone or self.state is not GatewayState.STARTING:
            return False
        login = self.control.login_state()
        if login is not None:
            self._new_start()
        if login == "stopped":
            self._start_wanted = True
        return login == "stopped"

    def _set(self, state: GatewayState, reason: str | None) -> None:
        if state is GatewayState.RUNNING and self.state is not GatewayState.RUNNING:
            self._gave_up = False  # it works again: a later failure gets repair again, the 6 h window still counts
            self._up_since, self._in_a_row = self.mono(), 0
            if self._repairing not in (None, CRASHES):  # that one passed the gate before as well: it is to stay up
                self._repaired("repair_done", reason=self._repairing)
            if self._untold is not None:
                self._crashes_told = None  # what an upgrade kept back is never said now
            self._untold = self.last_failure = None
        if state is GatewayState.STARTING and self.state is not GatewayState.STARTING:
            self._new_start()
        if (state, reason) != (self.state, self.reason):  # a new failure starts its own repair clock
            self._held_since = self.mono() if state in (GatewayState.HOLD, GatewayState.STOPPED) else None
        if (state, reason) != (self.state, self.reason):
            self.events.log("host_state", {"state": state.value, "reason": reason})
        self.state = state
        self.reason = reason

    def _repaired(self, alert: str | None, **fields: object) -> None:
        if self._repairing is not None:
            self.events.log("repair_done", {"reason": self._repairing})
        if alert and self.alerts is not None and self._untold is None:  # else nobody was told that it had failed
            self.alerts.raise_(alert, **fields)
        self._repairing = None

    def _save(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO host_setting(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
