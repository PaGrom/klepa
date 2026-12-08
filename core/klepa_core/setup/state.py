"""What the setup run has done and the answers it was given: never a secret (those live only in 0600 key files)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..watchdog import write_private_json

_SECRET = re.compile(r"token|secret|hash|password|key")


class Progress:
    def __init__(self, path: Path) -> None:
        self.path = path
        loaded: Any = json.loads(path.read_text()) if path.exists() else {}
        self._done: list[str] = list(loaded.get("done", [])) if isinstance(loaded, dict) else []
        self.answers: dict[str, Any] = dict(loaded.get("answers", {})) if isinstance(loaded, dict) else {}

    def done(self, step: str) -> bool:
        return step in self._done

    def mark(self, step: str) -> None:
        if step not in self._done:
            self._done.append(step)
        self._save()

    def set_answer(self, key: str, value: Any) -> None:
        if _SECRET.search(key) and not key.endswith("_file"):  # a path to a 0600 file is not the secret
            raise ValueError(f"{key} looks like a secret: secrets are never kept in the setup's progress")
        self.answers[key] = value
        self._save()

    def redo(self, step: str) -> None:
        """Forget one step, so the run does it again (`setup --from`); the steps after it keep what they did."""
        self._done = [done for done in self._done if done != step]
        self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_private_json(self.path, {"done": self._done, "answers": self.answers})
