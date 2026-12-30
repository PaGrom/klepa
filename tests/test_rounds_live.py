"""Writing first (#638) as a family member meets it, on the REAL gateway with the scripted model: only where
KLEPA_TEST_RUNTIME names an installed runtime. The owner offers it, the member takes it, a look finds something, and
their presses and words go on from there."""

import asyncio
import contextlib
import json
import re
import time
from datetime import date, timedelta

import pytest

import fakemodel
from helpers import MEMBER, query, wait_until
from klepa_core import db, matters
from klepa_core.modules.desk import leave_request
from test_gateway_live import (  # noqa: F401 (two are fixtures)
    RUNTIME,
    channel_open,
    channel_readers_stand,
    events,
    fake_model,
    stand_args,
)

pytestmark = pytest.mark.skipif(not RUNTIME, reason="needs KLEPA_TEST_RUNTIME: an installed host runtime")
TEXT = "Nothing is booked yet for the ferry. Shall I put it down?"


async def test_a_member_is_offered_it_takes_it_and_answers_a_find(
    stand_args,  # noqa: F811
    fake_model,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr("klepa_core.rounds.clock.TALK_SECONDS", 0.0)
    monkeypatch.setattr("klepa_core.rounds.send.in_quiet_hours", lambda *of: False)
    monkeypatch.setattr("klepa_core.rounds.people.in_quiet_hours", lambda *of: False)
    monkeypatch.setattr("klepa_core.rounds.run.TICK_SECONDS", 1.0)

    def script(request):
        if "# Klepa knows where somebody is" in request.system:
            return fakemodel.Say("done") if request.tool_results else fakemodel.Call("klepa__places", {"lines": "-"})
        if "# Klepa looks around" in request.system:
            if request.tool_results:
                return fakemodel.Say("done")
            find = {"about": ["1"], "sort": "missing", "from": "family", "do": "put it down", "text": TEXT}
            return fakemodel.Call("klepa__bring", find)
        if request.human.endswith("what did you look at?") and not request.tool_results:
            return fakemodel.Call("klepa__module", {"tool": "rounds_mine", "args": '{"does": "show"}'})
        if request.tool_results:
            return fakemodel.Say("TOLD: " + request.tool_results[-1])
        return fakemodel.Say("OK")

    fake_model.script = script
    more = '\n[reader]\nday_notes = ["member"]\n'
    async with channel_readers_stand(stand_args, fake_model, tmp_path, more=more) as live:
        words = live.cfg.locale.text

        def message(text):
            return next((one for one in live.telegram.sent if text in one["params"].get("text", "")), None)

        async def press(label, text):
            await wait_until(lambda: message(text) is not None, timeout=60)
            found = message(text)
            keyboard = [button for row in found["params"]["reply_markup"]["inline_keyboard"] for button in row]
            data = next(button["callback_data"] for button in keyboard if button["text"] == label)
            live.telegram.press(MEMBER, found["message"], data)

        async def says(text, n):
            live.telegram.add_text(MEMBER, text)
            await wait_until(lambda: sum(request.human.endswith(text) for request in fake_model.requests) >= n)

        await channel_open(live)
        await says("Put down the ferry trip.", 1)
        assert "rounds_mine" not in fake_model.requests[-1].system  # nobody has it: nothing says there is such a thing
        leave_request(live.cfg.modules_dir, {"action": "on", "module": "rounds", "person": "member"})
        await press(words("rounds_on_button"), words("rounds_ask"))
        await wait_until(lambda: message(words("rounds_begun").partition("{")[0].strip()) is not None, timeout=60)
        with contextlib.closing(db.connect(live.cfg.core_db_path)) as conn:
            assert conn.execute("SELECT on_since FROM round_pref WHERE person_id = 'member'").fetchone()[0]
            matters.new_item(conn, space_id="shared", created_by="member", text="ferry trip", rule=None, todo=False,
                             on_date=date.today() + timedelta(days=5), kind="event", now=time.time())  # fmt: skip
            conn.execute("INSERT INTO round(person_id, slot, state, near_sha, queued_at) "
                         "VALUES ('member', 'x', 'queued', 'none', ?)", (time.time(),))  # fmt: skip
        await wait_until(lambda: message(TEXT) is not None, timeout=240)
        look = next(request for request in fake_model.requests if "# Klepa looks around" in request.system)
        assert "klepa__ask_town" in look.tools

        # the first button is their own word, in a turn that knows what it answers
        put = words("find_do_down")
        await press(put, TEXT)
        await wait_until(lambda: any(r.human.endswith(put) for r in fake_model.requests), timeout=90)
        turn = next(request for request in fake_model.requests if request.human.endswith(put))
        assert re.search(r"find:1, about i\d+", json.dumps([turn.system, turn.messages]))
        assert "rounds_mine" in json.dumps([turn.system, turn.messages])

        # the other asks what it was that they do not want, and Core notes it without a turn
        before = len(fake_model.requests)
        await press(words("find_not"), TEXT)
        await press(words("find_only_this"), words("find_what"))
        tastes = lambda: [tuple(row) for row in query(live.cfg, "SELECT kind FROM taste")]  # noqa: E731
        await wait_until(lambda: tastes() == [("matter",)], timeout=30)
        await asyncio.sleep(2)
        assert len(fake_model.requests) == before

        # and in words
        await says("what did you look at?", 2)
        told = next(request.tool_results[-1] for request in fake_model.requests
                    if request.human.endswith("what did you look at?") and request.tool_results)  # fmt: skip
        assert "found something" in told
        assert TEXT not in told
        assert "turn_refused" not in events(live.cfg)
