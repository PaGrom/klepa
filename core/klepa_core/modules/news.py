"""What a module's own log says of its versions (#1226): which of it an update brings, and whether something of it is
missing. The words are the bundle's; what Core itself sees of an update is in card.py."""

from __future__ import annotations

from collections.abc import Collection

from .bundle import Bundle, version_key


def newer(one: str, other: str) -> bool:
    return version_key(one) > version_key(other)


def log(bundle: Bundle) -> list[str]:
    """Every version it names, the newest first."""
    return sorted(bundle.changes, key=version_key, reverse=True)


def between(new: Bundle, old: str) -> list[str]:
    """The versions an update from `old` brings, those the owner skipped among them."""
    return [version for version in log(new) if newer(version, old)]


def gaps(new: Bundle, old: str, skipped: Collection[str]) -> bool:
    """The log does not name the installed version, or one between it and this that was offered: then more may be
    missing."""
    since = (one for one in skipped if newer(one, old) and not newer(one, new.version))
    return any(version not in new.changes for version in (old, *since))
