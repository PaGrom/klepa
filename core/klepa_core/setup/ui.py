"""How the setup run asks: in a terminal one question at a time (questionary), or from flags and defaults (`--yes`,
tests). Secrets are typed hidden or piped in; never a flag."""

from __future__ import annotations

import getpass
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol

FLAGS = {
    "data_dir": "--data-dir",
    "documents_dir": "--documents-dir",
    "timezone": "--timezone",
    "model": "--model",
    "chatgpt_model": "--chatgpt-model",
    "service_mode": "--service-bot",
    "move_owner": "--move-owner",
    "locale": "--locale",
}


class Missing(Exception):
    """A run without a terminal lacks an answer: names the flag, or stdin for a secret."""


class Asker(Protocol):
    def text(self, key: str, default: str | None) -> str: ...
    def secret(self, key: str) -> str: ...
    def choose(
        self, key: str, options: Sequence[str], default: str | None, *, names: Mapping[str, str] | None = None
    ) -> str: ...
    def confirm(self, key: str, default: bool) -> bool: ...
    def say(self, line: str) -> None: ...


class Scripted:
    """Answers given up front: flags, `--yes` defaults, or a test's."""

    def __init__(
        self,
        answers: Mapping[str, Any],
        secrets: Mapping[str, str],
        *,
        read_secret: Callable[[str], str] | None = None,
        echo: bool = False,
    ) -> None:
        self.echo = echo  # `--yes`: what the run says goes to the terminal too
        self.answers = dict(answers)
        self.secrets = dict(secrets)
        self.read_secret = read_secret
        self.said: list[str] = []

    def text(self, key: str, default: str | None) -> str:
        value = self.answers.get(key, default)
        if value is None:
            raise Missing(f"no answer for {key}: give {FLAGS.get(key, '--' + key.replace('_', '-'))}")
        return str(value)

    def secret(self, key: str) -> str:
        if key in self.secrets:
            return self.secrets[key]
        if self.read_secret is not None:
            return self.read_secret(key)
        raise Missing(f"no {key}: pipe it in on stdin")

    def choose(
        self, key: str, options: Sequence[str], default: str | None, *, names: Mapping[str, str] | None = None
    ) -> str:
        value = self.answers.get(key, default)
        if value is None:  # nothing is chosen for the person: the flag must say it
            raise Missing(f"no answer for {key}: give {FLAGS.get(key, '--' + key.replace('_', '-'))}")
        value = str(value)
        if value not in options:
            raise Missing(f"{key} must be one of {', '.join(options)}")
        return value

    def confirm(self, key: str, default: bool) -> bool:
        return bool(self.answers.get(key, default))

    def say(self, line: str) -> None:
        self.said.append(line)
        if self.echo:
            print(line, flush=True)


def secret_from_stdin(key: str) -> str:
    """`--yes`: the secrets come one per line on stdin, in the order the steps ask them."""
    if sys.stdin.isatty():
        raise Missing(f"no {key}: with --yes, pipe the secrets in on stdin, one per line")
    line = sys.stdin.readline().strip()
    if not line:
        raise Missing(f"no {key} on stdin")
    return line


class WithFlags:
    """A person at the terminal, except for what the command line already answered."""

    def __init__(self, inner: Asker, flags: Mapping[str, Any]) -> None:
        self.inner = inner
        self.flags = dict(flags)

    def text(self, key: str, default: str | None) -> str:
        return str(self.flags[key]) if key in self.flags else self.inner.text(key, default)

    def secret(self, key: str) -> str:
        return self.inner.secret(key)

    def choose(
        self, key: str, options: Sequence[str], default: str | None, *, names: Mapping[str, str] | None = None
    ) -> str:
        if key in self.flags:
            if self.flags[key] not in options:
                raise Missing(f"{key} must be one of {', '.join(options)}")
            return str(self.flags[key])
        return self.inner.choose(key, options, default, names=names)

    def confirm(self, key: str, default: bool) -> bool:
        return bool(self.flags[key]) if key in self.flags else self.inner.confirm(key, default)

    def say(self, line: str) -> None:
        self.inner.say(line)


# One mark that follows the arrows (#479): the pointer. questionary calls the default "selected" wherever the arrow is,
# and prompt_toolkit draws that in reverse video.
MENU_STYLE = [("selected", "noreverse"), ("pointer", "reverse")]


class Terminal:
    """A person at the terminal. `label(key)` gives each question's words in the Mac's language."""

    def __init__(
        self,
        label: Callable[[str], str],
        *,
        pastes: Mapping[str, Callable[[], str]] | None = None,
        input: Any = None,
        output: Any = None,
    ) -> None:
        import questionary  # the `setup` extra; only a terminal run needs it

        self.q = questionary
        self.label = label
        self.io = {key: value for key, value in (("input", input), ("output", output)) if value is not None}
        self.pastes = dict(pastes or {})  # secrets a display may break into lines: read whole, never shown

    def _ask(self, question: Any) -> Any:
        answer = question.ask()  # None when the person pressed Ctrl-C
        if answer is None:
            raise KeyboardInterrupt
        return answer

    def text(self, key: str, default: str | None) -> str:
        return str(self._ask(self.q.text(self.label(key), default=default or "", **self.io)))

    def secret(self, key: str) -> str:
        if key in self.pastes:
            return self.pastes[key]()
        if not sys.stdin.isatty():
            return sys.stdin.readline().strip()
        return getpass.getpass(self.label(key) + " ")

    def choose(
        self, key: str, options: Sequence[str], default: str | None, *, names: Mapping[str, str] | None = None
    ) -> str:
        shown = names or {}
        choices = [
            self.q.Choice(shown.get(option) or self.label(f"{key}_{option}"), value=option) for option in options
        ]
        style = self.q.Style(MENU_STYLE)
        return str(self._ask(self.q.select(self.label(key), choices=choices, default=default, style=style, **self.io)))

    def confirm(self, key: str, default: bool) -> bool:
        return bool(self._ask(self.q.confirm(self.label(key), default=default, **self.io)))

    def say(self, line: str) -> None:
        print(line, flush=True)
