"""Every launchd label and the program folder are built in instance.py: a name written anywhere else would make two
Klepas on one Mac share an agent or a folder."""

import re
from pathlib import Path

import klepa_core

FIXED = re.compile(r"klepa\.(core|watchdog|gateway|botapi)\b|Application Support")
ALLOWED = {"instance.py"}


def test_no_hard_coded_labels_or_roots():
    root = Path(klepa_core.__file__).parent
    found = []
    for path in root.rglob("*.py"):
        if path.name in ALLOWED:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if FIXED.search(line) and not (path.name == "watchdog.py" and line.startswith("CORE_LABEL = ")):
                found.append(f"{path.relative_to(root)}:{number}: {line.strip()}")
    assert found == []


def test_every_service_hint_names_the_config():
    """`service uninstall|restart` without --config acts on the install the running Python comes from (#488): a hint
    without it, followed with another install's Python, would stop or restart the other Klepa."""
    root = Path(klepa_core.__file__).parent
    hint = re.compile(r"service (uninstall|restart)\b(?!.*--config)")
    found = [
        f"{path.relative_to(root)}:{number}"
        for path in root.rglob("*.py")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if hint.search(line) and not line.lstrip().startswith("#")
    ]
    assert found == []
