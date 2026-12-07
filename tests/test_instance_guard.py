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
