"""What the setup run says, in the Mac's language: data files `texts/<code>.toml`, one key per line.

A move's Klepa may speak another language: the `locale` answer (#414).
"""

from __future__ import annotations

import string
import tomllib
from importlib import resources
from typing import Any


def fields(line: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(line) if name}


class Texts:
    def __init__(self, code: str) -> None:
        source = resources.files("klepa_core.setup").joinpath("texts", f"{code}.toml")
        self.raw: dict[str, str] = tomllib.loads(source.read_text(encoding="utf-8"))

    def get(self, key: str, **values: Any) -> str:
        return self.raw[key].format(**values)

    def label(self, key: str) -> str:
        """A question's words for the terminal; a key without text is shown as itself."""
        return self.raw.get(f"ask_{key}", key)
