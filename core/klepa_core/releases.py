"""Klepa's releases on GitHub (the installer design, section 6): which one is the latest, and where its files are.

The check is a plain GET of the public releases API: nothing about the install is sent, not even its version.
Pre-releases and drafts are never offered.
"""

from __future__ import annotations

import json
import re
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

REPO = "PaGrom/klepa"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
NOTES_CHARS = 300
MAX_BYTES = 1 << 20
_VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
_SUM = re.compile(r"([0-9a-f]{64})\s+\*?(\S+)")


@dataclass(frozen=True)
class Release:
    version: str  # "0.3.0"
    url: str  # the release's page
    notes: str  # the first paragraph of its notes, short


def parse_version(text: str) -> tuple[int, int, int]:
    match = _VERSION.fullmatch(text)
    if match is None:
        raise ValueError(f"not a release version: {text!r}")
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def newer(candidate: str, current: str) -> bool:
    return parse_version(candidate) > parse_version(current)


def _get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "klepa-core", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        body: bytes = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError(f"{url} answered with more than {MAX_BYTES} bytes")
    return body


def _short(body: str) -> str:
    first = body.strip().split("\n\n", 1)[0].strip()
    return first if len(first) <= NOTES_CHARS else first[: NOTES_CHARS - 1].rstrip() + "…"


def latest(*, get: Callable[[str], bytes] = _get) -> Release | None:
    """The latest published release, or None when GitHub names none Klepa could offer."""
    data = json.loads(get(LATEST_URL))
    tag = data.get("tag_name")
    if data.get("draft") or data.get("prerelease") or not isinstance(tag, str):
        return None
    try:
        major, minor, patch = parse_version(tag)
    except ValueError:
        return None
    return Release(f"{major}.{minor}.{patch}", str(data.get("html_url") or ""), _short(str(data.get("body") or "")))


def asset_url(version: str, name: str) -> str:
    return f"https://github.com/{REPO}/releases/download/v{version}/{name}"


def sums(text: str) -> dict[str, str]:
    """`SHA256SUMS` as file name → SHA-256; a line that is no sum is skipped."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        match = _SUM.fullmatch(line.strip())
        if match is not None:
            found[match.group(2)] = match.group(1)
    return found
