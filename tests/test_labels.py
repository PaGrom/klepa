"""A record's name, the person's own words (part c of #137, 2026-12-06): asked for every archive, kept on the record,
found by search."""

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.tools import ToolRefused
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)
from test_tools import store


def test_a_label_from_the_persons_message_is_kept_and_found(mem):  # noqa: F811
    store(mem[0].conn, "ev-zip", "owner", "2026-11-28.zip", caption=None)
    turn(mem, OWNER, "run-1", "call it Dacha photos 2021", 10)
    assert call(mem, "label_record", {"id": "ev-zip", "label": "Dacha photos 2021"})["status"] == "labelled"
    assert mem[0].conn.execute("SELECT label FROM evidence WHERE id = 'ev-zip'").fetchone()[0] == "Dacha photos 2021"
    turn(mem, OWNER, "run-2", "send me the dacha archive", 11)
    found = call(mem, "search", {"query": "dacha photos"}, run_id="run-2")
    assert [record["id"] for record in found["results"]] == ["ev-zip"]
    assert found["results"][0]["label"] == "Dacha photos 2021"
    assert call(mem, "get", {"id": "ev-zip"}, run_id="run-2")["label"] == "Dacha photos 2021"


def test_a_label_not_in_the_persons_message_is_refused(mem):  # noqa: F811
    store(mem[0].conn, "ev-zip", "owner", "a.zip", caption=None)
    turn(mem, OWNER, "run-1", "what is in it?", 10)
    with pytest.raises(ToolRefused, match="person's own words"):
        call(mem, "label_record", {"id": "ev-zip", "label": "Holiday 2019"})
    assert mem[0].conn.execute("SELECT label FROM evidence WHERE id = 'ev-zip'").fetchone()[0] is None


def test_another_members_personal_record_cannot_be_labelled(mem):  # noqa: F811
    store(mem[0].conn, "ev-zip", "owner", "a.zip", private=True, caption=None)
    turn(mem, MEMBER, "run-1", "name it Mine", 10)
    with pytest.raises(ToolRefused, match="no such record"):
        call(mem, "label_record", {"id": "ev-zip", "label": "Mine"})


def test_a_label_is_short_and_one_line(mem):  # noqa: F811
    store(mem[0].conn, "ev-zip", "owner", "a.zip", caption=None)
    long = "x" * 101
    turn(mem, OWNER, "run-1", long, 10)
    with pytest.raises(ToolRefused, match="100"):
        call(mem, "label_record", {"id": "ev-zip", "label": long})


def press(mem, chat, run_id, label, message_id):  # noqa: F811
    """The person presses a quick answer: their message is the button's text (answers.py)."""
    from test_memory_tools import NOW, SEQ

    box, queue, journal = mem
    update = next(SEQ)
    box.outbox.enqueue_text("k", chat, "How should I name it?")
    box.conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, 'k', ?)",
        (f"b{update}", f"answer:{label}", chat, NOW + 3600),
    )
    journal.append_batch([{"update_id": update, "callback_query": {
        "id": "cb", "data": f"b{update}", "from": {"id": chat},
        "message": {"message_id": message_id - 1, "chat": {"id": chat}}}}], "t")  # fmt: skip
    queue.enqueue(update, chat, message_id, chat, 1)
    host_message = box.conn.execute(
        "SELECT id FROM host_message WHERE chat_id = ? AND message_id = ?", (chat, message_id)
    ).fetchone()[0]
    box.conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) VALUES (?, 'boot', ?, ?, ?, ?, ?, ?)",
        (run_id, chat, chat, NOW, host_message, NOW, NOW + 600),
    )


def test_a_pressed_guess_names_the_record(mem):  # noqa: F811
    """The final review's C1: the designed flow is a guess offered as a button and pressed."""
    store(mem[0].conn, "ev-zip", "owner", "a.zip", caption=None)
    press(mem, OWNER, "run-1", "Holiday 2019", 20)
    assert call(mem, "label_record", {"id": "ev-zip", "label": "Holiday 2019"})["status"] == "labelled"


@pytest.mark.parametrize("label", ["o", "cat", "duca", "!!"])
def test_a_label_is_whole_words_of_the_message(mem, label):  # noqa: F811
    store(mem[0].conn, "ev-zip", "owner", "a.zip", caption=None)
    turn(mem, OWNER, "run-1", "what is the education plan?", 10)
    with pytest.raises(ToolRefused):
        call(mem, "label_record", {"id": "ev-zip", "label": label})
