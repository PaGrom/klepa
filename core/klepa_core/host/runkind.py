"""#494 part C: which kind of run the gateway started (spec §5.2, §5.6; spike round 3, V5).

A member's own agent runs two kinds: a person's turn (with Core's replays and reminder words, told apart later by
Core's own registrations) and OpenClaw's Skill Workshop review. Its memory flush is off (#1031). Core's agent `main`
runs Core's jobs, readers and probes, and `rounds` the small steps of the rounds (#638); neither ever runs an internal
one: they have no memory and no Workshop, so Core refuses one there.
"""

from __future__ import annotations

import re
from enum import StrEnum

from .agents import CORES

REVIEW_RUN = "skill-workshop-review:"
_AGENT = re.compile(r"^agent:([a-z0-9][a-z0-9_-]{0,63}):")
# OpenClaw's session of a run with no person in it: its third segment, as its isInternalSessionEffectsKey reads it
_INTERNAL = re.compile(r"^agent:[^:]+:internal-session-effects:")
_REVIEW_SESSION = re.compile(r"^agent:[^:]+:internal-session-effects:skill-workshop-review_")


class RunKind(StrEnum):
    MEMBER = "member"  # a person's turn, a replay or a reminder's words, on a member's agent
    REVIEW = "workshop_review"  # the Skill Workshop's background review: proposes drafts, sends nothing
    CORE = "core"  # anything on main or rounds: Core's jobs, readers, fake-API turns
    PROBE = "probe"  # the start gate's probes, on whichever agent the supervisor chose
    OTHER_INTERNAL = "other_internal"  # an internal run of no kind above: never a person's turn, refused quietly


def agent_of(session_key: str | None) -> str | None:
    """The agent a session key names, or None for a key of another shape."""
    found = _AGENT.match(session_key or "")
    return found.group(1) if found else None


def run_kind(session_key: str | None, run_id: str | None, *, probes: frozenset[str]) -> RunKind:
    """The kind of one run, by what OpenClaw's hooks say of it. An internal run is told by its session, which no
    person's chat ever has; one that is no review is of no kind Core runs, and never a person's turn (the review
    of PR C)."""
    if session_key is not None and session_key in probes:
        return RunKind.PROBE
    key = session_key or ""
    if (run_id or "").startswith(REVIEW_RUN) or _REVIEW_SESSION.match(key):
        return RunKind.REVIEW  # on whichever agent: Core refuses one that is not a member's
    if _INTERNAL.match(key):
        return RunKind.OTHER_INTERNAL
    agent = agent_of(session_key)
    if agent is None or agent in CORES:
        return RunKind.CORE
    return RunKind.MEMBER


INTERNAL_KINDS = frozenset({RunKind.REVIEW, RunKind.OTHER_INTERNAL})
