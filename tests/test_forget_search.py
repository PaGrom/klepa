"""After a line left a note, that member's notes search is off until OpenClaw's index is proven to have lost it (#627;
host/forgetsearch.py). The gateway is the answers it would give to `memory.search`."""

import pytest

from klepa_core.events import EventLog
from klepa_core.forgetting import ASKED, SETTLE_SECONDS
from klepa_core.host.forgetsearch import ALERT_AFTER, FAST_FOR, FAST_SECONDS, SLOW_SECONDS, ForgetSearch
from test_forgetting import B, Stand

FRESH = {"agentId": "m1", "results": []}
STALE = {**FRESH, "stale": True, "warning": "Memory index has pending updates."}


def found(*lines, **more):
    results = [{"path": "MEMORY.md", "startLine": 1, "endLine": 2, "score": 0.4, "snippet": "\n".join(lines)}]
    return {**FRESH, "results": results, **more}


class Searching:
    def __init__(self, conn, host_dir):
        self.notes = Stand(conn, host_dir)
        self.forgetting, self.conn = self.notes.forgetting, conn
        self.answers, self.asked, self.raised = {}, [], []
        self.ready, self.now = True, 0.0
        self.search = ForgetSearch(
            self.forgetting, self.ask, lambda: self.ready, self.raised.append, EventLog(conn), mono=lambda: self.now
        )

    async def ask(self, agent, query):
        self.asked.append((agent, query))
        answer = self.answers.get(query, self.answers.get(agent, FRESH))
        if isinstance(answer, Exception):
            raise answer
        return answer

    def forget(self, text, note, agent="m1", **more):
        self.notes.note(agent, note)
        item = self.notes.words(text, **more)
        self.notes.look(text)
        return item

    async def tick(self, seconds=0.0):
        self.now += seconds
        self.notes.clock.now += seconds
        self.asked.clear()
        await self.search.tick()
        return list(self.asked)

    def off(self, agent="m1"):
        return self.forgetting.search_off(agent)

    def events(self, kind):
        return self.conn.execute("SELECT COUNT(*) FROM event_log WHERE kind = ?", (kind,)).fetchone()[0]


@pytest.fixture
def scene(core_db, tmp_path):
    _, conn, _ = core_db
    return Searching(conn, tmp_path / "host")


async def test_the_search_is_on_again_once_it_finds_the_line_no_more(scene):
    scene.forget("tea", "- likes tea\n- plums\n")
    assert await scene.tick() == []  # too fresh to be asked about
    assert await scene.tick(SETTLE_SECONDS) == [("m1", "- likes tea")]
    assert not scene.off()
    assert scene.events("notes_search_on") == 1
    assert await scene.tick(SLOW_SECONDS) == []


@pytest.mark.parametrize(
    "answer",
    [
        STALE,
        found("- plums", stale=True),
        found("- plums", "- likes tea"),
        found("  - likes tea  "),
        {**FRESH, "warning": "The memory index is being rebuilt."},
        {"agentId": "m1"},  # no results is no word that there are none
        {"agentId": "m1", "results": None},
        OSError("no gateway"),
        RuntimeError("refused"),
    ],
)
async def test_an_answer_that_proves_nothing_leaves_it_off(scene, answer):
    scene.forget("tea", "- likes tea\n- plums\n")
    scene.answers["m1"] = answer
    await scene.tick(SETTLE_SECONDS)
    assert scene.off()
    scene.answers.clear()
    await scene.tick(FAST_SECONDS)
    assert not scene.off()


async def test_a_line_that_holds_the_forgotten_one_is_another(scene):
    scene.notes.note("m1", "- tea\n- tea for Ann\n")
    scene.notes.words("tea")
    look = scene.notes.begin()
    scene.forgetting.name(look, [[1, 1, 1]])
    scene.notes.end(look)
    assert scene.notes.path("m1").read_text() == "- tea for Ann\n"
    scene.answers["m1"] = found("- tea for Ann")
    await scene.tick(SETTLE_SECONDS)
    assert not scene.off()


async def test_a_line_that_still_stands_in_a_note_may_be_found(scene):
    """The model named one of two equal lines."""
    scene.notes.note("m1", "- likes tea\n")
    scene.notes.note("m1", "- likes tea\n", "memory/2026-12-01.md")
    scene.notes.words("tea")
    look = scene.notes.begin()
    scene.forgetting.name(look, [[1, 1, 1]])
    scene.notes.end(look)
    scene.answers["m1"] = found("- likes tea")
    await scene.tick(SETTLE_SECONDS)
    assert not scene.off()


async def test_a_long_line_is_asked_about_and_known_by_its_beginning(scene):
    line = "- tea " + "x" * 900
    scene.forget("tea", f"{line}\n")
    scene.answers["m1"] = found(line[:700])
    assert await scene.tick(SETTLE_SECONDS) == [("m1", line[:ASKED])]
    assert scene.off()


async def test_a_stale_index_is_asked_about_one_line_and_a_fresh_one_about_each(scene):
    scene.forget("tea", "- tea one\n- tea two\n- tea three\n")
    scene.answers["m1"] = STALE
    assert len(await scene.tick(SETTLE_SECONDS)) == 1
    del scene.answers["m1"]
    scene.answers["- tea two"] = found("- tea two")
    assert len(await scene.tick(FAST_SECONDS)) == 3
    assert scene.off()
    assert await scene.tick(FAST_SECONDS) == [("m1", "- tea two")]  # the others are proven


async def test_an_equal_line_is_asked_about_once(scene):
    scene.forget("tea", "- tea\n- tea\n")
    assert len(await scene.tick(SETTLE_SECONDS)) == 1
    assert not scene.off()


async def test_each_members_search_is_their_own(scene):
    scene.notes.note("m1", "- tea\n")
    scene.notes.note("m2", "- tea\n")
    scene.notes.words("tea", space="shared")
    scene.notes.look("tea")
    scene.answers["m1"] = OSError("no gateway")
    assert sorted(await scene.tick(SETTLE_SECONDS)) == [("m1", "- tea"), ("m2", "- tea")]
    assert (scene.off("m1"), scene.off("m2")) == (True, False)


async def test_it_is_asked_often_for_a_minute_and_then_seldom(scene):
    scene.forget("tea", "- tea\n", asker=B, agent="m2")
    scene.answers["m2"] = STALE
    await scene.tick(SETTLE_SECONDS)
    assert await scene.tick(FAST_SECONDS / 2) == []
    assert await scene.tick(FAST_SECONDS / 2) != []
    await scene.tick(FAST_FOR)
    assert await scene.tick(FAST_SECONDS) == []
    assert await scene.tick(SLOW_SECONDS) != []


async def test_only_a_running_gateway_is_asked_and_its_absence_is_no_delay(scene):
    scene.forget("tea", "- tea\n")
    scene.answers["m1"] = STALE
    await scene.tick(SETTLE_SECONDS)
    scene.ready = False
    for _ in range(3):
        assert await scene.tick(ALERT_AFTER) == []
    scene.ready = True
    assert await scene.tick(FAST_SECONDS) != []
    assert scene.raised == []


async def test_the_owner_hears_of_a_search_that_stays_off(scene):
    scene.forget("tea", "- tea\n")
    scene.answers["m1"] = STALE
    await scene.tick(SETTLE_SECONDS)
    while scene.now < ALERT_AFTER:
        await scene.tick(SLOW_SECONDS)
        assert scene.raised == []
    await scene.tick(SLOW_SECONDS)
    assert set(scene.raised) == {"notes_search_off"}
    assert scene.off()  # still
    scene.answers.clear()
    await scene.tick(SLOW_SECONDS)
    assert not scene.off()


async def test_a_gateway_that_keeps_refusing_is_written_down_once(scene):
    scene.forget("tea", "- tea\n")
    scene.answers["m1"] = OSError("no gateway")
    await scene.tick(SETTLE_SECONDS)
    for _ in range(3):
        await scene.tick(SLOW_SECONDS)
    assert scene.events("notes_search_unproven") == 1
    scene.answers["m1"] = RuntimeError("refused")  # another fault
    await scene.tick(SLOW_SECONDS)
    assert scene.events("notes_search_unproven") == 2
    scene.answers.clear()
    await scene.tick(SLOW_SECONDS)
    scene.forget("plums", "- plums\n")
    scene.answers["m1"] = RuntimeError("refused")  # and a later forget's
    await scene.tick(SETTLE_SECONDS)
    assert scene.events("notes_search_unproven") == 3


async def test_only_what_was_found_is_compared(scene):
    """The answer also names its agent, its provider and its way of searching."""
    scene.forget("local", "local\n")
    scene.answers["m1"] = {**FRESH, "provider": "local"}
    await scene.tick(SETTLE_SECONDS)
    assert not scene.off()
