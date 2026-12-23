"""#494 part C (spec 5.3): the part of a member's turn prompt that comes after Core's instruction: a hint that
earlier notes are found with memory_search, the agent's MEMORY.md if one exists, and the names of the member's learned
skills, newest first. Core keeps its own instruction as the whole system prompt (no persona file, host path or
runtime line enters), so it composes this part itself. Masked by the adapter like everything Core hands over."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

BUDGET = 2000  # characters, apart from Core's instruction's own MAX_CHARS
HINT = (
    "Before a practical answer that may touch what this member told Klepa earlier (where a thing is, a code, a plan, "
    "who someone is), look first: klepa__recall for what Klepa knows, memory_search for the notes, and answer from "
    "what they return. "  # #525: a locked-out question got no look at memory
    "Earlier notes of this member are found with memory_search; read one with memory_get. A message that asks for a "
    "pre-compaction memory flush is OpenClaw's, not the person's: write what is worth keeping to the memory/ file it "
    "names, in stand-ins only, one thing a line; nothing of that run is sent."
)  # live (G8): OpenClaw runs its flush under the session's prompt, this part included
_READ_AT_MOST = BUDGET * 4  # bytes of MEMORY.md read: what could fit, with room for multi-byte letters


def _notes(workspace: Path) -> str:
    path = workspace / "MEMORY.md"
    if path.is_symlink() or not path.is_file():
        return ""
    with path.open("rb") as handle:
        return handle.read(_READ_AT_MOST).decode("utf-8", errors="ignore").strip()


def memory_part(workspace: Path, skills: Sequence[tuple[str, str]] = (), *, budget: int = BUDGET) -> str:
    """The part for one member's agent; `skills` are (name, description) of their applied learned skills, newest
    first. Cut to `budget` characters at a line's end; the heading and the hint always stay."""
    lines = ["# This member's memory", HINT]
    notes = _notes(workspace)
    if notes:
        lines += ["", "## Notes", *notes.splitlines()]
    if skills:
        lines += ["", "## Learned skills", *(f"- {name}: {description}" for name, description in skills)]
    kept: list[str] = []
    size = -1  # no newline before the first line
    for line in lines:
        if size + 1 + len(line) > budget:
            break
        kept.append(line)
        size += 1 + len(line)
    return "\n".join(kept)
