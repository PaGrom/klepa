"""What the setup run says, in the Mac's language: data files `texts/<code>.toml`, one key per line.

A move's Klepa may speak another language: the `locale` answer (#414).
"""

from __future__ import annotations

import shlex
import string
import tomllib
from importlib import resources
from typing import Any

from ..instance import GENERIC_COMMAND, command


def fields(line: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(line) if name}


class Texts:
    def __init__(self, code: str) -> None:
        source = resources.files("klepa_core.setup").joinpath("texts", f"{code}.toml")
        self.raw: dict[str, str] = tomllib.loads(source.read_text(encoding="utf-8"))
        self.klepa = GENERIC_COMMAND  # the install's own command, once setup knows the install (#242)
        self.instance = "<name>"

    def use_instance(self, name: str) -> None:
        self.klepa, self.instance = command(name), name

    def get(self, key: str, **values: Any) -> str:
        if "--config {config}" in self.raw[key]:  # a path to paste into a command line, not one named in a sentence
            values["config"] = shlex.quote(str(values["config"]))
        return self.raw[key].format(**({"klepa": self.klepa, "instance": self.instance} | values))

    def label(self, key: str) -> str:
        """A question's words for the terminal; a key without text is shown as itself."""
        return self.raw.get(f"ask_{key}", key)
