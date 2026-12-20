"""The owner's commands for the gateway (spec 7.1): install its runtime, give it the model, show its state, remove it.

Core itself starts, checks and watches the gateway; these commands only prepare it. A secret is never an argument
and never printed: the model's token is read without echo and handed to OpenClaw on stdin.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from pathlib import Path
from typing import Any

from .. import macos
from ..app import AlreadyRunning, acquire_lock
from ..config import MODEL_ID, Config, bot_id, read_token
from ..events import EventLog
from ..keys import ensure_host_token, ensure_private_dir, load_or_create_key
from . import gateway, memoryassets, reference, standins
from . import runtime as rt
from .agents import MAIN
from .egress import EgressProxy
from .supervisor import GatewayUnknown

LOGIN_SECONDS = 60.0  # how long host login waits for OpenClaw's state to be free, in all
PROFILE_ID = reference.MODEL_PROFILE
SETUP_TOKEN_PREFIX = "sk-ant-oat01-"  # OpenClaw takes only Anthropic's setup-token here, from `claude setup-token`
SETUP_TOKEN_MIN_LENGTH = 80
MODEL_API = ("api.anthropic.com", 443)
SIGN_IN_SECONDS = 1200.0  # longer than a device code lives (about 15 minutes): OpenClaw ends its own wait first


def _parts(cfg: Config) -> tuple[rt.Runtime, reference.HostLayout]:
    if cfg.host is None or cfg.host.gateway != "launchd":
        raise rt.HostRuntimeError('the config needs a [host] section with gateway = "launchd"')
    return rt.Runtime(cfg.host.runtime_dir), reference.layout_of(cfg)


def install(
    cfg: Config,
    *,
    say: Callable[[str], None] = print,
    run: rt.Runner = rt._run,
    fetch: rt.Fetch = rt._fetch,
    exclude: Callable[[Path], str | None] = macos.exclude_from_time_machine,
    bot: str | None = None,
) -> rt.Runtime:
    """Everything the gateway needs before Core can start it; safe to run again, it redoes only what is missing.
    `bot`: the family bot's id, when its token file is not written yet (a move from the old Klepa)."""
    runtime, layout = _parts(cfg)
    assert cfg.host is not None
    ensure_private_dir(cfg.data_dir)
    ensure_host_token(cfg.host_token_path, bot if bot is not None else bot_id(read_token(cfg)))
    key = load_or_create_key(cfg.adapter_key_path)
    runtime.root.mkdir(mode=0o700, parents=True, exist_ok=True)
    new = rt.state_is_new(layout)  # before the claim below, which writes OpenClaw's first state
    rt.ensure_node(runtime, fetch=fetch, run=run, say=say)
    rt.ensure_openclaw(runtime, run=run, say=say)
    if cfg.host.mode == "channel":  # #494 part C: a member's memory search, local; else keyword-only, Core says why
        try:
            memoryassets.ensure(runtime.root, fetch=fetch, say=say)
        except (memoryassets.AssetError, rt.HostRuntimeError, OSError) as exc:
            say(f"warning: {exc}; the members' memory search stays keyword-only until host install runs again")
    # #494: the agents of the members Core numbered already; Core binds any new one at its start, before the gateway
    table = reference.table(reference.settings_of(cfg, key, indexes=standins.stored(cfg.core_db_path)), layout)
    gateway.prepare_host(runtime, layout, table, exclude=exclude, warn=lambda line: say(f"warning: {line}"))
    rt.validate_config(runtime, layout, run=run)
    rt.write_wrapper(runtime, layout)
    rt.claim_ownership(runtime, layout, run=run)
    if new:
        rt.mark_state_ready(layout)
    elif rt.state_version(layout) != rt.OPENCLAW_VERSION:
        _migrate(cfg, runtime, layout, run=run, say=say)
    if cfg.host.provider == "anthropic" and MODEL_API not in cfg.host.egress_allow:
        say('warning: host.egress_allow lacks "api.anthropic.com:443"; the gateway cannot reach the model')
    return runtime


def _migrate(
    cfg: Config, runtime: rt.Runtime, layout: reference.HostLayout, *, run: rt.Runner, say: Callable[[str], None]
) -> None:
    """A state an older OpenClaw left: Core must not run (it would load the gateway again), and the gateway goes
    down, so that Doctor may own the state; Core starts it again."""
    try:
        lock = acquire_lock(cfg.data_dir / "core.lock")
    except AlreadyRunning:
        raise rt.HostRuntimeError(
            f"OpenClaw {rt.OPENCLAW_VERSION} must migrate the gateway's state while Core is stopped: "
            f"run {cfg.locale.command} service uninstall --config {cfg.locale.config_path}, then host install again, "
            "then service install"
        ) from None
    try:
        run(["launchctl", "bootout", _agent(layout)])  # an agent launchd does not have is already down
        rt.migrate_state(runtime, layout, run=run, say=say)
    finally:
        os.close(lock)


def allowed(cfg: Config) -> list[tuple[int, str]]:
    """The ids the gateway admits (`channels.telegram.allowFrom`), with whose each is: the members' stand-ins in their
    config order, then the live probe's peer (spec 4.6). Core writes them into its own gateway's config at each start;
    a gateway somebody else runs (gateway = "external") needs them by hand, and again after the adapter key changes,
    which changes every stand-in."""
    if cfg.host is None:
        raise rt.HostRuntimeError("the config needs a [host] section")
    ensure_private_dir(cfg.data_dir)
    key = load_or_create_key(cfg.adapter_key_path)
    whose = [*(member.person_id for member in cfg.members), "the live probe"]
    return list(zip(reference.settings_of(cfg, key).allowed, whose, strict=True))


_FRAME = re.compile(r"[\s\u2500-\u257f]")  # whitespace, and the box a terminal display may draw around the token
_TOKEN = re.compile(r"[A-Za-z0-9_-]*")


def setup_token(paste: str) -> str:
    """The setup-token in a paste, without the line breaks and the frame a terminal or a display put into it. A paste
    that holds anything else is refused: a token with a stray character in it would be stored, and fail at the start."""
    token = _FRAME.sub("", paste)
    if not _TOKEN.fullmatch(token):
        raise rt.HostRuntimeError("the paste holds more than a setup-token: paste only the token; nothing was stored")
    if not token.startswith(SETUP_TOKEN_PREFIX) or len(token) < SETUP_TOKEN_MIN_LENGTH:
        raise rt.HostRuntimeError(
            "that is not a setup-token (sk-ant-oat01-…, from claude setup-token); nothing was stored"
        )
    return token


def login(cfg: Config, token: str, *, run: rt.Runner = rt._run) -> str:
    """Store the model's setup-token in the gateway's own auth store (spec 7.1, the owner's action). "now" when a
    running gateway took it at once; "restarted" when login stopped Core's gateway for it and Core starts it again;
    "later" when no gateway runs, and it reads the token when Core starts it.

    OpenClaw stores the token first and then tries to record the profile in its config, which Core keeps read-only.
    That refusal is expected, and the profile list proves the token is stored. Since 2026.10 OpenClaw stores a token
    only while no gateway owns its state: login stops Core's gateway, holding the login lock (gateway.login_lock), so
    that Core starts nothing meanwhile, and leaves a mark that lets Core start it again without an alert."""
    assert cfg.host is not None
    if cfg.host.provider == "openai":
        raise rt.HostRuntimeError("a ChatGPT model signs in by a device code: run host login without a token")
    runtime, layout = _parts(cfg)
    token = setup_token(token)
    if not layout.config_path.exists():
        raise rt.HostRuntimeError("the gateway is not installed: run klepa host install first")
    argv = rt.openclaw_argv(
        runtime, "models", "auth", "paste-token", "--agent", MAIN, "--provider", "anthropic", "--profile-id", PROFILE_ID
    )  # #539: with member agents (#494) OpenClaw stores a token only for a named agent; members read main's
    with gateway.login_lock(layout) as mark:
        result = run(argv, env=rt.gateway_env(runtime, layout), input=token + "\n", timeout=120)
        if result.returncode != 0 and rt.OFFLINE_OWNERSHIP in result.stdout + result.stderr:
            stop = run(["launchctl", "bootout", _agent(layout)], timeout=60)
            if stop.returncode != 0:  # 3 or 113: launchd has no such agent, so not Core's gateway owns the state
                raise rt.HostRuntimeError(
                    "another OpenClaw owns the gateway's state, not Core's gateway: stop it, then log in again"
                )
            mark.stopped()
            result = _until_free(lambda: run(argv, env=rt.gateway_env(runtime, layout), input=token + "\n", timeout=60))
        elif result.returncode != 0 and _busy(result):
            result = _until_free(lambda: run(argv, env=rt.gateway_env(runtime, layout), input=token + "\n", timeout=60))
        if result.returncode != 0 and "externally managed" not in result.stderr:
            detail = (result.stderr.strip() or result.stdout.strip())[-300:]
            raise rt.HostRuntimeError(f"OpenClaw did not store the token: {detail}")
        stored = has_model_access(cfg, run=run)
        for _ in range(int(LOGIN_SECONDS)):
            if stored is not None:
                break
            time.sleep(1.0)
            stored = has_model_access(cfg, run=run)
        if stored is False:
            raise rt.HostRuntimeError(f"OpenClaw does not list {PROFILE_ID} after storing it")
        if mark.stopped_gateway:
            return "restarted"
    params = json.dumps({"refresh": True, "agentId": "main"})
    try:
        rt.openclaw_json(runtime, layout, "gateway", "call", "models.authStatus", "--params", params, run=run)
    except rt.HostRuntimeError:
        return "later"  # no gateway runs now
    return "now"


log = logging.getLogger(__name__)


class _LoggedOnly(EventLog):
    """The login's own proxy has no Core database: a refusal goes to the log only."""

    def __init__(self) -> None:
        pass

    def log(self, kind: str, data: dict[str, Any] | None = None) -> None:
        log.info("login egress: %s %s", kind, data or {})


def _listening(port: int) -> bool:
    with closing(socket.socket()) as probe:
        probe.settimeout(1.0)
        return probe.connect_ex(("127.0.0.1", port)) == 0


@contextmanager
def login_egress(cfg: Config) -> Iterator[None]:
    """OpenClaw sends all its traffic to Core's egress proxy, the sign-in included. When Core is stopped (a first
    install signs in before Core ever starts) nothing listens there, so the login runs its own proxy, with the same
    allow list, on the same port, for as long as the sign-in lasts. A running Core's proxy is left to serve it."""
    assert cfg.host is not None
    if _listening(cfg.host.proxy_port):
        yield
        return
    proxy = EgressProxy(cfg.host.proxy_port, cfg.host.egress_allow, (), _LoggedOnly())
    loop = asyncio.new_event_loop()
    stop = asyncio.Event()
    ready = threading.Event()
    failed: list[BaseException] = []

    async def serve() -> None:
        try:
            await proxy.start()
        except BaseException as exc:
            failed.append(exc)
            ready.set()
            return
        ready.set()
        try:
            await stop.wait()
        finally:
            await proxy.stop()
            rest = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
            for task in rest:
                task.cancel()
            await asyncio.gather(*rest, return_exceptions=True)

    thread = threading.Thread(target=loop.run_until_complete, args=(serve(),), name="login-egress", daemon=True)
    thread.start()
    ready.wait()
    if failed:
        thread.join()
        loop.close()
        if _listening(cfg.host.proxy_port):  # Core started meanwhile: its proxy serves the sign-in
            yield
            return
        raise rt.HostRuntimeError(f"the sign-in's network proxy did not start: {failed[0]}") from failed[0]
    try:
        yield
    finally:
        loop.call_soon_threadsafe(stop.set)
        thread.join()
        loop.close()


def login_device(
    cfg: Config,
    *,
    run: rt.Runner = rt._run,
    attached: rt.Runner = rt._run_attached,
    say: Callable[[str], None] = print,
    egress: Callable[[Config], AbstractContextManager[None]] = login_egress,
) -> str:
    """Sign the gateway in to a ChatGPT account (installer design, section 2): OpenClaw's own Codex login by a device
    code, into the gateway's auth store as openai:klepa. OpenClaw prints a link and a code to the person's terminal;
    Core sees neither, nor the tokens, which OpenClaw keeps and refreshes itself. Returns as `login` does.

    Like `login`, it needs OpenClaw's state free: when Core's gateway owns it, the gateway is stopped under the login
    lock, and Core starts it again."""
    assert cfg.host is not None
    if cfg.host.provider != "openai":
        raise rt.HostRuntimeError("a Claude model logs in with a setup-token: run host login and paste it")
    runtime, layout = _parts(cfg)
    if not layout.config_path.exists():
        raise rt.HostRuntimeError("the gateway is not installed: run klepa host install first")
    profile = reference.model_profile("openai")
    env = rt.gateway_env(runtime, layout)
    listing = rt.openclaw_argv(runtime, "models", "auth", "list", "--provider", "openai", "--json")
    argv = rt.openclaw_argv(
        runtime,
        "models",
        "auth",
        "login",
        "--agent",
        MAIN,
        "--provider",
        "openai",
        "--device-code",
        "--profile-id",
        profile,
    )  # #539, as for paste-token
    with gateway.login_lock(layout) as mark:
        free = run(listing, env=env, timeout=60)
        if free.returncode != 0 and rt.OFFLINE_OWNERSHIP in free.stdout + free.stderr:
            stop = run(["launchctl", "bootout", _agent(layout)], timeout=60)
            if stop.returncode != 0:
                raise rt.HostRuntimeError(
                    "another OpenClaw owns the gateway's state, not Core's gateway: stop it, then sign in again"
                )
            mark.stopped()
            _until_free(lambda: run(listing, env=env, timeout=60))
        elif free.returncode != 0 and _busy(free):
            _until_free(lambda: run(listing, env=env, timeout=60))
        say("OpenClaw shows a link and a code: open the link in any browser, sign in to ChatGPT, enter the code.")
        try:
            with egress(cfg):
                result = attached(argv, env=env, timeout=SIGN_IN_SECONDS)
        except subprocess.TimeoutExpired:
            raise rt.HostRuntimeError("the code expired before the sign-in ended; run host login again") from None
        # OpenClaw saves the sign-in, then tries to write its config, which Core keeps read-only: that refusal is
        # expected, as for a setup-token, and only the profile list tells whether the sign-in was kept.
        stored = has_model_access(cfg, run=run)
        for _ in range(int(LOGIN_SECONDS)):
            if stored is not None:
                break
            time.sleep(1.0)
            stored = has_model_access(cfg, run=run)
        if not stored:
            raise rt.HostRuntimeError(
                f"OpenClaw did not sign in (exit {result.returncode}): {profile} is not stored; run host login again"
            )
        if mark.stopped_gateway:
            return "restarted"
    params = json.dumps({"refresh": True, "agentId": "main"})
    try:
        rt.openclaw_json(runtime, layout, "gateway", "call", "models.authStatus", "--params", params, run=run)
    except rt.HostRuntimeError:
        return "later"
    return "now"


def _busy(result: subprocess.CompletedProcess[str]) -> bool:
    """OpenClaw refused because the state is not free yet: a gateway releasing it, or another offline command."""
    text = result.stdout + result.stderr
    return rt.OFFLINE_OWNERSHIP in text or "No local mutation was attempted" in text or " is busy" in text


def _until_free(attempt: Callable[[], subprocess.CompletedProcess[str]]) -> subprocess.CompletedProcess[str]:
    """Try again while OpenClaw's state is not free, LOGIN_SECONDS at most in all."""
    deadline = time.monotonic() + LOGIN_SECONDS
    result = attempt()
    while result.returncode != 0 and _busy(result) and time.monotonic() < deadline:
        time.sleep(1.0)
        result = attempt()
    return result


def available_models(
    cfg: Config, *, run: rt.Runner = rt._run, reached: bool = False, unasked: Callable[[str], None] | None = None
) -> list[tuple[str, str]]:
    """The models the signed-in account offers for the config's provider, as OpenClaw's catalog lists them: (the
    config's `provider/id`, OpenClaw's name for it). Empty when OpenClaw cannot tell (its state busy, no sign-in).
    With `reached`, only a list the account gave now: when its refresh fails short of a refused sign-in, OpenClaw
    prints the list it stored, `available: true`, and only the provider's outcome says the account answered (#436).
    An account that cannot be asked with the gateway down is not refused, and `unasked` is told why (#482)."""
    assert cfg.host is not None
    runtime, layout = _parts(cfg)
    argv = rt.openclaw_argv(runtime, "models", "list", "--provider", cfg.host.provider, "--json", "--refresh")
    try:
        result = run(argv, env=rt.gateway_env(runtime, layout), timeout=120)
        listing = json.loads(result.stdout) if result.returncode == 0 else {}
    except (subprocess.TimeoutExpired, ValueError):
        return []
    if reached and not _reached(listing, cfg.host.provider):
        if not (_outcomes(listing, cfg.host.provider) == {"unavailable"} and _only_a_gateway_asks(cfg, run)):
            return []
        if unasked is not None:
            unasked(
                f"the {cfg.host.provider} account cannot be asked with the gateway down (OpenClaw's codex harness runs "
                "only in a gateway); its sign-in is stored with no failed refresh recorded. The start asks the account"
            )
    rows = listing.get("models", []) if isinstance(listing, dict) else listing
    found = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("available") is not True:
            continue
        key, name = row.get("key"), row.get("name")
        if isinstance(key, str) and MODEL_ID.fullmatch(key):
            found.append((key, name if isinstance(name, str) and name.strip() else key))
    return found


def _outcomes(listing: object, provider: str) -> set[str]:
    outcomes = listing.get("providerOutcomes") if isinstance(listing, dict) else None
    return {
        str(outcome.get("status"))
        for outcome in (outcomes if isinstance(outcomes, list) else [])
        if isinstance(outcome, dict) and str(outcome.get("provider", "")).lower() == provider.lower()
    }


def _reached(listing: object, provider: str) -> bool:
    """Whether OpenClaw's refresh reached the provider's account now: its outcome `ready`, as OpenClaw 2026.12.16
    prints it. A provider it gives no outcome for (a setup-token profile may have none) cannot be told apart, and is
    not refused: the move's preflight would never pass (re-review of #445)."""
    outcomes = listing.get("providerOutcomes") if isinstance(listing, dict) else None
    mine = [
        outcome
        for outcome in (outcomes if isinstance(outcomes, list) else [])
        if isinstance(outcome, dict) and str(outcome.get("provider", "")).lower() == provider.lower()
    ]
    return not mine or any(outcome.get("status") == "ready" for outcome in mine)


def _only_a_gateway_asks(cfg: Config, run: rt.Runner) -> bool:
    """Whether a ChatGPT account cannot be asked by OpenClaw's CLI, with its sign-in stored (#482). OpenClaw asks it
    through its codex harness, which no plugin in Klepa's config owns (`owner-plugin-not-activatable`): its CLI refresh
    says unavailable, and a move's preflight runs with the new gateway down by design. `models status` asks no
    account: it says only that the sign-in is stored with no failed refresh recorded (a failed one reads as expired).
    So this is "cannot tell", not "the account answers": a revoked token passes here, and the start's model probe
    finds it, with `move --back` to the old Klepa (review of #498)."""
    assert cfg.host is not None
    runtime, layout = _parts(cfg)
    try:
        answer = rt.openclaw_json(runtime, layout, "models", "status", run=run)
    except rt.HostRuntimeError:
        return False
    auth = answer.get("auth")
    if not isinstance(auth, dict):
        return False
    provider = cfg.host.provider.lower()

    def mine(rows: object) -> list[dict[str, object]]:
        return [
            row
            for row in (rows if isinstance(rows, list) else [])
            if isinstance(row, dict) and str(row.get("provider", "")).lower() == provider
        ]

    oauth = auth.get("oauth")
    signed_in = mine(oauth.get("providers") if isinstance(oauth, dict) else None)
    return (
        any(
            route.get("authStatus") == "usable" and route.get("runtimeReason") == "owner-plugin-not-activatable"
            for route in mine(auth.get("runtimeAuthRoutes"))
        )
        and bool(signed_in)
        and all(row.get("status") in ("ok", "expiring") for row in signed_in)
    )


def model_offered(cfg: Config) -> bool | None:
    """Whether the account still offers the config's model; None when OpenClaw's list cannot be read."""
    assert cfg.host is not None
    offered = available_models(cfg)
    return None if not offered else any(key == cfg.host.model for key, _ in offered)


def has_model_access(cfg: Config, *, run: rt.Runner = rt._run) -> bool | None:
    runtime, layout = _parts(cfg)
    assert cfg.host is not None
    return rt.model_token_stored(runtime, layout, cfg.host.provider, run=run)


def status(cfg: Config, *, run: rt.Runner = rt._run, launchctl: gateway.Runner | None = None) -> list[str]:
    """How the gateway is, in a few lines, for the owner's terminal."""
    runtime, layout = _parts(cfg)
    node, openclaw = rt._node_version(runtime, run), rt._openclaw_version(runtime, run)
    lines = [f"runtime: Node {node or 'missing'}, OpenClaw {openclaw or 'missing'}"]
    lines.append(f"gateway: {_agent_line(launchctl or gateway._run, layout)}")
    if openclaw is not None and layout.config_path.exists():
        stored = has_model_access(cfg, run=run)
        access = {True: "stored", None: "not readable while the gateway runs"}.get(
            stored, "missing: run klepa host login"
        )
        assert cfg.host is not None
        lines.append(f"model token ({reference.model_profile(cfg.host.provider)}): {access}")
    lines.append(f"Core: {_core_view(cfg)}")
    return lines


def _agent_line(launchctl: gateway.Runner, layout: reference.HostLayout) -> str:
    try:
        agent = gateway.parse_print(launchctl(["launchctl", "print", _agent(layout)]))
    except GatewayUnknown as exc:
        return f"launchd's answer is unreadable ({exc})"
    if not agent.loaded:
        return "not loaded (Core loads it when it runs)"
    if agent.process is None:
        return f"loaded, not running (last exit code {agent.last_exit})"
    return f"running, pid {agent.process.pid}, started {agent.process.runs} times"


def _core_view(cfg: Config) -> str:
    """Whether Core runs, and the supervisor's latest state from Core's event log, which keeps it after Core stopped."""
    if not cfg.core_db_path.exists():
        return "no database yet"
    try:
        with closing(sqlite3.connect(f"file:{cfg.core_db_path}?mode=ro", uri=True)) as conn:
            row = conn.execute(
                "SELECT at, data FROM event_log WHERE kind='host_state' ORDER BY id DESC LIMIT 1"
            ).fetchone()
    except sqlite3.Error as exc:
        return f"unreadable ({type(exc).__name__})"
    runs = _core_runs(cfg)
    if row is None:
        return "has not supervised a gateway yet" if runs else "not running; has not supervised a gateway yet"
    data = json.loads(row[1])
    reason = f" ({data['reason']})" if data.get("reason") else ""
    seen = f"{data.get('state')}{reason} since {row[0]}"
    return seen if runs else f"not running; its last state was {seen}"


def _core_runs(cfg: Config) -> bool:
    """Core holds its lock while it runs: taking it for a moment tells."""
    try:
        lock = acquire_lock(cfg.data_dir / "core.lock")
    except AlreadyRunning:
        return True
    os.close(lock)
    return False


def _agent(layout: reference.HostLayout) -> str:
    return f"gui/{os.getuid()}/{layout.label}"


def uninstall(cfg: Config, *, launchctl: gateway.Runner | None = None) -> None:
    """Unload the gateway for good; its runtime and folder stay. Core must not run: it would load the gateway again."""
    _, layout = _parts(cfg)
    try:
        lock = acquire_lock(cfg.data_dir / "core.lock")
    except AlreadyRunning:
        raise rt.HostRuntimeError("Core is running and would load the gateway again: stop Core first") from None
    try:
        (launchctl or gateway._run)(["launchctl", "bootout", _agent(layout)])
        for name in (f"{layout.label}.plist", "applied.sha256"):
            (layout.host_dir / name).unlink(missing_ok=True)
    finally:
        os.close(lock)
