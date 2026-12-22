"""`klepa move`: the family moves to this install in one run, in steps a rerun goes on from.

The owner signs in first, while the old Klepa still answers (#406); the old Klepa is stopped only after everything
that can fail before it has been checked, the sign-in and the model again among them. Each step is marked done in
`<data_dir>/move-journal.json` (0600) only once it returned, so a failed step is fixed and the same command run
again. The family bot's token is read from the old Klepa and written only to this install's 0600 token
file: never printed, never journaled. `back` is the emergency way home: this install stops, the bot returns to the
cloud and the old Klepa's agents are started again; what this install made stays, unused.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shlex
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .. import botapi, db, importer, macos
from ..config import Config, ConfigError, load_config, read_token, set_model
from ..events import EventLog
from ..gatekeeper.outbox import Outbox
from ..host import install as host
from ..instance import label, program_root
from ..macos import Runner
from ..setup.state import Progress
from ..watchdog import write_private_json
from . import movefile
from .apply import ApplyError, apply
from .old import GATEWAY_LABEL, OldKlepa, OldKlepaError

# #406: the sign-in first, while the old Klepa still answers: two sign-ins of one account coexist (the rehearsal),
# so the family's silence no longer holds however long the owner takes to sign in
STEPS = ("login", "preflight", "stop_old", "archive", "apply", "token", "topics", "botapi", "start", "report")
CLOUD = "https://api.telegram.org"
START_SECONDS = 600.0
BUSY_SECONDS, BUSY_EVERY = 120, 5  # the old Klepa finishing what it is sending
TOPICS_SECONDS, TOPICS_EVERY = 600, 5  # the owner turning topics on in BotFather
BACK_SECONDS, BACK_EVERY = 900, 10  # the old Klepa answering again after `back`
BACK_WARN_DAYS = 7
STOP_TRIES = 60  # seconds launchd may take to drop an agent after bootout: the old gateway drains its polling (#483)
ACCOUNT_RETRY_SECONDS = 10  # the preflight asks the account once more before a new sign-in


class MoveError(Exception):
    """A step cannot be done as things are: what to do is in the message, and the same command goes on."""


def _get_me(root: str, token: str) -> dict[str, Any]:
    return _call(root, token, "getMe", None)


def _set_my_settings(root: str, token: str, settings: dict[str, Any]) -> None:
    _call(root, token, "setMySettings", settings)


def _call(root: str, token: str, method: str, params: dict[str, Any] | None) -> dict[str, Any]:
    data = None if params is None else json.dumps(params).encode()
    request = urllib.request.Request(
        f"{root}/bot{token}/{method}", data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = json.loads(response.read())
    except Exception as exc:  # any (http.client's too, #397): the URL holds the token, so never the message
        raise MoveError(f"Telegram's {method} failed: {type(exc).__name__}") from None
    result = body.get("result") if isinstance(body, dict) and body.get("ok") else None
    if not isinstance(result, dict | bool):
        raise MoveError(f"Telegram's {method} failed")
    return result if isinstance(result, dict) else {}


def _botapi_ready(cfg: Config) -> bool:
    try:
        botapi.read_keys(cfg)
    except (botapi.BotApiError, OSError, ValueError):
        return False
    return botapi.binary(botapi.server_root(cfg)).exists()


def _botapi_up(cfg: Config) -> bool:
    import aiohttp

    async def probe() -> str:
        async with aiohttp.ClientSession() as session:
            return await botapi.probe(session, cfg, read_token(cfg))

    return asyncio.run(probe()) == "up"


def _gateway_installed(cfg: Config) -> bool:
    from ..host import reference
    from ..host import runtime as rt

    if cfg.host is None:
        return False
    return rt.Runtime(cfg.host.runtime_dir).openclaw_entry.exists() and reference.layout_of(cfg).config_path.exists()


def _uninstall(cfg: Config) -> None:
    macos.uninstall(instance=cfg.instance)
    macos.unload_gateway(instance=cfg.instance)  # without Core nobody gives the gateway messages


def _wait_running(cfg: Config, seconds: float) -> bool:
    from ..setup.steps import _wait_running as wait

    return wait(cfg, seconds)


def _account_models(cfg: Config) -> list[tuple[str, str]]:
    return host.available_models(cfg, reached=True, unasked=lambda why: print(f"move: {why}", flush=True))


@dataclass
class Deps:
    launchctl: Runner = macos._run
    old_root: Path = field(default_factory=lambda: Path.home() / ".openclaw")
    agents_dir: Path = field(default_factory=lambda: Path.home() / "Library" / "LaunchAgents")
    progress_path: Path | None = None  # setup's own record (`bot_username`); by default the install's setup.json
    uid: int | None = None
    get_me: Callable[[str, str], dict[str, Any]] = _get_me
    set_my_settings: Callable[[str, str, dict[str, Any]], None] = _set_my_settings
    import_vault: Callable[[Config, Path], object] = importer.run
    login: Callable[[Config], object] = host.login_device
    has_model_access: Callable[[Config], bool | None] = host.has_model_access
    models: Callable[[Config], list[tuple[str, str]]] = host.available_models
    # the preflight's: only a list the account gave now (#436, review of #445)
    account_models: Callable[[Config], list[tuple[str, str]]] = _account_models
    botapi_ready: Callable[[Config], bool] = _botapi_ready
    gateway_installed: Callable[[Config], bool] = _gateway_installed
    botapi_use: Callable[[Config], int] = lambda cfg: botapi.switch(cfg, "use", say=print)
    botapi_leave: Callable[[Config], int] = lambda cfg: botapi.switch(cfg, "leave", say=print)
    botapi_up: Callable[[Config], bool] = _botapi_up
    service_install: Callable[[Config, Path], object] = lambda cfg, path: macos.install(cfg, path, Path(sys.executable))
    service_uninstall: Callable[[Config], None] = _uninstall
    wait_running: Callable[[Config, float], bool] = _wait_running
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    sleep: Callable[[float], None] = time.sleep
    say: Callable[[str], None] = print


def old_root(cfg: Config, progress_path: Path | None = None) -> Path:
    """The old Klepa `setup --move-from` read (setup's record), else ~/.openclaw."""
    path = progress_path or program_root(cfg.instance) / "setup.json"
    try:
        answers = json.loads(path.read_text(encoding="utf-8")).get("answers", {})
    except (OSError, ValueError, AttributeError):
        answers = {}
    stored = answers.get("move_from") if isinstance(answers, dict) else None
    return Path(stored).expanduser() if isinstance(stored, str) and stored else Path.home() / ".openclaw"


def journal_path(cfg: Config) -> Path:
    return cfg.data_dir / "move-journal.json"


def _load_journal(cfg: Config) -> dict[str, Any]:
    path = journal_path(cfg)
    if not path.exists():
        return {"done": []}
    journal = json.loads(path.read_text(encoding="utf-8"))
    return journal if isinstance(journal, dict) and isinstance(journal.get("done"), list) else {"done": []}


def _rule(rule: dict[str, Any]) -> str:
    kind = str(rule.get("kind"))
    if kind == "yearly":
        return f"yearly {rule.get('day')}.{rule.get('month')}"
    if kind == "monthly":
        return f"monthly {rule.get('day')}"
    if kind == "days":
        return f"every {rule.get('every')} d"
    return kind


REPORT_PART = 4000  # Telegram takes 4096 characters a message


def _plain(item: object) -> str:
    """A left-out item as the owner reads it: `source: what (why)`, or the text it is."""
    if isinstance(item, dict):
        head = ": ".join(str(item[key]) for key in ("source", "what") if item.get(key))
        return f"{head} ({item['why']})" if item.get("why") else head or "?"
    return str(item)


def _parts(text: str) -> list[str]:
    """The text in messages Telegram takes, cut at line ends (a line longer than one is cut where it must be)."""
    parts: list[str] = []
    current = ""
    for line in text.splitlines():
        while len(line) > REPORT_PART:
            parts, current = ([*parts, current] if current else parts), ""
            parts.append(line[:REPORT_PART])
            line = line[REPORT_PART:]
        if current and len(current) + 1 + len(line) > REPORT_PART:
            parts.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    return [*parts, current] if current else parts


class _Move:
    def __init__(self, cfg: Config, config_path: Path, deps: Deps) -> None:
        self.cfg, self.config_path, self.deps = cfg, config_path, deps
        self.journal = _load_journal(cfg)
        self.old = OldKlepa.open(deps.old_root)
        self.uid = os.getuid() if deps.uid is None else deps.uid

    def save(self) -> None:
        write_private_json(journal_path(self.cfg), self.journal)

    def target(self, name: str) -> str:
        return f"gui/{self.uid}/{name}"

    def loaded(self, name: str) -> bool:
        return self.deps.launchctl(["launchctl", "print", self.target(name)]).returncode == 0

    def agents(self) -> list[str]:
        return [str(name) for name in self.journal.get("old_agents") or [GATEWAY_LABEL]]

    def token(self) -> str:
        token = self.old.token()
        if not token:
            raise MoveError("the old Klepa's bot token cannot be read")
        return token

    def bot_username(self) -> str:
        path = self.deps.progress_path or program_root(self.cfg.instance) / "setup.json"
        try:
            answers = json.loads(path.read_text(encoding="utf-8")).get("answers", {})
        except (OSError, ValueError, AttributeError):
            answers = {}
        username = answers.get("bot_username") if isinstance(answers, dict) else None
        if not isinstance(username, str) or not username:
            first = self._setup(f"--move-from {shlex.quote(str(self.old.root))}")
            raise MoveError(f"setup has not recorded the family bot ({path}): prepare the move first:\n{first}")
        return username

    def check_bot(self, token: str) -> None:
        username, expected = str(self.deps.get_me(CLOUD, token).get("username") or ""), self.bot_username()
        if username != expected:
            raise MoveError(f"the old Klepa's bot is @{username}, setup prepared @{expected}")

    # the steps, in STEPS order

    def _first_checks(self) -> dict[str, Any]:
        """What must hold before this install is touched at all, the sign-in included (review of #435, M1)."""
        move = movefile.load(self.cfg)
        if move.get("old") and Path(str(move["old"])).resolve() != self.old.root.resolve():
            raise MoveError(f"the move file is of the old Klepa at {move['old']}, not {self.old.root}")
        for part in ("core", "gateway"):
            if self.loaded(label(self.cfg.instance, part)):
                raise MoveError(f"{label(self.cfg.instance, part)} runs: this install must not run before the move")
        if not self.deps.gateway_installed(self.cfg):
            raise MoveError(
                f"the gateway is not installed: run {self.cfg.locale.command} host install --config "
                f"{self.cfg.locale.config_path}"
            )
        return move

    def preflight(self) -> None:
        move = self._first_checks()
        model = None if self.cfg.host is None else self.cfg.host.model
        if not model or self.deps.has_model_access(self.cfg) is not True:
            # signed in on an earlier run, but setup rewrote the config since or the sign-in lapsed: again, while the
            # old Klepa still answers (review of #435, I1/I2)
            self.deps.say("move: the sign-in or the model is gone since the last run: checking both again")
            self.login()
        self._account()
        problems = movefile.check(move, self.old, self.cfg, self.deps.clock())
        if problems:
            then = self.cfg.locale.run("move --check")
            raise MoveError("the move file is not ready: " + "; ".join(problems) + f"; then:\n{then}")
        again = movefile.changed(move, self.old.jobs())
        if again:  # their hand's entries give way to the rules' (the spec): said before anything stops
            self.deps.say(f"move: changed since the draft, mapped again by the rules: {', '.join(again)}")
        if not self.deps.botapi_ready(self.cfg):
            steps = "\n".join(self.cfg.locale.run(words) for words in ("botapi keys", "botapi install"))
            raise MoveError(f"the own Bot API server is not built or has no keys; run one after another:\n{steps}")
        if {member.telegram_id for member in self.cfg.members} != set(self.old.allowed_ids()):
            change = self._setup("--from old-members")
            raise MoveError(f"the members are not the people the old Klepa answers; run:\n{change}")
        workspace = self.old.workspace()
        if workspace is not None and self.cfg.documents_dir.resolve().is_relative_to(workspace.resolve()):
            raise MoveError("the documents folder is inside the old Klepa's workspace: choose another")
        self.check_bot(self.token())
        self.journal["old_agents"] = list(move["old_agents"])
        for agent in self.agents():
            if not self.loaded(agent):
                raise MoveError(f"{agent} is not loaded: the old Klepa must be running to be moved")
        tries = BUSY_SECONDS // BUSY_EVERY
        for attempt in range(tries + 1):
            busy = self.old.busy()
            if not busy:
                return
            if attempt == tries:
                raise MoveError(f"old_busy: the old Klepa is still busy ({', '.join(busy)}); try again later")
            if attempt == 0:
                self.deps.say(f"move: the old Klepa is busy ({', '.join(busy)}); waiting up to {BUSY_SECONDS} s")
            self.deps.sleep(BUSY_EVERY)

    def _account(self) -> None:
        """The account itself answers, not only a stored profile: a refresh token retired since the sign-in would
        leave the family silent at `start` (#436). A dead one is signed in again while the old Klepa still answers,
        and a model the account no longer offers is chosen again (review of #445)."""
        if self.cfg.host is None:
            raise MoveError(f"the config has no [host] table; run:\n{self._setup('--from model')}")
        offered = self._offered()
        if not offered:
            self.deps.say(
                f"move: the {self.cfg.host.provider} account does not answer, or its sign-in does not reach it any "
                "more: signing in again"
            )
            self.deps.login(self.cfg)
            offered = self._offered()
        if not offered:
            raise MoveError("the account still does not answer for the sign-in: check it, then run move again")
        if self.cfg.host.model not in dict(offered):
            self.deps.say(f"move: the account no longer offers {self.cfg.host.model}: choosing again")
            self._choose(dict(offered))

    def _offered(self) -> list[tuple[str, str]]:
        """The account's own list, asked twice: OpenClaw may not tell in time once (its state held, a slow refresh)."""
        for attempt in range(2):
            try:
                offered = list(self.deps.account_models(self.cfg))
            except Exception:
                offered = []
            if offered or attempt:
                return offered
            self.deps.sleep(ACCOUNT_RETRY_SECONDS)
        return []

    def stop_old(self) -> None:
        self.journal.setdefault("silent_from", self.deps.clock().isoformat())
        self.save()
        for agent in self.agents():
            self.deps.launchctl(["launchctl", "bootout", self.target(agent)])
            self.deps.launchctl(["launchctl", "disable", self.target(agent)])
        still = [agent for agent in self.agents() if self.loaded(agent)]
        for attempt in range(STOP_TRIES):  # bootout returns before launchd is done tearing down (#397)
            if not still:
                return
            if attempt == 2:
                self.deps.say(f"move: waiting for the old Klepa to stop (up to {STOP_TRIES} s)")
            self.deps.sleep(1)
            still = [agent for agent in still if self.loaded(agent)]
        if still:
            raise MoveError(f"{', '.join(still)} still loaded: stop it with launchctl bootout")

    def archive(self) -> None:
        workspace = self.old.workspace()
        if workspace is None or not workspace.is_dir():
            raise MoveError(f"the old Klepa's workspace is not there ({workspace}): is its drive mounted?")
        report = self.deps.import_vault(self.cfg, workspace)
        if isinstance(report, importer.Report):
            self.journal["imported"] = {
                "documents": report.originals_new + report.originals_known + report.originals_same,
                "documents_new": report.originals_new,
                "notes": report.notes_new + report.notes_changed + report.notes_same,
                "notes_new": report.notes_new + report.notes_changed,
                "not_imported": len(report.problems),
            }
            self.deps.say(
                f"move: originals {report.originals_new} new, {report.originals_known + report.originals_same} known;"
                f" notes {report.notes_new} new, {report.notes_changed} changed"
            )
            for problem in report.problems:
                self.deps.say(f"move: not imported: {problem.path} ({problem.reason})")

    def apply(self) -> None:
        move = movefile.load(self.cfg)
        now = self.deps.clock()
        try:
            entries = movefile.settle(move, self.old.jobs(), movefile.people(self.cfg), self.cfg.timezone, now)
        except movefile.Unsettled as exc:
            raise MoveError(f"jobs nobody settled: {', '.join(exc.names)}; settle them in the move file") from None
        with closing(db.connect(self.cfg.core_db_path)) as conn:
            db.migrate(conn)
            silent_from = datetime.fromisoformat(self.journal["silent_from"])
            applied = apply(self.cfg, conn, entries, move, self.old.sources(), now=now, silent_from=silent_from)
        self.journal["applied"] = {
            "reminders": [[name, who, rule, first.isoformat()] for name, who, rule, first in applied.reminders],
            "skipped": [list(item) for item in applied.skipped],
            "changed": applied.changed,
            "habits": applied.habits,
            "facts": applied.facts,
            "left_out": [_plain(item) for item in move["left_out"]],
        }

    def token_step(self) -> None:
        from ..setup.steps import _store_secret

        token = self.token()
        _store_secret(self.cfg.token_file, token)
        self.check_bot(read_token(self.cfg))

    def topics(self) -> None:
        token = self.token()
        if self.deps.get_me(CLOUD, token).get("has_topics_enabled") is True:
            return
        with contextlib.suppress(MoveError):  # refused is an answer too: the owner turns them on in BotFather
            self.deps.set_my_settings(
                CLOUD, token, {"has_topics_enabled": True, "allows_users_to_create_topics": False}
            )
        if self.deps.get_me(CLOUD, token).get("has_topics_enabled") is True:
            return
        self.deps.say("move: topics are off for the bot: in BotFather open the bot's settings and turn topics on")
        for _ in range(TOPICS_SECONDS // TOPICS_EVERY):
            self.deps.sleep(TOPICS_EVERY)
            if self.deps.get_me(CLOUD, token).get("has_topics_enabled") is True:
                return
        raise MoveError("topics are still off for the bot: turn them on in BotFather")

    def login(self) -> None:
        if self.cfg.host is None:
            raise MoveError(f"the config has no [host] table; run:\n{self._setup('--from model')}")
        self._first_checks()
        if self.deps.has_model_access(self.cfg) is not True:
            self.deps.login(self.cfg)
            self.deps.say(  # OpenClaw's own line after a sign-in alarms on the family's day (#406)
                "move: signed in. OpenClaw's note that its config is externally managed is expected: "
                "Klepa sets the model itself"
            )
        self._choose(dict(self.deps.models(self.cfg)))

    def _choose(self, offered: dict[str, str]) -> None:
        """The model: the old Klepa's own if the account offers it (by its id: openai-codex/<id> is openai/<id>),
        else the provider's first; written to the config and to setup's answers."""
        assert self.cfg.host is not None
        primary = self.old.primary_model() or ""
        mine = [key for key in offered if key.split("/", 1)[0] == self.cfg.host.provider]
        same = [key for key in mine if key.split("/", 1)[-1] == primary.split("/", 1)[-1]]
        candidates = same or mine
        choice = primary if primary in offered else (candidates[0] if candidates else None)
        if choice is None:
            raise MoveError(
                f"OpenClaw lists no {self.cfg.host.provider} model for the account yet: check its sign-in, "
                "then run move again"
            )
        try:
            set_model(self.config_path, choice)  # checked: a config that would not load is never written (#397)
        except ConfigError as exc:
            raise MoveError(f"the model {choice!r} cannot be used: {exc}") from None
        progress = self.deps.progress_path or program_root(self.cfg.instance) / "setup.json"
        if progress.exists():  # setup composes the config again from its answers: the model must be among them
            try:
                Progress(progress).set_answer("model", choice)
            except (OSError, ValueError):
                raise MoveError(
                    f"setup's answers ({progress}) cannot be read: fix or remove the file, then run move again"
                ) from None
        self.cfg = load_config(self.config_path)
        self.deps.say(f"move: the model is {choice}")

    def botapi(self) -> None:
        self.journal["botapi_at"] = self.deps.clock().isoformat()  # Telegram's 10 minutes count from the logOut
        if self.deps.botapi_use(self.cfg) != 0:
            raise MoveError("the bot did not move to the own Bot API server; see above")

    def start(self) -> None:
        self.deps.service_install(self.cfg, self.config_path)
        if not self.deps.wait_running(self.cfg, START_SECONDS):
            raise MoveError("Core started but its gateway is not RUNNING: see the logs, then run move again")
        if not self.deps.botapi_up(self.cfg):
            raise MoveError(f"the own Bot API server does not answer; see:\n{self.cfg.locale.run('botapi status')}")
        self.journal["running_at"] = self.deps.clock().isoformat()

    def _setup(self, words: str) -> str:
        named = f" --instance {self.cfg.instance}" if self.cfg.instance else ""
        return f"{self.cfg.locale.command} setup{named} {words}"

    def report(self) -> None:
        applied = self.journal.get("applied", {})
        none = self.cfg.locale.service_text("restore_none")
        names = {member.person_id: member.name for member in self.cfg.members}

        def lines(items: list[str]) -> str:
            return "\n".join(f"• {item}" for item in items) if items else none

        def per_person(counts: dict[str, int]) -> str:
            return ", ".join(f"{names.get(p, p)} {n}" for p, n in counts.items()) if counts else none

        reminders = [
            f"{name} → {', '.join(who)} · {_rule(rule)} · {datetime.fromisoformat(first):%d.%m %H:%M}"
            for name, who, rule, first in applied.get("reminders", [])
        ]
        skipped = [
            f"{name}: {why}" + (f" ({status})" if status else "") for name, why, status in applied.get("skipped", [])
        ]
        silent = datetime.fromisoformat(self.journal["running_at"]) - datetime.fromisoformat(
            self.journal["silent_from"]
        )
        counts = ("documents", "documents_new", "notes", "notes_new", "not_imported")
        imported = self.journal.get("imported", {})  # not in the journal of a move an older version began
        text = self.cfg.locale.service_text(
            "move_report",
            **{key: imported.get(key, "?") for key in counts},
            minutes=max(0, round(silent.total_seconds() / 60)),
            reminders=lines(reminders),
            skipped=lines(skipped),
            changed=", ".join(applied.get("changed", [])) or none,
            habits=per_person(applied.get("habits", {})),
            facts=per_person(applied.get("facts", {})),
            left_out=lines(applied.get("left_out", [])),
        )
        for line in text.splitlines():
            self.deps.say(line)
        owner = next(member for member in self.cfg.members if member.role == "owner")
        with closing(db.connect(self.cfg.core_db_path)) as conn:  # Core's service outbox sends it to the System tab
            outbox = Outbox(conn, None, EventLog(conn), bot="service")
            for number, part in enumerate(_parts(text), 1):
                key = f"move_report:{self.journal['moved_at']}" + ("" if number == 1 else f":{number}")
                outbox.enqueue_text(key, owner.telegram_id, part)


_SAID = (MoveError, OldKlepaError, movefile.MoveFileError, ApplyError, ConfigError)  # their message says it all


def run(cfg: Config, config_path: Path, deps: Deps) -> int:
    """The cut-over: 0 once every step is done; 1 when one failed, its name and what to do said."""
    move = _Move(cfg, config_path, deps)
    if move.journal.get("back_at"):
        deps.say(f"move: this install was moved back at {move.journal['back_at']}; it is not moved again")
        return 1
    if all(step in move.journal["done"] for step in STEPS):
        deps.say(f"move: done already, at {move.journal.get('moved_at')}")
        return 0
    move.journal.setdefault("moved_at", deps.clock().isoformat())
    for step in STEPS:
        if step in move.journal["done"]:
            continue
        deps.say(f"move: {step}")
        try:
            getattr(move, "token_step" if step == "token" else step)()
        except Exception as exc:  # any: the family may be silent, and the owner needs the way on
            move.save()
            deps.say(f"move: {step} failed: {exc if isinstance(exc, _SAID) else f'{type(exc).__name__}: {exc}'}")
            deps.say("move: fix that, then run the same command again: it goes on from this step")
            if "silent_from" in move.journal:  # anything may be stopped already, even a half-done stop_old (#397)
                deps.say(f"move: or bring the old Klepa back:\n{cfg.locale.run('move --back')}")
            return 1
        move.journal["done"].append(step)
        move.save()
    deps.say("move: done; the family's Klepa now runs here")
    return 0


def _when(value: object) -> datetime | None:
    """A time the journal keeps; None for one missing or spoiled by hand, which must not stop the way back."""
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return None
    return when if when.tzinfo is not None else None  # a hand edit with no offset cannot be compared


def _count(value: object) -> int:
    return value if isinstance(value, int) else 0


def back(cfg: Config, deps: Deps) -> int:
    """The emergency way back to the old Klepa: 0 when it was started again, 1 when a part needs a hand. Each part
    is tried on its own, and the old Klepa's agents are started whatever came before."""
    move = _Move(cfg, Path(), deps)
    now = deps.clock()
    failed = False

    def attempt(what: str, work: Callable[[], object]) -> object:
        nonlocal failed
        try:
            return work()
        except Exception as exc:
            failed = True
            deps.say(f"move: {what} failed: {type(exc).__name__}: {exc}")
            return None

    if "silent_from" not in move.journal:  # the journal names no stop (#397); it may be gone or remade, though
        if all(move.loaded(agent) for agent in move.agents()):
            deps.say("move: the old Klepa was never stopped and still runs: nothing to bring back")
            return 0
        deps.say("move: the journal names no stop, yet the old Klepa does not run: bringing it back")
    silent_from = _when(move.journal.get("silent_from"))  # it knows nothing since then, not since the first try
    if silent_from is not None and now - silent_from > timedelta(days=BACK_WARN_DAYS):
        deps.say(f"move: the move was more than {BACK_WARN_DAYS} days ago: the old Klepa knows nothing since")
    deps.say("move: stopping this install")
    attempt("stopping this install", lambda: deps.service_uninstall(cfg))
    if "botapi" in move.journal["done"] or "botapi_at" in move.journal:  # the bot is (or may be) on the own server
        if attempt("botapi leave", lambda: deps.botapi_leave(cfg)) != 0:
            failed = True
            deps.say(
                f"move: the bot may still be on the own Bot API server; to try again:\n{cfg.locale.run('move --back')}"
            )
        since = now - (_when(move.journal.get("botapi_at")) or now)  # unknown: the whole wait
        wait = timedelta(minutes=botapi.CLOUD_BACK_MINUTES) - since
        if wait > timedelta(0):  # the cloud refuses the bot until then, and the old Klepa would give up on it
            deps.say(f"move: Telegram gives the bot back to the cloud in {round(wait.total_seconds() / 60)} min")
            deps.sleep(wait.total_seconds())
    before = attempt("reading the old Klepa", move.old.delivered)
    for agent in move.agents():
        deps.launchctl(["launchctl", "enable", move.target(agent)])
        plist = deps.agents_dir / f"{agent}.plist"
        if deps.launchctl(["launchctl", "bootstrap", f"gui/{move.uid}", str(plist)]).returncode != 0:
            failed = True
            deps.say(f"move: {agent} did not start: launchctl bootstrap gui/{move.uid} {plist}")
    deps.say("move: in BotFather turn topics off for the bot, then write the old Klepa a message")
    answered = False
    if isinstance(before, int):
        for _ in range(BACK_SECONDS // BACK_EVERY):
            deps.sleep(BACK_EVERY)
            if _count(attempt("reading the old Klepa", move.old.delivered)) > before:
                answered = True
                deps.say("move: the old Klepa answered")
                break
    if not answered:
        failed = True
        deps.say(
            "move: the old Klepa has not answered: its ChatGPT sign-in may have lapsed; sign it in again with "
            "openclaw models auth login --provider openai --device-code"
        )
    move.journal["back_at"] = now.isoformat()
    move.save()
    return 1 if failed else 0
