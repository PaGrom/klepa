"""The agents' workspaces are never empty (#969; docs/architecture.md: Agents).

OpenClaw remembers for a day that an agent's workspace had something in it. While it finds it empty or gone, it runs no
turn there: a person's message gets a text of its own, which the plugin keeps from them, and a turn Core started ends
without a word to Core. A notes folder in it is enough, an empty one too, and OpenClaw needs no restart.

So Core makes that folder each time it prepares the gateway's files, and looks after it while the gateway runs, before
the ledger tells anybody that a message was lost. What OpenClaw refused meanwhile is run again, and the owner reads
whose notes are gone. So they do of notes deleted while Klepa was stopped: a small file beside a member's workspace,
`seen-m<k>`, says that Core has seen a note in it, until the owner is told of the loss. It is in no snapshot, so a
restore on a new Mac is no loss.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from ..events import EventLog
from ..notes import is_folder, names
from .ledger import LOOKBACK_SECONDS
from .turns import AGAIN, REPLAY_PREFIX, TurnRegistry

if TYPE_CHECKING:
    from ..alerts import Alerts

log = logging.getLogger("klepa_core")

REFUSED_SECONDS = 20.0  # a run started before the folder came back had its first prompt by now, or was refused
# what OpenClaw does not count (its `hasSkipBootstrapWorkspaceContentEvidence`)
_NOT_COUNTED = frozenset({".DS_Store", ".openclaw", "openclaw-workspace-state.json"})


def looks_empty(workspace: Path) -> bool:
    """Whether OpenClaw takes the workspace for empty or gone. An OSError when it cannot be read."""
    try:
        there = set(os.listdir(workspace)) - _NOT_COUNTED
    except FileNotFoundError:
        return True
    skills = workspace / "skills"
    if "skills" in there and is_folder(skills) and not any(is_folder(p.parent) for p in skills.glob("*/SKILL.md")):
        there.discard("skills")
    return not there


def make_notes_folder(workspace: Path) -> str | None:
    """A notes folder in the workspace, None when it is there; else what is wrong. Nothing is made behind a link."""
    try:
        workspace.mkdir(mode=0o700, exist_ok=True)
        if not is_folder(workspace):
            return "it is a link"
        if not os.path.lexists(workspace / "memory"):
            (workspace / "memory").mkdir(mode=0o700)
    except OSError as exc:
        return type(exc).__name__
    return None


def _has_notes(workspace: Path) -> bool:
    """A file is a note, though a forget took its last line. An OSError when it cannot be said: a closed folder, or a
    link, behind which the notes may stand."""
    if not os.path.lexists(workspace):
        return False
    if workspace.is_symlink() or (workspace / "memory").is_symlink():
        raise OSError("a link stands where a folder was")
    os.listdir(workspace)  # `names` takes what is closed for empty
    if is_folder(workspace / "memory"):
        os.listdir(workspace / "memory")
    return bool(names(workspace))


def _seen(workspace: Path) -> Path:
    return workspace.with_name(workspace.name.replace("workspace", "seen", 1))


class Workspaces:
    """`folders`: each agent's workspace. `people`: the name of the member an agent is of; the main agent has no notes
    about anybody."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        turns: TurnRegistry,
        folders: Mapping[str, Path],
        people: Mapping[str, str],
        alerts: Alerts,
        events: EventLog,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = conn
        self.turns = turns
        self.folders = folders
        self.people = people
        self.alerts = alerts
        self.events = events
        self.clock = clock
        self._mended: dict[str, float] = {}  # agent: since when its folder is back, while a refused run may be left
        self._warned: set[str] = set()
        self._marked: set[str] = set()

    def at_start(self) -> None:
        """Notes that went while Klepa was stopped, or whose loss could not be told: before the gateway's files are
        prepared, though an install may have put the folder back already. Core starts whatever happens here."""
        try:
            lost = []
            for agent in self.people:
                folder = self.folders[agent]
                with contextlib.suppress(OSError):  # what cannot be read is not gone
                    if os.path.lexists(_seen(folder)) and not _has_notes(folder):
                        lost.append(agent)
            self._mend({agent: folder for agent, folder in self.folders.items() if folder.parent.is_dir()})
            self._tell(lost)
        except Exception as exc:
            log.warning("the members' notes folders were not looked at: %s", type(exc).__name__)

    def mend(self) -> None:
        """Only while the gateway runs: before, a new member's workspace is not made yet."""
        now = self.clock()
        for agent, since in list(self._mended.items()):
            if now - since >= REFUSED_SECONDS and self._start_again(agent, since):
                del self._mended[agent]
        mended = self._mend(self.folders)
        self._tell([agent for agent in mended if agent in self.people and os.path.lexists(_seen(self.folders[agent]))])

    def _mend(self, folders: Mapping[str, Path]) -> list[str]:
        """The agents whose workspace was empty and has its folder again."""
        mended = []
        for agent, folder in folders.items():
            try:
                if not looks_empty(folder):
                    self._warned.discard(agent)
                    self._mark(agent, folder)
                    continue
                problem = make_notes_folder(folder)
            except OSError as exc:
                problem = type(exc).__name__
            if problem is not None:
                if agent not in self._warned:
                    self._warned.add(agent)
                    log.warning("the workspace of the agent %s cannot be mended: %s", agent, problem)
                continue
            self._warned.discard(agent)
            self.events.log("notes_folder_made", {"agent": agent})
            self._take_over(agent)
            self._mended[agent] = self.clock()
            mended.append(agent)
        return mended

    def _tell(self, agents: list[str]) -> None:
        """The mark goes only once the owner is told: until then the next start tells it."""
        if agents and self.alerts.raise_("notes_gone", people=", ".join(self.people[agent] for agent in agents)):
            for agent in agents:
                self._marked.discard(agent)
                with contextlib.suppress(OSError):
                    _seen(self.folders[agent]).unlink()

    def _mark(self, agent: str, folder: Path) -> None:
        if agent not in self.people or agent in self._marked:
            return
        with contextlib.suppress(OSError):  # not to be read now: the next look
            if _has_notes(folder):
                _seen(folder).touch(mode=0o600)
                self._marked.add(agent)

    def _take_over(self, agent: str) -> None:
        """The open texts no run was heard of: OpenClaw refused them, or has them still. As one from the plugin's spool,
        each is the replay's after a short wait, unless its run comes (`Replay.due`)."""
        now = self.clock()
        rows = self.conn.execute(
            "SELECT id, chat_id FROM host_message m WHERE kind = 'text' AND answered_at IS NULL AND missed_at IS NULL "
            "AND cancelled_at IS NULL AND joined_to IS NULL AND replayed_at IS NULL AND spooled_at IS NULL "
            "AND created_at > ? AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id)",
            (now - LOOKBACK_SECONDS,),
        ).fetchall()
        mine = [(now, row["id"]) for row in rows if self.turns.agents.of(row["chat_id"]) == agent]
        self.conn.executemany("UPDATE host_message SET spooled_at = ? WHERE id = ?", mine)

    def _start_again(self, agent: str, since: float) -> bool:
        """The turns Core started before the folder was back, and that never came to their prompt, are over: the file
        loop and the replay start each once more, under its second key. False while one may only stand behind another
        turn of its chat."""
        now, done = self.clock(), True
        rows = self.conn.execute(
            "SELECT r.run_id, r.chat_id, m.id, EXISTS (SELECT 1 FROM host_run o WHERE o.chat_id = r.chat_id "
            "AND o.prompt_built_at IS NOT NULL AND o.ended_at IS NULL AND o.expires_at > ? "
            "AND o.boot_id = r.boot_id) AS behind "
            "FROM host_run r JOIN host_message m ON m.id = r.host_message_id "
            "WHERE m.kind IN ('text', 'attachment') AND m.answered_at IS NULL AND m.missed_at IS NULL "
            "AND m.cancelled_at IS NULL AND r.run_id = ? || m.id AND r.prompt_built_at IS NULL AND r.ended_at IS NULL "
            "AND r.registered_at <= ? AND r.expires_at > ? "
            "AND NOT EXISTS (SELECT 1 FROM host_run s WHERE s.run_id = r.run_id || ?)",
            (now, REPLAY_PREFIX, since, now, AGAIN),
        ).fetchall()
        for row in rows:
            if self.turns.agents.of(row["chat_id"]) != agent:
                continue
            if row["behind"]:
                done = False
                continue
            self.turns.ended(row["run_id"])
            self.conn.execute("UPDATE host_message SET replayed_at = NULL WHERE id = ?", (row["id"],))
        return done
