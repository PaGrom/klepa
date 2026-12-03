"""Stage 3c: the old Klepa's vault, read only (spec 13.3; the parity audit of 2026-12-03 lists its formats).

What comes over:
- originals: `raw/<who>/YYYY/MM/<file>`, each with its `<file>.source.md` (who sent it, when, which message, the space);
  a voice note whose audio the old Klepa no longer keeps comes as its `<audio>.transcript.md`;
- notes: `wiki/**/*.md`, `CRITICAL_FACTS.md` and the session summaries at the top of `memory/`.
Everything else stays: the staging copies in `media/`, whole chat transcripts and the model's diary, the old Klepa's own
system files (`USER.md` and `MEMORY.md` hold preferences for 3c-2), views, templates and logs. Nothing is written, and a
link is never followed: it is reported instead.
"""

from __future__ import annotations

import hashlib
import mimetypes
from dataclasses import dataclass
from pathlib import Path

_NOTES = ("wiki", "memory")  # folders whose notes come over: wiki/ entirely, memory/ only at its top
_ROOT_NOTES = ("CRITICAL_FACTS.md",)
_PHOTOS = frozenset({".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".gif"})
_VOICES = frozenset({".ogg", ".oga", ".opus", ".m4a", ".mp3", ".wav"})
SIDECAR = ".source.md"
TRANSCRIPT = ".transcript.md"


@dataclass(frozen=True)
class Original:
    path: str  # relative to the vault, with / separators
    file: Path
    sha256: str
    size: int
    name: str
    mime: str | None
    kind: str  # file, photo or voice
    received_at: str
    telegram_user_id: int | None
    message_id: int | None
    submitted_by: str | None
    scope: str


@dataclass(frozen=True)
class Note:
    path: str
    file: Path
    text: str
    sha256: str


@dataclass(frozen=True)
class Problem:
    path: str
    reason: str


def frontmatter(text: str) -> dict[str, str]:
    """The top-level `key: value` lines between the first two `---` lines; a key without a value (a list or a map
    below it) is left out, and quotes around a value are taken off."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    fields: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return fields
        if line[:1].isspace() or ":" not in line:
            continue
        key, _, value = line.partition(":")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key.strip() and value:
            fields[key.strip()] = value
    return {}  # no closing line: no frontmatter


def read(root: Path) -> tuple[list[Original], list[Note], list[Problem]]:
    """Everything that comes over, in a stable order, and what could not."""
    root = root.resolve()
    originals: list[Original] = []
    notes: list[Note] = []
    problems: list[Problem] = []
    raw = root / "raw"
    for path in sorted(raw.rglob("*")) if raw.is_dir() else []:
        relative = _relative(root, path)
        if path.is_symlink():
            problems.append(Problem(relative, "a link"))
            continue
        if not path.is_file() or path.name.startswith("."):
            continue
        if path.name.endswith(TRANSCRIPT):
            audio = path.with_name(path.name.removesuffix(TRANSCRIPT))
            if not audio.exists():  # the audio is gone: its transcript is what is left
                notes.append(_note(root, path))
            continue
        if path.name.endswith(".md"):
            continue
        original = _original(root, path)
        if isinstance(original, Problem):
            problems.append(original)
        else:
            originals.append(original)
    for path in _note_files(root, problems):
        notes.append(_note(root, path))
    return originals, notes, problems


def _note_files(root: Path, problems: list[Problem]) -> list[Path]:
    found: list[Path] = []
    for name in _ROOT_NOTES:
        found.append(root / name)
    wiki = root / "wiki"
    found += sorted(wiki.rglob("*.md")) if wiki.is_dir() else []
    memory = root / "memory"
    found += sorted(memory.glob("*.md")) if memory.is_dir() else []
    kept = []
    for path in found:
        if any(part.startswith(".") for part in path.relative_to(root).parts):
            continue
        if path.is_symlink():
            problems.append(Problem(_relative(root, path), "a link"))
            continue
        if path.is_file() and path.resolve().is_relative_to(root):
            kept.append(path)
    return kept


def _note(root: Path, path: Path) -> Note:
    data = path.read_bytes()
    return Note(_relative(root, path), path, data.decode("utf-8", errors="replace"), hashlib.sha256(data).hexdigest())


def _original(root: Path, path: Path) -> Original | Problem:
    relative = _relative(root, path)
    side = path.with_name(path.name + SIDECAR)
    fields = frontmatter(side.read_text(encoding="utf-8", errors="replace")) if side.is_file() else {}
    if not fields or not fields.get("received_at"):
        return Problem(relative, "no sidecar")
    data = path.read_bytes()
    mime = fields.get("mime_type") or mimetypes.guess_type(path.name)[0]
    suffix = path.suffix.lower()
    kind = (
        "photo"
        if suffix in _PHOTOS or (mime or "").startswith("image/")
        else "voice"
        if suffix in _VOICES or (mime or "").startswith("audio/")
        else "file"
    )
    return Original(
        path=relative,
        file=path,
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data),
        name=fields.get("original_filename") or path.name,
        mime=mime,
        kind=kind,
        received_at=fields["received_at"],
        telegram_user_id=_int(fields.get("telegram_user_id")),
        message_id=_int(fields.get("telegram_message_id")),
        submitted_by=fields.get("submitted_by"),
        scope=fields.get("scope", "shared"),
    )


def _relative(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix() if path.is_relative_to(root) else path.as_posix()


def _int(value: str | None) -> int | None:
    try:
        return None if value is None else int(value)
    except ValueError:
        return None
