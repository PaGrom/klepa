"""The wire form of Core's buttons: klepa:<id>, with bare ids from before the change still read (#273)."""

from klepa_core.buttons import PREFIX, button_id, callback_data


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
