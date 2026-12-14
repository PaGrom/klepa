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
