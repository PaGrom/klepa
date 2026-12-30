"""#638: the way of a find to its person: when it waits, what keeps it back, and what is left of it afterwards."""

import asyncio
import json

import pytest

from helpers import OWNER
from klepa_core.rounds import run
from klepa_core.rounds.near import lately
from rounds_home import ZONE, at
from rounds_looking import looking as looking  # the fixture
from test_rounds_endings import LETTERS

TEXT = "Nothing is booked yet for the museum on Saturday, 2 January."


def state(looking):
    return looking.conn.execute("SELECT state, why FROM find ORDER BY id DESC LIMIT 1").fetchone()[:]


def sent(looking):
    return [
        (row["chat_id"], json.loads(row["payload"])["text"] if row["payload"].startswith("{") else row["payload"])
        for row in looking.conn.execute("SELECT * FROM outbound WHERE idempotency_key LIKE 'find:%'")
    ]


@pytest.fixture
async def found(looking):
    looking.item_id = looking.plan("museum with Emil", "2027-01-02", hour="11:00")
    await looking.begin()
    await looking.call("bring", 2, about=["1"], sort="missing", text=TEXT)
    looking.queue_row = looking.conn.execute("SELECT id FROM find").fetchone()[0]
    return looking


async def test_it_goes_out_once_its_run_is_over_and_once_only(found):
    assert found.sending.send_pending() == 0
    await found.end()
    assert found.sending.send_pending() == 1
    assert sent(found) == [(OWNER, TEXT)]
    assert state(found) == ("sent", None)
    assert found.sending.send_pending() == 0
    assert found.conn.execute("SELECT outbox_key FROM find").fetchone()[0] == f"find:{found.queue_row}"


async def test_its_own_mark_of_what_was_told_does_not_hold_it_back(found):
    found.conn.execute("UPDATE round_matter SET at = at + 1")  # as the clock goes on while it is written
    await found.end()
    assert found.sending.send_pending() == 1


async def test_one_that_cannot_be_sent_stops_nothing(found, monkeypatch):
    await found.end()
    monkeypatch.setattr(found.sending, "line", lambda source: 1 / 0)
    assert found.sending.send_pending() == 0
    assert state(found)[0] == "waiting"  # it may pass
    assert found.sending.send_pending() == 0
    assert state(found) == ("dropped", "failed")
    assert sent(found) == []


class Stop(BaseException):
    """Core is killed."""


async def test_a_stop_between_the_two_sends_it_once(found, monkeypatch):
    await found.end()
    real = found.sending._disclose
    monkeypatch.setattr(found.sending, "_disclose", lambda *args: (_ for _ in ()).throw(Stop()))
    found.conn.execute('UPDATE find SET source = \'{"sites": ["museum.example"], "modules": []}\'')
    with pytest.raises(Stop):
        found.sending.send_pending()
    assert sent(found) == []  # both or neither
    assert state(found) == ("waiting", None)
    monkeypatch.setattr(found.sending, "_disclose", real)
    assert found.sending.send_pending() == 1
    assert len(sent(found)) == 1


async def test_quiet_hours_and_a_talk_hold_it_up(found):
    await found.end()
    found.now[0] = at("2026-12-28 23:30")
    assert found.sending.send_pending() == 0
    found.now[0] = at("2026-12-29 08:30")
    found.says("good morning")
    assert found.sending.send_pending() == 0
    found.now[0] += 301
    found.conn.execute("UPDATE host_message SET answered_at = 1")
    assert found.sending.send_pending() == 1


async def test_a_third_of_a_day_waits(found, monkeypatch):
    await found.end()
    monkeypatch.setattr("klepa_core.rounds.send.enough", lambda *args: True)
    assert found.sending.send_pending() == 0
    assert state(found) == ("waiting", None)


@pytest.mark.parametrize(
    ("why", "change"),
    [
        ("off", "DELETE FROM round_pref"),
        ("off", "UPDATE round_pref SET on_since = 1e12"),
        ("done", "UPDATE item SET state = 'done'"),
        ("changed", "UPDATE item SET updated_at = 1e12"),
        ("gone", "UPDATE item SET space_id = 'personal:member', created_by = 'member'"),
        ("late", "UPDATE find SET until = 1"),
        ("late", "UPDATE find SET made_at = made_at - 86400"),
    ],
)
async def test_what_is_over_meanwhile_goes_nowhere(found, why, change):
    await found.end()
    found.conn.execute(change)
    assert found.sending.send_pending() == 0
    assert state(found) == ("dropped", why)
    assert sent(found) == []
    [came] = found.conn.execute("SELECT came FROM round_matter WHERE key LIKE 'item:%'").fetchall()
    assert came[0] == "looked"  # nobody was told


async def test_what_a_reminder_said_meanwhile(found):
    await found.end()
    number = found.reminder(found.item_id, "11:05")
    found.now[0] += 400
    found.conn.execute(
        "INSERT INTO reminder_firing(id, reminder_id, version, occurrence, due_at, state, created_at) "
        "VALUES (5, ?, 1, 'x', 1, 'sent', 1)",
        (number,),
    )
    found.sending.outbox.enqueue_text("reminder:5", OWNER, "Museum")
    found.conn.execute("UPDATE outbound SET created_at = '2026-12-28T10:06:00+00:00'")
    found.sending.send_pending()
    assert state(found) == ("dropped", "told")


async def test_what_was_forgotten_meanwhile(looking):
    key = looking.fact("Emil is allergic to walnuts", days_ago=60)
    looking.plan("cake for Emil", "2027-01-02")
    await looking.begin()
    looking.look.box.shown(looking.round, {"1": "item:1", "o1": f"fact:{key}"})
    looking.look._old[looking.round] = [f"fact:{key}"]
    await looking.call("bring", 2, about=["1", "o1"], sort="needed", text="Emil is allergic to walnuts: mind the cake.")
    await looking.end()
    looking.forget(key)
    looking.sending.send_pending()
    assert state(looking) == ("dropped", "gone")


async def letter(looking, **source):
    looking.plan("trip to Lisbon", "2027-01-14")
    looking.modules.install("owner", cls="read")
    looking.modules.says = LETTERS
    await looking.begin()
    await looking.demo()
    await looking.call("bring", 2, about=["77.352"], sort="changed", text="Your boat of 14 January does not go.")
    if source:
        looking.conn.execute("UPDATE find SET source = ?", (json.dumps(source),))
    await looking.end()


async def test_a_letter_they_read_themselves_meanwhile(looking):
    await letter(looking)
    looking.now[0] += 60
    looking.news.saw("owner", "demo", [("77.352", None)], None)
    looking.sending.send_pending()
    assert state(looking) == ("dropped", "read")


async def test_a_letter_of_a_module_they_took_off(looking):
    await letter(looking)
    looking.conn.execute("DELETE FROM module_person")
    looking.sending.send_pending()
    assert state(looking) == ("dropped", "gone")


async def test_cores_own_line_stands_under_it(looking):
    await letter(looking, modules=["demo"], new=True, sites=["boats.example"])
    looking.sending.send_pending()
    text = looking.cfg.locale.text
    line = text("find_from").format(source="boats.example, Demo")
    assert sent(looking) == [(OWNER, f"Your boat of 14 January does not go.\n\n{line}\n{text('find_new_sender')}")]


async def test_after_a_strangers_words_their_turns_are_held_as_after_a_record(looking):
    await letter(looking)
    looking.sending.send_pending()
    row = looking.conn.execute("SELECT person_id, tool, kind, item, space_id FROM disclosure_log").fetchone()
    assert row[:] == ("owner", "find", "record", "find:1", "personal:owner")


async def test_what_a_find_told_stands_in_the_next_picture_and_its_pick_is_told(found):
    found.conn.execute(
        "INSERT INTO round_pick(round_id, person_id, kind, ref, plan, plan_sha, state, at) "
        "VALUES (?, 'owner', 'item', ?, 'x', 'x', 'waiting', 1)",
        (found.round, str(found.item_id)),
    )
    await found.end()
    found.sending.send_pending()
    assert found.conn.execute("SELECT state FROM round_pick").fetchone()[0] == "told"
    [one] = [one for one in lately(found.conn, "owner", OWNER, found.now[0], ZONE) if one.came == "told"]
    assert one.key == f"item:{found.item_id}"
    found.now[0] += 3600
    assert "- 1: told by you, Monday" in await found.begin()


async def test_a_link_that_a_service_refused_again(looking):
    looking.sending.link_ended("owner", "Mail", "3:mail:1")
    looking.sending.link_ended("owner", "Mail", "3:mail:1")
    looking.sending.link_ended("nobody", "Mail", "3:mail:1")
    rows = looking.conn.execute("SELECT chat_id, payload FROM outbound").fetchall()
    assert [row[0] for row in rows] == [OWNER]
    assert "Mail" in rows[0][1]


async def test_the_loop_sends_first_then_queues_and_wakes_the_reader(monkeypatch):
    seen = []

    class Sends:
        def send_pending(self):
            seen.append("sent")

    class People:
        def tell_restored(self):
            seen.append("told")

    class Forgotten:
        def sweep(self):
            seen.append("swept")

    class Ticks:
        async def tick(self):
            seen.append("ticked")
            return 1

    async def pause(stop, seconds):
        stop.set()

    monkeypatch.setattr(run, "sleep_or_stop", pause)
    await run.keep(Ticks(), Sends(), People(), Forgotten(), lambda: seen.append("woken"), asyncio.Event())
    assert seen == ["told", "swept", "sent", "ticked", "woken"]
