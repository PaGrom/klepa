"""How the setup run asks: in a terminal one question at a time (questionary), or from flags and defaults (`--yes`,
tests). Secrets are typed hidden or piped in; never a flag."""

from __future__ import annotations

import getpass
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol

FLAGS = {"data_dir": "--data-dir", "documents_dir": "--documents-dir", "timezone": "--timezone", "model": "--model"}


class Missing(Exception):
    """A run without a terminal lacks an answer: names the flag, or stdin for a secret."""


class Asker(Protocol):
    def text(self, key: str, default: str | None) -> str: ...
    def secret(self, key: str) -> str: ...
    def choose(self, key: str, options: Sequence[str], default: str) -> str: ...
    def confirm(self, key: str, default: bool) -> bool: ...
    def say(self, line: str) -> None: ...


class Scripted:
    """Answers given up front: flags, `--yes` defaults, or a test's."""

    def __init__(self, answers: Mapping[str, Any], secrets: Mapping[str, str]) -> None:
        self.answers = dict(answers)
        self.secrets = dict(secrets)
        self.said: list[str] = []

    def text(self, key: str, default: str | None) -> str:
        value = self.answers.get(key, default)
        if value is None:
            raise Missing(f"no answer for {key}: give {FLAGS.get(key, '--' + key.replace('_', '-'))}")
        return str(value)

    def secret(self, key: str) -> str:
        if key not in self.secrets:
            raise Missing(f"no {key}: pipe it in on stdin")
        return self.secrets[key]

    def choose(self, key: str, options: Sequence[str], default: str) -> str:
        value = str(self.answers.get(key, default))
        if value not in options:
            raise Missing(f"{key} must be one of {', '.join(options)}")
        return value

    def confirm(self, key: str, default: bool) -> bool:
        return bool(self.answers.get(key, default))

    def say(self, line: str) -> None:
        self.said.append(line)


class Terminal:
    """A person at the terminal. `label(key)` gives each question's words in Klepa's language."""

    def __init__(self, label: Callable[[str], str]) -> None:
        import questionary  # the `setup` extra; only a terminal run needs it

        self.q = questionary
        self.label = label

    def _ask(self, question: Any) -> Any:
        answer = question.ask()  # None when the person pressed Ctrl-C
        if answer is None:
            raise KeyboardInterrupt
        return answer

    def text(self, key: str, default: str | None) -> str:
        return str(self._ask(self.q.text(self.label(key), default=default or "")))

    def secret(self, key: str) -> str:
        if not sys.stdin.isatty():
            return sys.stdin.readline().strip()
        return getpass.getpass(self.label(key) + " ")

    def choose(self, key: str, options: Sequence[str], default: str) -> str:
        choices = [self.q.Choice(self.label(f"{key}_{option}"), value=option) for option in options]
        return str(self._ask(self.q.select(self.label(key), choices=choices, default=default)))

    def confirm(self, key: str, default: bool) -> bool:
        return bool(self._ask(self.q.confirm(self.label(key), default=default)))

    def say(self, line: str) -> None:
        print(line, flush=True)
