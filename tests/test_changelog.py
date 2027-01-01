"""CHANGELOG.md, and its part that a release's notes carry (#1267)."""

from __future__ import annotations

import re
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

from klepa_core import __version__, changelog, whatsnew
from klepa_core.modules.builtin import BUILTINS
from klepa_core.modules.desk import SHIPPED

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "changelog_part.py"
CHANGELOG = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
part = runpy.run_path(str(SCRIPT))["part"]

SAMPLE = """# Changelog

## [0.4.10] - 2026-02-02

### Added
- Ten.

## [0.4.1] - 2026-02-01

## [0.3.1] to [0.3.9] - 2026-01-01

### Fixed
- Old.

[0.4.10]: https://example.com/10
"""


def test_a_versions_part_is_its_own_and_has_no_heading_and_no_links():
    assert part(SAMPLE, "0.4.10") == "### Added\n- Ten."


@pytest.mark.parametrize("version", ["0.4.1", "0.4.2", "0.4", "0.3.5"])
def test_a_version_without_a_word_of_its_own_is_refused(version):
    with pytest.raises(ValueError, match="does not say what is new"):
        part(SAMPLE, version)


def test_the_newest_part_is_of_the_version_of_this_code():
    assert part(CHANGELOG, __version__)
    assert re.findall(r"^## \[([\d.]+)\]", CHANGELOG, flags=re.MULTILINE)[0] == __version__


def test_the_newest_version_reaches_the_release_notes():
    newest = re.findall(r"^## \[([\d.]+)\]", CHANGELOG, flags=re.MULTILINE)[0]
    run = subprocess.run([sys.executable, str(SCRIPT), newest], cwd=ROOT, capture_output=True, text=True, check=True)
    assert run.stdout.startswith("### ")
    gone = subprocess.run([sys.executable, str(SCRIPT), "99.0.0"], cwd=ROOT, capture_output=True, text=True)
    assert gone.returncode == 1
    assert "99.0.0" in gone.stderr


def test_versions_stand_newest_first_and_each_has_its_link():
    heads = re.findall(r"^## \[([\d.]+)\]", CHANGELOG, flags=re.MULTILINE)
    numbers = [tuple(int(n) for n in v.split(".")) for v in heads]
    assert numbers == sorted(set(numbers), reverse=True)
    named = set(re.findall(r"\[(\d+\.\d+\.\d+)\](?!:)", CHANGELOG))
    linked = set(
        re.findall(r"^\[([\d.]+)\]: https://github\.com/PaGrom/klepa/releases/tag/v\1$", CHANGELOG, re.MULTILINE)
    )
    assert named == linked


# ---- what Klepa herself reads of it ----------------------------------------------------------------------------------
TOLD = """# Changelog

- No version.

## [0.4.1] to [0.4.3] - 2026-02-01 and 2026-02-02

### Added
- One for all.
- For who has both. <!-- needs: mail, web-search -->
- Cannot be read. <!-- needs mail -->
- Off until you turn it on. <!-- needs: owner or rounds -->

### Fixed
- An old fault.

## Unreleased

- Not yet.

[0.4.3]: https://example.com/3
"""


def test_klepa_reads_the_lines_with_their_version_day_and_whom_they_are_for():
    assert changelog.parse(TOLD) == [
        changelog.Line("0.4.3", "2026-02-02", "Added", "One for all.", ()),
        changelog.Line("0.4.3", "2026-02-02", "Added", "For who has both.", ({"mail"}, {"web-search"})),
        changelog.Line("0.4.3", "2026-02-02", "Added", "Off until you turn it on.", ({"owner", "rounds"},)),
        changelog.Line("0.4.3", "2026-02-02", "Fixed", "An old fault.", ()),
    ]


def test_a_line_is_for_who_has_all_it_needs():
    _, both, offer, old = changelog.parse(TOLD)
    assert old.is_for(lambda name: False)
    assert not both.is_for(lambda name: name == "mail")
    assert both.is_for(lambda name: name in {"mail", "web-search"})
    assert [offer.is_for(lambda name, has=has: name == has) for has in ("owner", "rounds", "mail")] == [
        True,
        True,
        False,
    ]


def test_every_line_can_be_told_and_names_only_what_klepa_knows():
    lines = changelog.parse(CHANGELOG)
    assert lines[0].version == __version__
    assert len(lines) == len(re.findall(r"^- ", CHANGELOG, flags=re.MULTILINE))
    known = {*changelog.NEEDS, *BUILTINS, *(folder.name for folder in SHIPPED.iterdir())}
    for line in lines:
        whatsnew.check(line)
        assert frozenset().union(*line.needs) <= known, line
        assert line.kind in {"Added", "Changed", "Fixed", "Security"}, line


def test_it_ships_with_the_code():
    """A wheel has it beside the code; a checkout finds its own."""
    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"CHANGELOG.md" = "klepa_core/CHANGELOG.md"' in project
    assert changelog.shipped().read_text(encoding="utf-8") == CHANGELOG
