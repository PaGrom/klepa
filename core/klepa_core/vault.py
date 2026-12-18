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
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_ROOT_NOTES = ("CRITICAL_FACTS.md",)
# never imported, wherever they lie (the parity audit; the final review's I4)
_SKIPPED_FOLDERS = frozenset({"templates", "_trash", "Bases", "boards", "Logs", "dreaming", "media"})
_SKIPPED_NAMES = frozenset(
    name.casefold()
    for name in (
        "index.md",
        "log.md",
        "DREAMS.md",
        "SYSTEM.md",
        "AGENTS.md",
        "_CLAUDE.md",
        "IDENTITY.md",
        "SOUL.md",
        "USER.md",
        "MEMORY.md",
    )
)
_SUMMARY = re.compile(r"\d{4}-\d{2}-\d{2}.*\.md")  # memory/: only its dated session summaries
_PHOTOS = frozenset({".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".gif"})
_VOICES = frozenset({".ogg", ".oga", ".opus"})  # #392: Telegram's own voice formats; their audio goes after 30 days
_AUDIO = frozenset({".m4a", ".mp3", ".wav"})  # any other audio: a recording, kept for good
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
    kind: str  # file, photo, voice or audio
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
    lines = text.removeprefix("\ufeff").splitlines()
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


def parse_time(stamp: str) -> datetime:
    """A sidecar's `received_at`: ISO 8601, `Z` for UTC; a time without its zone is read as UTC. ValueError when it
    is not one."""
    parsed = datetime.fromisoformat(stamp.strip().replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def read(root: Path) -> tuple[list[Original], list[Note], list[Problem]]:
    """Everything that comes over, in a stable order, and what could not."""
    root = root.resolve()
    originals: list[Original] = []
    notes: list[Note] = []
    problems: list[Problem] = []
    for path in _files(root, "raw", problems):
        if path.name.endswith(TRANSCRIPT):
            audio = path.with_name(path.name.removesuffix(TRANSCRIPT))
            if not audio.exists():  # the audio is gone: its transcript is what is left
                _keep_note(root, path, notes, problems)
            continue
        if path.name.endswith(".md"):
            continue
        original = _original(root, path)
        if isinstance(original, Problem):
            problems.append(original)
        else:
            originals.append(original)
    for path in _note_files(root, problems):
        _keep_note(root, path, notes, problems)
    return originals, notes, problems


def _files(root: Path, folder: str, problems: list[Problem]) -> list[Path]:
    """The folder's files, never through a link and never in a skipped or hidden folder, at any depth."""
    top = root / folder
    if top.is_symlink() or (top.exists() and not top.resolve().is_relative_to(root)):
        problems.append(Problem(folder, "a link"))
        return []
    if not top.is_dir():
        return []
    found = []
    for path in sorted(top.rglob("*")):
        parts = path.relative_to(root).parts
        if any(part.startswith(".") or part in _SKIPPED_FOLDERS for part in parts):
            continue
        if path.is_symlink():
            problems.append(Problem(_relative(root, path), "a link"))
            continue
        if path.is_file():
            found.append(path)
    return found


def _note_files(root: Path, problems: list[Problem]) -> list[Path]:
    found: list[Path] = []
    for name in _ROOT_NOTES:
        path = root / name
        if path.is_symlink():
            problems.append(Problem(name, "a link"))
        elif path.is_file():
            found.append(path)
    found += [
        path
        for path in _files(root, "wiki", problems)
        if path.suffix == ".md" and path.name.casefold() not in _SKIPPED_NAMES
    ]
    memory = root / "memory"
    if memory.is_symlink():
        problems.append(Problem("memory", "a link"))
    elif memory.is_dir():
        for path in sorted(memory.glob("*.md")):
            if path.is_symlink():
                problems.append(Problem(_relative(root, path), "a link"))
            elif path.is_file() and _SUMMARY.match(path.name):
                found.append(path)
    return found


def _keep_note(root: Path, path: Path, notes: list[Note], problems: list[Problem]) -> None:
    try:
        notes.append(_note(root, path))
    except OSError:
        problems.append(Problem(_relative(root, path), "unreadable"))


def _note(root: Path, path: Path) -> Note:
    data = path.read_bytes()
    return Note(_relative(root, path), path, data.decode("utf-8", errors="replace"), hashlib.sha256(data).hexdigest())


def _original(root: Path, path: Path) -> Original | Problem:
    relative = _relative(root, path)
    side = path.with_name(path.name + SIDECAR)
    if side.is_symlink() or not side.is_file():
        return Problem(relative, "no sidecar")
    try:
        fields = frontmatter(side.read_text(encoding="utf-8-sig", errors="replace"))
        data = path.read_bytes()
    except OSError:
        return Problem(relative, "unreadable")
    if not fields or not fields.get("received_at"):
        return Problem(relative, "bad sidecar")
    try:
        parse_time(fields["received_at"])
    except ValueError:
        return Problem(relative, "bad date")
    mime = fields.get("mime_type") or mimetypes.guess_type(path.name)[0]
    suffix = path.suffix.lower()
    kind = (
        "photo"
        if suffix in _PHOTOS or (mime or "").startswith("image/")
        else "voice"
        if suffix in _VOICES
        else "audio"
        if suffix in _AUDIO or (mime or "").startswith("audio/")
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
