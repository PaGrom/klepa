"""#969: an agent's workspace found empty while Klepa runs gets its notes folder back, and what OpenClaw refused there
meanwhile is run again."""

import dataclasses

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.agents import Agents
from klepa_core.host.replay import ENDED_GRACE_SECONDS, SPOOL_GRACE_SECONDS, Replay
from klepa_core.host.workspaces import REFUSED_SECONDS, TOLD_SECONDS, Workspaces, looks_empty
from test_file_turns import Stand as FileStand


class Alerts:
    def __init__(self):
        self.raised = []

    def raise_(self, name, **fields):
        self.raised.append((name, fields))
        return True


class Stand(FileStand):
    def __init__(self, core_db, tmp_path):
        super().__init__(core_db, tmp_path)
        self.host = tmp_path / "host"
        self.agents = self.turns.agents = Agents({OWNER: "m1", MEMBER: "m2"})
        self.folders = {name: self.host / f"workspace-{name}" for name in ("main", "m1", "m2")}
        for folder in self.folders.values():
            (folder / "memory").mkdir(parents=True)
        self.alerts = Alerts()
        self.runs = Replay(
            self.conn, self.intake, self.turns, self.journal, self.rpc, self.events, lambda: self.ready,
            lambda: self.boot, clock=self.clock, mono=self.mono,
        )  # fmt: skip
        self.workspaces = Workspaces(
            self.conn, self.turns, self.folders, {"m1": "Owner", "m2": "Member"}, self.alerts, self.events,
            clock=self.clock,
        )  # fmt: skip
        self.ledger.owes = self.runs.owes

    def lose(self, agent="m2", *, whole=False):
        (self.folders[agent] / "memory").rmdir()
        if whole:
            self.folders[agent].rmdir()

    def logged(self, kind="notes_gone"):
        return self.conn.execute("SELECT COUNT(*) FROM event_log WHERE kind = ?", (kind,)).fetchone()[0]

    async def ticks(self):
        await self.files.tick()
        await self.runs.tick()

    async def replayed(self, words):
        """A text whose turn Core itself starts, as a pressed quick answer's."""
        await self.text(words)
        assert await self.runs.press(5011)
        return int(self.conn.execute("SELECT id FROM host_message WHERE kind = 'text'").fetchone()[0])


@pytest.fixture
def stand(core_db, tmp_path):
    return Stand(core_db, tmp_path)


@pytest.mark.parametrize(
    ("there", "empty"),
    [
        ([], True),
        ([".DS_Store", ".openclaw/state.json", "openclaw-workspace-state.json", "skills/one/notes.txt"], True),
        (["MEMORY.md"], False),
        (["memory/2026-12-25.md"], False),
        (["skills/one/SKILL.md"], False),
        (["anything"], False),
    ],
)
def test_a_workspace_is_empty_when_openclaw_says_so(tmp_path, there, empty):
    """OpenClaw's own rule (`hasSkipBootstrapWorkspaceContentEvidence`): these it does not count."""
    for name in there:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("")
    assert looks_empty(tmp_path) is empty
    assert looks_empty(tmp_path / "gone") is True


def test_a_link_in_the_skills_counts_as_openclaw_counts_it(tmp_path):
    """It looks at the entry itself: a link is no folder there."""
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "SKILL.md").write_text("")
    one, two = tmp_path / "one", tmp_path / "two"
    (one / "skills").mkdir(parents=True)
    (one / "skills" / "linked").symlink_to(tmp_path / "elsewhere")
    two.mkdir()
    (two / "skills").symlink_to(one / "skills")
    assert (looks_empty(one), looks_empty(two)) == (True, False)


@pytest.mark.parametrize("whole", [False, True])
async def test_a_message_refused_in_an_empty_workspace_is_answered_after_all(stand, whole):
    """The member reads the answer and nothing else; the owner reads that the notes are gone, once."""
    stand.lose(whole=whole)
    await stand.text("hello")
    stand.workspaces.mend()
    assert (stand.folders["m2"] / "memory").is_dir()
    assert stand.alerts.raised == [("notes_gone", {"people": "Member"})]
    await stand.ticks()
    assert stand.calls == []  # OpenClaw may run it by itself now
    stand.later(SPOOL_GRACE_SECONDS)
    stand.workspaces.mend()
    await stand.ticks()
    assert [call["message"].splitlines()[-1] for call in stand.calls] == ["hello"]
    assert (len(stand.alerts.raised), stand.logged()) == (1, 1)


async def test_a_message_openclaw_runs_after_all_is_not_run_twice(stand):
    stand.lose()
    await stand.text("hello")
    stand.workspaces.mend()
    stand.turns.prompt_built("run-1", stand.boot, MEMBER, MEMBER)
    session = stand.agents.person_key(MEMBER)
    assert stand.turns.start("run-1", stand.boot, MEMBER, MEMBER, session, answers=11).registered
    stand.later(60)
    stand.workspaces.mend()
    await stand.ticks()
    assert stand.calls == []


async def test_a_message_that_is_nearly_given_up_is_no_miss(stand):
    from klepa_core.host.ledger import MISS_SECONDS

    await stand.text("hello")
    await stand.ticks()
    stand.ledger.sweep()
    stand.later(MISS_SECONDS)
    stand.lose()
    stand.workspaces.mend()
    assert stand.ledger.sweep() == 0


@pytest.mark.parametrize("busy", [False, True])
async def test_a_files_turn_refused_in_an_empty_workspace_is_started_once_more(stand, busy):
    """Core starts it itself, and OpenClaw's refusal of an accepted run reaches nobody. Not while another turn of the
    chat runs: this one may stand behind it."""
    stand.lose()
    await stand.photo()
    await stand.ticks()
    assert len(stand.calls) == 1
    stand.workspaces.mend()
    if busy:
        stand.turns.prompt_built("run-1", stand.boot, MEMBER, MEMBER)
        until = stand.clock() + 600
        stand.conn.execute("UPDATE host_run SET expires_at = ? WHERE run_id = 'run-1'", (until,))
    stand.later(REFUSED_SECONDS)
    stand.workspaces.mend()
    stand.later(ENDED_GRACE_SECONDS)
    await stand.ticks()
    if busy:
        assert len(stand.calls) == 1
        stand.turns.ended("run-1")
        stand.workspaces.mend()
        stand.later(ENDED_GRACE_SECONDS)
        await stand.ticks()
    first, second = (call["idempotencyKey"] for call in stand.calls)
    assert second == f"{first}-again"
    for _ in range(3):
        stand.later(REFUSED_SECONDS)
        stand.workspaces.mend()
        await stand.ticks()
    assert len(stand.calls) == 2


async def test_a_text_core_ran_itself_is_run_once_more(stand):
    """A press, or a text that waited."""
    row_id = await stand.replayed("hello")
    stand.lose()
    stand.workspaces.mend()
    stand.later(REFUSED_SECONDS)
    stand.workspaces.mend()
    stand.later(ENDED_GRACE_SECONDS)
    await stand.ticks()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{row_id}", f"replay-{row_id}-again"]


async def test_a_turn_that_reached_its_prompt_is_let_be(stand):
    row_id = await stand.replayed("hello")
    stand.turns.prompt_built(f"replay-{row_id}", stand.boot, MEMBER, MEMBER)
    stand.lose()
    for _ in range(3):
        stand.workspaces.mend()
        stand.later(REFUSED_SECONDS)
        await stand.ticks()
    assert len(stand.calls) == 1


async def test_another_members_messages_and_a_whole_workspace_are_let_be(stand):
    await stand.text("hello")
    stand.lose("m1")
    stand.workspaces.mend()
    assert stand.alerts.raised == [("notes_gone", {"people": "Owner"})]
    stand.later(60)
    stand.workspaces.mend()
    await stand.ticks()
    assert stand.calls == []


async def test_a_files_turn_whose_first_call_failed_too_is_started_once_more(stand):
    """The call for it failed, the next one under the same key met the empty workspace."""
    await stand.photo()
    stand.fail = True
    await stand.files.tick()
    stand.fail = False
    stand.lose()
    stand.later(ENDED_GRACE_SECONDS)
    await stand.files.tick()
    assert len(stand.calls) == 1
    stand.workspaces.mend()
    stand.later(REFUSED_SECONDS)
    stand.workspaces.mend()
    stand.later(ENDED_GRACE_SECONDS)
    await stand.files.tick()
    first, second = (call["idempotencyKey"] for call in stand.calls)
    assert second == f"{first}-again"


def test_a_folder_that_is_removed_again_and_again_is_not_told_every_time(stand):
    """A cleaning tool's work. Another member's loss is told all the same."""
    for _ in range(3):
        stand.lose("m1")
        stand.workspaces.mend()
        stand.later(30)
    stand.lose("m2")
    stand.workspaces.mend()
    assert [fields["people"] for _, fields in stand.alerts.raised] == ["Owner", "Member"]
    assert stand.logged() == 4
    stand.later(TOLD_SECONDS)
    stand.lose("m1")
    stand.workspaces.mend()
    assert len(stand.alerts.raised) == 3


def test_two_at_once_are_one_line_and_the_main_agents_folder_none(stand):
    """No notes about anybody stand in the main agent's workspace."""
    stand.lose("main")
    stand.workspaces.mend()
    assert (stand.folders["main"] / "memory").is_dir()
    assert (stand.alerts.raised, stand.logged()) == ([], 1)
    stand.lose("m1")
    stand.lose("m2")
    stand.workspaces.mend()
    assert stand.alerts.raised == [("notes_gone", {"people": "Owner, Member"})]


def test_a_workspace_that_cannot_be_mended_is_warned_of_once(stand, caplog):
    stand.lose("m1")
    stand.lose("m2")
    stand.folders["m1"].chmod(0o500)
    try:
        for _ in range(3):
            stand.workspaces.mend()
    finally:
        stand.folders["m1"].chmod(0o700)
    assert len([record for record in caplog.records if "m1" in record.getMessage()]) == 1
    assert stand.alerts.raised == [("notes_gone", {"people": "Member"})]


def test_notes_deleted_while_klepa_was_stopped_are_told_at_the_start(stand):
    """The gateway's files are prepared a moment later, and would put the folder back without a word."""
    stand.workspaces.mend()  # it saw them all, and Klepa stops
    stand.lose(whole=True)
    stand.workspaces.at_start()
    assert stand.alerts.raised == [("notes_gone", {"people": "Member"})]
    assert (stand.folders["m2"] / "memory").is_dir()
    stand.workspaces.at_start()
    assert len(stand.alerts.raised) == 1


def test_a_member_whose_notes_folder_was_never_seen_is_no_loss_at_the_start(stand):
    """A new member, a new Mac after a restore, or the first start of a Klepa that looks."""
    stand.lose(whole=True)
    stand.workspaces.at_start()
    assert (stand.alerts.raised, stand.logged(), stand.folders["m2"].exists()) == ([], 0, False)


def test_every_agent_of_the_installation_is_looked_after(core_db, tmp_path):
    from types import SimpleNamespace

    from klepa_core.app import _workspaces
    from klepa_core.host.reference import layout_of

    cfg, conn, _ = core_db
    cfg = dataclasses.replace(cfg, host=SimpleNamespace(runtime_dir=tmp_path))
    first, second, *_ = cfg.members
    turns = SimpleNamespace(agents=Agents({first.telegram_id: "m1", second.telegram_id: "m2"}))
    made = _workspaces(cfg, conn, turns, Alerts(), None)
    host = layout_of(cfg).workspace.parent
    assert made.folders == {
        "main": layout_of(cfg).workspace, "m1": host / "workspace-m1", "m2": host / "workspace-m2"
    }  # fmt: skip
    assert made.people == {"m1": first.name, "m2": second.name}
