"""Restore from a snapshot (docs/architecture.md: Storage, Restore; spec 9.1, D22, D24, acceptance 22).

The owner runs it in the Mac's terminal while Core is stopped. It checks the snapshot's signature and the privacy
journal's mirror against the numbers the owner types from the daily line; loads the snapshot under a new epoch; applies
what the journal hid or showed after the snapshot; recreates the originals that came after it from their signed cards;
and never sends again what may already have gone out. Core then holds until the owner leaves the hold by a button.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .privacy import MIRROR_SUBDIR, ZERO, entry_hash, mirror_name, read_mirror, verify_entry
from .signing import verify

_HEAD = re.compile(r"^\s*(?:#|№|br\.)?\s*(\d+)\s+([0-9a-fA-F]{8})\s*$")


@dataclass(frozen=True)
class Typed:
    """What the owner typed from the latest daily line."""

    generation: int
    seq: int
    hash8: str


@dataclass
class Chain:
    apply: list[dict[str, Any]]  # entries after the snapshot's head, verified as an unbroken chain
    verified_to: dict[str, Any]  # the head of that chain
    broken_at: int | None = None  # the first seq that does not verify
    extra_hides: list[dict[str, Any]] = field(default_factory=list)  # signed hides after the break
    beyond: list[Path] = field(default_factory=list)  # mirror files past the verified chain


def parse_typed(generation: str, head: str) -> Typed:
    """The owner's numbers: a generation, and the journal's head as `<seq> <8 hex>` with the line's prefix or not."""
    if not generation.strip().isdigit() or int(generation) < 1:
        raise ValueError("the snapshot number is a positive whole number")
    match = _HEAD.match(head)
    if match is None:
        raise ValueError("the journal is a number and 8 characters, as in the daily line")
    return Typed(int(generation), int(match.group(1)), match.group(2).lower())


def zero_head(start: dict[str, Any] | None) -> dict[str, Any]:
    """A manifest from before the journal carries null: the zero head."""
    return {"seq": 0, "hash": ZERO} if start is None else {"seq": int(start["seq"]), "hash": str(start["hash"])}


def _signed_alone(key: bytes, obj: dict[str, Any]) -> bool:
    """A mirrored entry is the journal's own, whatever comes before it: its hash and signature hold."""
    try:
        body = {k: v for k, v in obj.items() if k != "signature"}
        return obj["hash"] == entry_hash(obj) and verify(key, body, str(obj["signature"]))
    except (KeyError, TypeError, ValueError):
        return False


def check_chain(key: bytes, documents_dir: Path, start: dict[str, Any] | None) -> Chain:
    """Walk the mirror from the snapshot's head. The unbroken, verified part is applied; after a break only hides
    whose own signature holds (a hide can only add privacy), and the files past the chain are set aside."""
    head = zero_head(start)
    later = [obj for obj in read_mirror(documents_dir) if obj["seq"] > head["seq"]]
    chain = Chain(apply=[], verified_to=head)
    expected, prev = head["seq"] + 1, head["hash"]
    folder = Path(documents_dir) / MIRROR_SUBDIR
    for obj in later:
        if chain.broken_at is None and obj["seq"] == expected and verify_entry(key, obj, prev):
            chain.apply.append(obj)
            chain.verified_to = {"seq": obj["seq"], "hash": obj["hash"]}
            expected, prev = expected + 1, obj["hash"]
            continue
        if chain.broken_at is None:
            chain.broken_at = expected
        if obj.get("action") == "hide" and _signed_alone(key, obj):
            chain.extra_hides.append(obj)
    if chain.broken_at is not None:
        chain.beyond = sorted(
            folder / mirror_name(obj["seq"]) for obj in later if obj["seq"] > chain.verified_to["seq"]
        )
    return chain


def problems(manifest: dict[str, Any], typed: Typed, chain: Chain, start: dict[str, Any] | None) -> list[str]:
    """What the owner must decide on at the Mac (`ROLLBACK`): an older snapshot than the last one known, or a journal
    that does not reach the head the owner typed, or one that breaks."""
    found = []
    if int(manifest["generation"]) < typed.generation:
        found.append("generation_lower")
    known = [zero_head(start), *({"seq": obj["seq"], "hash": obj["hash"]} for obj in chain.apply)]
    if typed.seq < known[0]["seq"]:
        pass  # the line is older than the snapshot, whose signed manifest already holds a later head
    elif not any(h["seq"] == typed.seq and str(h["hash"]).startswith(typed.hash8) for h in known):
        found.append("journal_short")
    if chain.broken_at is not None:
        found.append("journal_broken")
    return found
