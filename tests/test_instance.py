import pytest

from klepa_core import instance


def test_legacy_labels_are_unchanged():
    assert instance.label(None, "core") == "klepa.core"
    assert instance.label(None, "gateway") == "klepa.gateway"
    assert instance.label(None, "watchdog") == "klepa.watchdog"
    assert instance.label(None, "botapi") == "klepa.botapi"


def test_named_labels_carry_the_name():
    assert instance.label("family", "watchdog") == "klepa.family.watchdog"
    assert instance.label("family", "core") == "klepa.family.core"


def test_program_root_per_instance():
    assert instance.program_root(None) == instance.PROGRAMS_HOME
    assert instance.program_root("family") == instance.PROGRAMS_HOME / "family"


def test_good_names_pass():
    assert instance.validate("family") == "family"
    assert instance.validate("test-2") == "test-2"


@pytest.mark.parametrize(
    "bad", ["Family", "1x", "", "a" * 17, "openclaw", "venv", "models", "uv", "klepa", "fa.mily", 3]
)
def test_bad_names_are_refused(bad):
    with pytest.raises(ValueError, match=r"must be|program folder"):
        instance.validate(bad)
