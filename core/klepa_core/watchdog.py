"""The watchdog (spec 9; docs/architecture.md: Watchdog): tells the owner when Core is down, hung or crash-looping.

It runs under its own launchd agent every five minutes, apart from Core, and imports only the standard library: a
Core that cannot even import still has a watchdog. Core leaves it a brief every 30 s (the heartbeat, where to send
and the texts, already in the family's language); the watchdog reads the brief, its own state and `launchctl print`,
sends with the service bot's sendMessage only (Core polls the updates) and restarts a hung Core once per outage. It
never opens Core's database and never writes the token anywhere.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BRIEF_NAME = "watchdog_brief.json"
STATE_NAME = "watchdog_state.json"
PLANNED_NAME = "watchdog_planned.json"  # when Core's runs ended in order (#161): a restart, never a crash
BRIEF_VERSION = 1
ALERT_KEYS = ("watchdog_down", "watchdog_hung_restarted", "watchdog_looping", "watchdog_back")
CORE_LABEL = "klepa.core"

DOWN_AFTER = 600.0  # no heartbeat this long is an outage (acceptance 12)
DOWN_REPEAT = 6 * 3600.0
LOOP_WINDOW = 1800.0
LOOP_RUNS = 3  # launchd's `runs` growing this much within the window is a crash loop (acceptance 27)
LOOP_REPEAT = 3600.0
# The watchdog's own previous round this long ago (launchd spaces them exactly 300 s apart): the Mac slept. Under
# DOWN_AFTER minus Core's beat, so a round that launchd runs at wake never takes a short sleep for a hang.
SLEEP_GAP = 450.0
SEND_TIMEOUT = 20.0

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]
# (url, chat_id, text), and thread= for the family bot's System tab: True sent, None refused (a 4xx), False no answer
Sender = Callable[..., bool | None]


@dataclass(frozen=True)
class Agent:
    """Core's launchd agent as `launchctl print` shows it."""

    loaded: bool
    pid: int | None
    runs: int | None


def parse_agent(returncode: int, stdout: str) -> Agent:
    """The service's own pid and runs: the first occurrences, since nested sections come later."""
    if returncode != 0:
        return Agent(False, None, None)
    values: dict[str, int] = {}
    for raw in stdout.splitlines():
        key, sep, value = raw.strip().partition(" = ")
        if sep and key in ("pid", "runs") and key not in values:
            try:
                values[key] = int(value.strip())
            except ValueError:
                continue
    return Agent(True, values.get("pid"), values.get("runs"))


@dataclass
class Decision:
    sends: list[str]
    restart: bool
    state: dict[str, Any]
    marks: dict[str, dict[str, Any]] = field(default_factory=dict)  # per send: what the state records once sent

    def commit(self, sent: set[str]) -> dict[str, Any]:
        """The new state, with only the sends that went out recorded: a failed one is tried again next round."""
        state = dict(self.state)
        for key in self.sends:
            if key in sent:
                state.update(self.marks.get(key, {}))
        return state


def decide(
    brief: dict[str, Any], state: dict[str, Any], agent: Agent, now: float, *, planned: Sequence[float] = ()
) -> Decision:
    """`planned`: when Core's runs ended in order (a restart asked for, an upgrade): no part of a crash loop."""
    s = dict(state)
    last = s.get("last_run")
    if not isinstance(last, (int, float)) or now - last > SLEEP_GAP or "awake_since" not in s:
        s["awake_since"] = now  # first round, or the Mac slept: the clock starts from waking up
    s["last_run"] = now
    sends: list[str] = []
    marks: dict[str, dict[str, Any]] = {}
    restart = False

    beat = float(brief.get("beat_at") or 0.0)
    restarted_at = s.get("restarted_at")
    if now - beat < DOWN_AFTER:  # the heartbeat is fresh: Core works
        if s.get("alerted"):
            sends.append("watchdog_back")
            marks["watchdog_back"] = {"alerted": False}
        s["restarted_at"] = None
        s["down_at"] = None
    elif now - float(s["awake_since"]) < DOWN_AFTER:
        pass  # just woke up: give Core its ten minutes, and keep what this outage already did
    else:
        down_at = s.get("down_at")
        if restarted_at is None and agent.loaded and agent.pid is not None:
            restart = True
            s["restarted_at"] = now
            sends.append("watchdog_hung_restarted")
            marks["watchdog_hung_restarted"] = {"alerted": True}  # down follows if the restart does not help
        elif restarted_at is not None and now - float(restarted_at) < DOWN_AFTER:
            pass  # give the restarted Core its ten minutes
        elif down_at is None or now - float(down_at) >= DOWN_REPEAT:
            sends.append("watchdog_down")
            marks["watchdog_down"] = {"down_at": now, "alerted": True}

    window = [w for w in s.get("window") or [] if now - float(w[0]) <= LOOP_WINDOW]
    if agent.runs is None:
        window = []
    else:
        if window and agent.runs < int(window[-1][1]):
            window = []  # the agent was loaded again: its counter started over
        window.append([now, agent.runs])
        looping_at = s.get("looping_at")
        since = float(window[0][0])
        orderly = sum(1 for at in planned if since < at <= now)
        if agent.runs - int(window[0][1]) - orderly >= LOOP_RUNS and (
            looping_at is None or now - float(looping_at) >= LOOP_REPEAT
        ):
            sends.append("watchdog_looping")
            marks["watchdog_looping"] = {"looping_at": now}  # "back" follows an outage, not a loop
    s["window"] = window
    return Decision(sends, restart, s, marks)


def _log(message: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"{stamp} watchdog: {message}", file=sys.stderr, flush=True)


def _run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), capture_output=True, text=True, check=False, timeout=60)


def send_to(send: Sender, url: str, chat_id: int, text: str, thread: object, mark: object) -> bool:
    """Into the System tab when the brief names one (one-bot mode); without it, or when the tab is gone (the owner
    deleted it, #232 M7), into the chat with the mark."""
    if isinstance(thread, int):
        sent = send(url, chat_id, text, thread=thread)
        if sent is not None:  # sent, or no answer: a timeout may have delivered it, so the next round tries again
            return bool(sent)
    return bool(send(url, chat_id, (mark if isinstance(mark, str) else "") + text))


def _send(url: str, chat_id: int, text: str, thread: int | None = None) -> bool | None:
    params: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if thread is not None:
        params["message_thread_id"] = thread
    body = json.dumps(params).encode()
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=SEND_TIMEOUT) as response:
            return response.status == 200 and json.loads(response.read()).get("ok") is True
    except urllib.error.HTTPError as exc:
        _log(f"send refused: HTTP {exc.code}")
        return None if 400 <= exc.code < 500 and exc.code != 429 else False
    except Exception as exc:  # the url holds the token: never log the exception's text
        _log(f"send failed: {type(exc).__name__}")
        return False


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        _log(f"{path.name} unreadable: {type(exc).__name__}")
        return None


def _brief(path: Path) -> dict[str, Any] | None:
    brief = _read_json(path)
    if brief is None:
        _log("no brief from Core yet")
        return None
    texts = brief.get("texts") if isinstance(brief, dict) else None
    if (
        not isinstance(brief, dict)
        or brief.get("version") != BRIEF_VERSION
        or not isinstance(brief.get("beat_at"), (int, float))
        or not isinstance(texts, dict)
        or not all(isinstance(texts.get(key), str) for key in ALERT_KEYS)
    ):
        _log("the brief is not one this watchdog reads")
        return None
    return brief


def planned_restarts(data_dir: Path, now: float) -> list[float]:
    """The orderly ends Core noted within the loop window."""
    loaded = _read_json(data_dir / PLANNED_NAME) if (data_dir / PLANNED_NAME).exists() else None
    if not isinstance(loaded, list):
        return []
    return [float(at) for at in loaded if isinstance(at, (int, float)) and now - float(at) <= LOOP_WINDOW]


def note_planned_restart(data_dir: Path, now: float | None = None) -> None:
    """Core's run ended in order, or the watchdog restarted it: the run launchd starts next is no crash."""
    moment = time.time() if now is None else now
    write_private_json(data_dir / PLANNED_NAME, [*planned_restarts(data_dir, moment), moment])


def write_private_json(path: Path, data: object) -> None:
    """Write JSON atomically, readable by the owner only."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as out:
            json.dump(data, out)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


STACK_WAIT = 2.0  # seconds for a hung Core to write its threads' stacks (#491) before it is restarted


def _round(
    brief_path: Path,
    state_path: Path,
    run: Runner,
    send: Sender,
    now: float,
    core: str = CORE_LABEL,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    loaded = _read_json(state_path)
    state: dict[str, Any] = loaded if isinstance(loaded, dict) else {}
    brief = _brief(brief_path)
    if brief is None:
        gap = now - state["last_run"] if isinstance(state.get("last_run"), (int, float)) else None
        if gap is None or gap > SLEEP_GAP:
            state["awake_since"] = now
        state["last_run"] = now
        write_private_json(state_path, state)
        return
    target = f"gui/{os.getuid()}/{core}"
    printed = run(["launchctl", "print", target])
    planned = planned_restarts(brief_path.parent, now)
    decision = decide(brief, state, parse_agent(printed.returncode, printed.stdout), now, planned=planned)
    if decision.restart:
        note_planned_restart(brief_path.parent, now)
        asked = run(["launchctl", "kill", "SIGUSR1", target])  # Core's faulthandler: what blocked it, to its error log
        if asked.returncode != 0:
            _log(f"Core's stack not asked for (launchctl exit {asked.returncode})")
        sleep(STACK_WAIT)
        result = run(["launchctl", "kickstart", "-k", target])
        _log(f"Core hung: restarted it (launchctl exit {result.returncode})")
    sent: set[str] = set()
    if decision.sends:
        sent = _deliver(brief, decision.sends, send)
    write_private_json(state_path, decision.commit(sent))


def _deliver(brief: dict[str, Any], keys: list[str], send: Sender) -> set[str]:
    chat_id = brief.get("chat_id")
    if not isinstance(chat_id, int):
        _log(f"no service chat bound: not sent: {', '.join(keys)}")
        return set()
    try:
        token = Path(str(brief.get("token_file"))).read_text().strip()
    except OSError as exc:
        _log(f"service bot token unreadable ({type(exc).__name__}): not sent: {', '.join(keys)}")
        return set()
    url = f"{str(brief.get('api_root')).rstrip('/')}/bot{token}/sendMessage"
    sent = set()
    for key in keys:
        if send_to(send, url, chat_id, brief["texts"][key], brief.get("thread"), brief.get("mark")):
            sent.add(key)
            _log(f"sent {key}")
        else:
            _log(f"not sent {key}: next round tries again")
    return sent


def main(
    argv: list[str] | None = None,
    *,
    run: Runner = _run,
    send: Sender = _send,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    parser = argparse.ArgumentParser(prog="watchdog")
    parser.add_argument("--brief", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    # Core's launchd label (instance.py); an agent written before instances has none and watches the unnamed Core
    parser.add_argument("--label", default=CORE_LABEL)
    args = parser.parse_args(argv)
    try:
        _round(args.brief, args.state, run, send, clock(), args.label, sleep)
    except Exception as exc:  # a round that fails is logged; launchd runs the next one anyway
        _log(f"round failed: {type(exc).__name__}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
