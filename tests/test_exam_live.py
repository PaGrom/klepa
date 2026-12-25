"""The exam's stand itself (#730), on the real gateway with the scripted model: a dialogue is played as Telegram brings
it, and the next one starts from nothing. Runs like tests/test_gateway_live.py, with KLEPA_TEST_RUNTIME."""

from __future__ import annotations

import functools
import json
import os
from pathlib import Path

import pytest

import fakemodel
import keptgateway
from exam import dialogue, scripted
from exam.budget import Budget
from exam.run import Exam
from exam.stand import Home
from klepa_core.host import gateway
from klepa_core.host import runtime as rt

RUNTIME = os.environ.get("KLEPA_TEST_RUNTIME")
pytestmark = pytest.mark.skipif(not RUNTIME, reason="needs KLEPA_TEST_RUNTIME: an installed host runtime")


async def played(exam, names):
    await exam.run([dialogue.load(name, "en") for name in names])
    assert exam.stopped is None, exam.stopped
    return exam.results


async def test_a_dialogue_is_played_in_both_places_and_the_next_starts_from_nothing(
    short_dir, monkeypatch, tmp_path_factory
):
    monkeypatch.setattr(gateway, "_run", rt._run)  # conftest keeps the plain tests from launchctl
    home, model = Home(short_dir / "home"), fakemodel.FakeModel()
    home.make(Path(RUNTIME))
    model.script = scripted.script
    await model.start()
    try:
        await keptgateway.drop()  # it starts gateways of its own, and each takes some 700 MB
        # two gateways start here, one after the other: never a third one beside two of the live suite's (#359)
        turn = functools.partial(keptgateway.turn_to_start, tmp_path_factory.getbasetemp().parent)
        exam = Exam(home, "en", model, Budget(40), again=0, turn=turn)
        [first] = await played(exam, ["question_in_all_after_a_file_in_the_tab"])
        assert first.ok, [one for one in first.tries[0].verdicts if not one.ok]
        asked = len(model.requests)
        assert "NL-4512-77" in json.dumps([request.messages for request in model.requests])
        await played(exam, ["comment_before_its_photos"])
        later = json.dumps([[request.system, request.messages] for request in model.requests[asked:]])
        assert "Add this too" in later
        assert "4512" not in later
        assert "Policy.pdf" not in later
    finally:
        await model.stop()
    assert home.label not in rt._run(["launchctl", "list"]).stdout  # its gateway is gone with it
    asked_for = {request.human for request in model.requests}  # one turn asks more than once: a tool's answer too
    assert len(asked_for) <= exam.budget.total < 40  # no turn of the model is left out of the count
