"""One Klepa among several on one Mac (the installer design, section 1).

A config's `instance` names it: its launchd agents and its program folder carry the name, so a real and a test Klepa
live side by side. Without a name an install keeps the names it always had. Every label and the program folder are
built here and nowhere else (a test keeps it so).
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

PROGRAMS_HOME = Path.home() / "Library" / "Application Support" / "Klepa"
Part = Literal["core", "watchdog", "gateway", "botapi", "upgrade"]
_NAME = re.compile(r"[a-z][a-z0-9-]{0,15}")
# A legacy install keeps its programs right in PROGRAMS_HOME: an instance named like one of them would share it. Nothing
# makes a `tessdata` any more, but an install from before stage 2c-2 may still have one there.
RESERVED = frozenset({"openclaw", "botapi", "tessdata", "python", "venv", "models", "uv", "klepa"})


def validate(name: object) -> str:
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError("must be a lowercase letter, then up to 15 lowercase letters, digits or '-'")
    if name in RESERVED:
        raise ValueError(f"'{name}' is the name of a program folder; choose another")
    return name


def label(name: str | None, part: Part) -> str:
    """A launchd label: `klepa.core` for the unnamed install, `klepa.<name>.core` for a named one."""
    return f"klepa.{part}" if name is None else f"klepa.{name}.{part}"


# The command for a text with no install at hand: the person fills in the name (#242).
GENERIC_COMMAND = '"$HOME/Library/Application Support/Klepa/<name>/klepa"'


def command(name: str | None) -> str:
    """The install's own command (install.sh writes it into its program folder), quoted for a shell line (#242)."""
    return shlex.quote(str(program_root(name) / "klepa"))


def program_root(name: str | None) -> Path:
    """Where an install keeps its programs (Python, venv, OpenClaw, the Bot API server)."""
    return PROGRAMS_HOME if name is None else PROGRAMS_HOME / name


def told(environ: Mapping[str, str], prefix: Path) -> str | None:
    """The install a command without --config acts on: the one whose `klepa` was typed (it says so, #501), else the
    one this Python runs from (a command written before that, or no command at all)."""
    name = environ.get("KLEPA_INSTANCE")  # unset by the command of a folder outside Klepa's
    if name == "":
        return None
    try:
        return validate(name)
    except ValueError:
        return running_from(prefix)


def running_from(prefix: Path) -> str | None:
    """The install whose program folder holds this Python's venv (`<home>/<name>/venv-*`): its name, or None for the
    unnamed install and for a Python from no install's folder. An install's own command runs its own venv (#488)."""
    try:
        folder, home = prefix.resolve().parent, PROGRAMS_HOME.resolve()
    except OSError:
        return None
    if folder.parent != home:
        return None
    try:
        return validate(folder.name)
    except ValueError:
        return None
