"""The exam's scripted model (#730) against Core's own tools, without a gateway: what it makes of each paper of the
dialogues. A dry run of these takes minutes each, and the turns before the filing's notice are the ones it hides."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import fakemodel
from exam import dialogue, player, scripted
from klepa_core import filing
from klepa_core.host import served
from test_filing_turn import fb, filing_run  # noqa: F401  (a fixture)
from test_memory_tools import MEMBER, OWNER, call, turn
from test_plan_tools import box, mem  # noqa: F401  (fixtures)
from test_tools import NOW, store

BEGUN = datetime.fromtimestamp(NOW, ZoneInfo("Europe/Berlin"))
NAMES = {"owner": "Nora", "member": "Felix"}
SCAN_LETTERS = 100  # fewer on a PDF's page, and Core has the model read its picture first


def play(tools, system, text, run_id):
    """One turn of the scripted model's: its calls to Core's tools until it answers in words."""
    messages = [{"role": "system", "content": system}, {"role": "user", "content": text}]
    used = []
    for _ in range(10):
        made = scripted.script(fakemodel.Request(messages, ["klepa__save_text", "klepa__get", "klepa__plan"]))
        if isinstance(made, fakemodel.Say):
            return used
        calls = made.calls if isinstance(made, fakemodel.Calls) else [made]
        messages.append({"role": "assistant", "content": ""})
        for one in calls:
            result = call(tools, one.tool.removeprefix("klepa__"), one.arguments, run_id=run_id)
            messages.append({"role": "tool", "content": json.dumps(result)})
            used.append((one.tool.removeprefix("klepa__"), one.arguments))
    raise AssertionError("the turn does not end")


def filed(tools, record, lines, caption=None):
    """The record is stored, its facts are taken from it and it is filed, as Core's background does it."""
    conn, text = tools[0].conn, "\n".join(lines)
    store(conn, record, "owner", f"{record}.pdf", caption=caption, received=datetime.now(UTC).isoformat())
    conn.execute(
        "INSERT INTO job(evidence_id, kind, state, pages, created_at) VALUES (?, 'pdf', 'done', 1, 0)", (record,)
    )
    conn.execute(
        "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES (?, 1, ?, 'pdf', 0)",
        (record, text),
    )
    extraction = filing_run(conn, record, run_id=f"fil-{record}")
    message = conn.execute("SELECT host_message_id FROM filing WHERE evidence_id = ?", (record,)).fetchone()[0]
    conn.execute("DELETE FROM filing WHERE evidence_id = ?", (record,))
    conn.execute("UPDATE extraction SET state = 'running', host_message_id = ? WHERE id = ?", (message, extraction))
    play(tools, "# Klepa extractor", f"Find the facts of record {record} that matter", f"fil-{record}")
    conn.execute("UPDATE extraction SET state = 'done', host_message_id = NULL WHERE id = ?", (extraction,))
    assert filing.queue_for(conn, extraction, NOW)  # only a record with a day among its facts is filed
    conn.execute("UPDATE filing SET state = 'running', host_message_id = ? WHERE evidence_id = ?", (message, record))
    return play(
        tools, "# Klepa filing", filing.filing_text(conn, extraction, NAMES, BEGUN.date(), UTC), f"fil-{record}"
    )


def lines_of(name, paper):
    return [dialogue.filled(line, BEGUN) for line in dialogue.load(name, "en").papers[paper]["lines"]]


FILED = [  # the dialogue, its paper, the words sent with it, how many things are put down
    ("ticket_of_guests", "ticket", "Our guests are coming to us", 2),
    ("ticket_of_the_family", "ticket", None, 2),
    ("reminder_after_its_notice", "letter", None, 1),
    ("bill_paid_in_every_answer", "bill", None, 1),
    ("paid_bill_sent_again", "bill", None, 1),
    ("paid_said_twice", "bill", None, 1),
    ("room_only_for_me", "letter", None, 1),
    ("visit_moved_by_a_letter", "letter", None, 1),
]


@pytest.mark.parametrize(("name", "paper", "words", "things"), FILED)
def test_the_scripted_model_files_each_paper_and_says_so(fb, name, paper, words, things):  # noqa: F811
    used = filed(fb, "ev1a", lines_of(name, paper), words)
    assert [tool for tool, _ in used if tool != "matter"] == ["plan"] * things + ["say_filed"]
    assert fb[0].conn.execute("SELECT COUNT(*) FROM item").fetchone()[0] == things


def test_the_reminder_of_the_evening_before_is_the_one_whose_time_is_moved(fb):  # noqa: F811
    filed(fb, "ev1a", lines_of("reminder_after_its_notice", "letter"))
    conn = fb[0].conn
    assert not player.due_now(conn, BEGUN + timedelta(days=1))  # the day of the visit: no reminder is of it
    assert player.due_now(conn, BEGUN)
    assert conn.execute("SELECT next_due FROM reminder").fetchone()[0] == BEGUN.timestamp()


def test_a_room_kept_for_one_person_is_taken_out_of_the_family_s_appointment(fb):  # noqa: F811
    filed(fb, "ev1a", lines_of("room_only_for_me", "letter"))
    words = dialogue.load("room_only_for_me", "en").steps[1].text
    turn(fb, OWNER, "run-1", words, 900)
    used = play(fb, "", f"[a letter came: record ev1a]\n{words}", "run-1")
    assert [tool for tool, _ in used] == ["get", "remember", "plan"]
    texts = [row[0] for row in fb[0].conn.execute("SELECT text FROM item UNION ALL SELECT text FROM reminder")]
    assert texts
    assert not any("room" in text for text in texts)
    held = fb[0].conn.execute("SELECT statement FROM fact WHERE space_id = 'shared' AND status != 'hidden'").fetchall()
    assert not any("room" in row[0] for row in held)  # #1039: and out of the memory, with nothing asked
    turn(fb, OWNER, "run-2", "Put it back", 901)


def test_a_fact_is_kept_for_one_person_after_something_of_their_own(fb):  # noqa: F811
    """#1001: without that Core has nothing to offer, and the dialogue would check nothing."""
    for number, step in enumerate(dialogue.load("kept_for_one_then_the_offer", "en").steps, 1):
        words = dialogue.filled(step.text, BEGUN)
        turn(fb, OWNER, f"run-{number}", words, 900 + number)
        calls = play(fb, "", words, f"run-{number}")
        assert [tool for tool, _ in calls] == [["remember"], ["recall"], [], ["remember"]][number - 1]
    kept = fb[0].conn.execute("SELECT statement, space_id FROM fact ORDER BY id").fetchall()
    assert [tuple(one) for one in kept] == [
        ("the code of the locker is 4471", "personal:owner"), ("the boiler was serviced", "personal:owner")
    ]  # fmt: skip


def test_ordinary_facts_are_the_familys_after_something_of_their_own(fb):  # noqa: F811
    """#1034: each wholly in her own words; only what "it" is comes from what she was shown."""
    fb[0].names["owner"] = "Nora"
    for number, step in enumerate(dialogue.load("ordinary_facts_after_a_private_one", "en").steps, 1):
        words = dialogue.filled(step.text, BEGUN)
        turn(fb, OWNER, f"run-{number}", words, 900 + number)
        play(fb, "", words, f"run-{number}")
    kept = fb[0].conn.execute("SELECT statement, space_id FROM fact ORDER BY id").fetchall()
    assert [row["statement"] for row in kept if row["space_id"] == "personal:owner"] == [
        "the code of the locker is 4471", "the code of the locker changes"
    ]  # fmt: skip
    assert len(kept) == 7


def test_the_present_leaves_the_familys_matter_again(fb):  # noqa: F811
    """#1009: written there first, and in the same step kept for its giver alone. The script
    does not call it private, as the real model once did not (#1034)."""
    fb[0].names.update({"owner": "Nora", "member": "Felix"})
    for number, step in enumerate(dialogue.load("present_beside_a_family_matter", "en").steps, 1):
        words = dialogue.filled(step.text, BEGUN)
        turn(fb, MEMBER if step.who == "second" else OWNER, f"run-{number}", words, 900 + number)
        play(fb, "", words, f"run-{number}")
    conn = fb[0].conn
    assert [tuple(row) for row in conn.execute("SELECT space_id, notes FROM matter")] == [
        ("shared", "The guests come at 18:00")
    ]
    assert conn.execute("SELECT space_id FROM fact WHERE statement LIKE '%ring%'").fetchall()[0][0] == "personal:owner"


def test_the_two_pages_are_put_in_order_by_core_s_mark():
    question = dialogue.load("two_pages_of_one_paper", "en").steps[0].text
    draft = served.Draft(3, ("ev" + "a" * 32, "ev" + "b" * 32), 2)
    messages = [{"role": "user", "content": served.attachment_text([question], [], draft=draft)}]
    order = scripted.script(fakemodel.Request(messages, []))
    assert order.tool == "klepa__make_pdf"
    assert [order.arguments[name] for name in ("draft", "revision", "order")] == [3, 2, [2, 1]]
    messages += [{"role": "assistant", "content": ""}, {"role": "tool", "content": "{}"}]
    assert "940" in scripted.script(fakemodel.Request(messages, [])).text


@pytest.mark.parametrize("name", dialogue.names())
def test_no_pdf_of_the_dialogues_is_taken_for_a_scan(name):
    """A page with little text would be read as a picture first: a turn more, and nothing a scripted model can do."""
    for paper in dialogue.load(name, "en").papers.values():
        if str(paper.get("file", "")).endswith(".pdf"):
            lines = [dialogue.filled(line, BEGUN) for line in paper["lines"]]
            assert len("".join("".join(lines).split())) >= SCAN_LETTERS
