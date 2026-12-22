"""The wire form of Core's buttons: klepa:<id>, with bare ids from before the change still read (#273)."""

from datetime import UTC, datetime

import pytest

from klepa_core.buttons import DOUBLE_TAP_SECONDS, PREFIX, button_id, callback_data, used_lately


def test_callback_data_prefixes_the_id() -> None:
    assert PREFIX == "klepa:"
    assert callback_data("ab" * 16) == "klepa:" + "ab" * 16
    assert len(callback_data("ab" * 16).encode()) <= 64


def test_button_id_reads_new_and_old_forms() -> None:
    assert button_id("klepa:" + "ab" * 16) == "ab" * 16
    assert button_id("ab" * 16) == "ab" * 16


def test_button_id_odd_inputs() -> None:
    assert button_id(None) == ""
    assert button_id("klepa:") == ""
    assert button_id("klepa:klepa:x") == "klepa:x"  # one prefix only


def press_update(data: str) -> dict:
    chat = {"id": 111111, "type": "private"}
    return {"update_id": 1, "callback_query": {"id": "cb", "data": data, "from": {"id": 111111},
                                               "message": {"message_id": 5, "chat": chat}}}  # fmt: skip


def test_a_press_reads_the_row_id_in_either_form() -> None:
    from klepa_core.config import Member
    from klepa_core.gatekeeper.intake import classify

    members = {111111: Member("owner", 111111, "Owner", "owner")}
    assert classify(press_update("klepa:" + "ab" * 16), members).data == "ab" * 16
    assert classify(press_update("ab" * 16), members).data == "ab" * 16  # a button sent before the prefix


# ---- #377: a double tap on a button is one press ----
@pytest.mark.parametrize(
    ("used_at", "lately"),
    [
        (lambda now: str(now - 1), True),  # Core's clock, as reminders write it
        (lambda now: datetime.fromtimestamp(now - 1, UTC).isoformat(timespec="milliseconds"), True),
        (
            lambda now: datetime.fromtimestamp(now - 1, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            True,
        ),
        (lambda now: str(now - DOUBLE_TAP_SECONDS - 1), False),
        (lambda now: datetime.fromtimestamp(now - 60, UTC).isoformat(), False),
        (lambda now: None, False),
        (lambda now: "t", False),
        (lambda now: str(now + 3600), False),  # a clock set back: not "just now"
    ],
)
def test_a_button_used_seconds_ago_was_used_lately(used_at, lately):
    now = 1_800_000_000.0
    assert used_lately(used_at(now), now) is lately


def test_names_are_cut_only_when_the_text_has_no_room_for_their_list():
    """The one case left where a label is cut: long names, and a message with no room to number them."""
    from klepa_core.buttons import LABEL_ROOM, named_labels

    names = ["the electricity bill of the old flat", "the insurance of the family car for a year"]
    labels, lines = named_labels("✅ {text}", None, names, 10)
    assert lines == []
    assert all(len(label) <= LABEL_ROOM and label.endswith("…") for label in labels)
    assert named_labels("✅ {text}", None, names, 500) == (
        ["✅ 1", "✅ 2"],
        [f"{n}. {x}" for n, x in enumerate(names, 1)],
    )
