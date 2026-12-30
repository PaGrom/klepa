"""The exam's stand itself (#730), on the real gateway with the scripted model: a dialogue is played as Telegram brings
it, and the next one starts from nothing. Runs like tests/test_gateway_live.py, with KLEPA_TEST_RUNTIME."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

import fakemodel
import keptgateway
from exam import dialogue, rounds, rounds_days_of, rounds_score, rounds_scripted, rounds_world, scripted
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


async def test_a_dialogue_is_played_in_both_places_and_the_next_starts_from_nothing(short_dir, monkeypatch):
    monkeypatch.setattr(gateway, "_run", rt._run)  # conftest keeps the plain tests from launchctl
    home, model = Home(short_dir / "home"), fakemodel.FakeModel()
    home.make(Path(RUNTIME))
    model.script = scripted.script
    await model.start()
    try:
        await keptgateway.drop()  # it starts gateways of its own, and each takes some 700 MB
        # two gateways start here, one after the other: never a third one beside two of the live suite's (#359)
        exam = Exam(home, "en", model, Budget(40), again=0, turn=keptgateway.turn_to_start)
        [first] = await played(exam, ["question_in_all_after_a_file_in_the_tab"])
        assert first.ok, [one for one in first.tries[0].verdicts if not one.ok]
        asked = len(model.requests)
        assert "NL-4512-77" in json.dumps([request.messages for request in model.requests])
        [offered] = await played(exam, ["asked_where_they_live_and_not_told"])  # #638: they take it with the button
        assert offered.ok, [one for one in offered.tries[0].verdicts if not one.ok]
        assert any("Which town do you live in?" in json.dumps(request.messages) + request.system
                   for request in model.requests[asked:])  # fmt: skip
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


async def test_four_days_of_the_looks_are_played_and_a_second_run_plays_none_again(short_dir, monkeypatch):
    """#638: each day is laid into Core's tables, one look goes over it, and what it came to is noted and held against
    the day's marks: a find that Telegram has, a silence, a look put off."""
    monkeypatch.setattr(gateway, "_run", rt._run)
    home, web, lines = Home(short_dir / "home"), rounds_world.Web(), []
    home.make(Path(RUNTIME))
    web.script = rounds_scripted.script
    names = ("picnic_rain", "ads_everywhere", "tickets_on_sale_soon", "nowhere_known_barbecue")
    days = [replace(day, plays=1) for day in rounds_days_of.load() if day.name in names]
    kept = rounds.Kept(short_dir / "rounds.json")
    reports: list[str] = []
    await web.start()
    try:
        await keptgateway.drop()
        for _ in range(2):
            await rounds.run(home, days, web, rounds.Guard(None), kept, reports.append, "a build", web,
                             turn=keptgateway.turn_to_start, free=True, say=lines.append)  # fmt: skip
    finally:
        await web.stop()
    rows = {row["day"]: row for row in kept.rows}
    found = {name: rounds_score.score(day, rows[name]) for day in days for name in [day.name]}
    assert {name: one.ok for name, one in found.items()} == dict.fromkeys(rows, True), json.dumps(
        [rows, [one.tool_results for one in web.requests]], indent=1
    )
    assert len(rows) == 4
    assert rows["nowhere_known_barbecue"]["find"]["sort"] == "home town"
    assert rows["nowhere_known_barbecue"]["asked"] == []
    assert rows["picnic_rain"]["find"]["state"] == "sent"
    assert rows["picnic_rain"]["find"]["told"] == ["picnic"]
    assert rows["tickets_on_sale_soon"]["asked"] == [["web_search", "Riverside festival tickets"]]
    assert "Home: Leipzig." in rows["ads_everywhere"]["picture"]
    looks = [one for one in web.requests if "# Klepa looks around" in one.system and not one.tool_results]
    assert len(looks) == 4  # the second run found nothing left to play
    assert "4 played, 0 to go" in reports[-1]
    assert home.label not in rt._run(["launchctl", "list"]).stdout
