"""The setup run (installer design, section 3): one question at a time, to a running Klepa.

`klepa_core setup` asks where to keep things, what to call this Klepa, the bots' tokens and who is in the family,
then installs and starts it. It remembers what is done in `<data_dir>/setup.json` (never a secret), so a run that
stopped goes on where it was; `--from STEP` does a step again.
"""

from __future__ import annotations

import argparse
import sys

STEP_NAMES = ("checks", "folders", "bot", "members", "service-bot", "model", "reading", "botapi", "paper", "start")


def run(args: argparse.Namespace) -> int:
    """The whole setup run; its steps land in the next commits."""
    print("klepa-core: setup is not ready yet", file=sys.stderr)
    return 2
