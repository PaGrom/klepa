"""klepa__link_text (#737) and klepa__judge_lines (#1125): the one thing a run that reads a page can do, and nobody
else."""

import pytest

from helpers import MEMBER, reader_of
from klepa_core.host.tools import TOOLS, Caller, ToolRefused
from test_reader import box as box
from test_tools import NOW, issue, signed

ONLY = "a link's reader may only say what the page says"


class Links:
    def __init__(self, message):
        self.message, self.said, self.refuses = message, [], None

    def person_of(self, host_message_id):
        return "member" if host_message_id == self.message else None

    def say(self, host_message_id, text):
        if self.refuses is not None:
            raise self.refuses
        self.said.append((host_message_id, text))

    def judged(self, host_message_id, state, lines):
        self.said.append((host_message_id, state, lines))


@pytest.fixture
def job(box):
    peer = reader_of("personal:member")
    box.conn.execute(
        "INSERT INTO host_message(id, kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES (900, 'reading', ?, 900, ?, 1, 1)",
        (peer, peer),
    )
    box.conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) VALUES ('job-900', 'boot', ?, ?, ?, 900, ?, ?)",
        (peer, peer, NOW, NOW, NOW + 600),
    )
    box.links = Links(900)
    return box


def call(box, tool, params, run="job-900", call_id="c1"):
    return box.call(tool, signed(tool, params, run, call_id))


def test_it_gives_back_its_text(job):
    assert call(job, "link_text", {"text": "A bookcase."}) == {"status": "taken"}
    assert call(job, "link_text", {"text": ""}, call_id="c2") == {"status": "taken"}
    assert job.links.said == [(900, "A bookcase."), (900, "")]


def test_it_gives_back_what_it_judged(job):
    assert call(job, "judge_lines", {"state": "so", "lines": [1, 2]}) == {"status": "taken"}
    assert job.links.said == [(900, "so", [1, 2])]


def test_a_refusal_of_its_text_reaches_the_model(job):
    job.links.refuses = ToolRefused("Too long: at most 200 characters.", reason="link long")
    with pytest.raises(ToolRefused, match="at most 200") as refusal:
        call(job, "link_text", {"text": "x"})
    assert refusal.value.reason == "link long"


@pytest.mark.parametrize("tool", [tool.name for tool in TOOLS if tool.name not in ("link_text", "judge_lines")])
def test_it_can_call_nothing_else(job, tool):
    """Whatever the page talked it into, and whatever the plugin let through; before the parameters say anything."""
    with pytest.raises(ToolRefused) as refusal:
        call(job, tool, {"nonsense": 1})
    assert str(refusal.value) == ONLY


def test_it_sees_no_space_and_is_no_persons_turn(job):
    params = signed("link_text", {"text": "x"}, "job-900", "c1")
    caller = job._authorize("link_text", params["_klepa"], {"text": "x"})
    assert (caller.link, caller.spaces, caller.background, caller.person_id) == (900, (), True, "member")


@pytest.mark.parametrize("links", [None, Links(901)])
def test_a_job_whose_page_is_gone_may_do_nothing(job, links):
    job.links = links
    for number, tool in enumerate(("link_text", "search")):
        with pytest.raises(ToolRefused, match="this background turn is over"):
            call(job, tool, {}, call_id=f"c{number}")


KINDS = {
    "reading": ("ev-1", 1),
    "extraction": (1, "ev-1"),
    "week": 1,
    "nudge": 1,
    "look": 1,
    "reminder": 1,
    "arrange": (1, ("ev-1",)),
    "filing": (1, "ev-1", "shared", True),
}


@pytest.mark.parametrize("kind", [None, *KINDS])
def test_nobody_else_says_it(box, monkeypatch, kind):
    issue(box.conn, MEMBER, "run-1")
    if kind is not None:
        caller = Caller("run-1", "member", MEMBER, (), **{kind: KINDS[kind]})
        monkeypatch.setattr(box, "_authorize", lambda *asked: caller)
    with pytest.raises(ToolRefused, match="only a link's reader says it"):
        call(box, "link_text", {"text": "x"}, "run-1")
