"""#494: which OpenClaw agent a session belongs to.

In channel mode each member with a stored stand-in index has an agent of their own, `m<k>` (host/standins.py), bound
to their private chat (reference.py); their turns, replays and reminder words run on it, so what OpenClaw remembers and
learns never mixes people. Everything else stays on `main`: Core's background jobs, the readers, the probes; but for
the small steps of the rounds (#638), which have an agent of their own, so that neither is shown the other's tools.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping

from ..config import Member
from .standins import agent_id

MAIN = "main"
ROUNDS_AGENT = "rounds"  # in the config only while the rounds are switched on (rounds.ROUNDS)
CORES = frozenset({MAIN, ROUNDS_AGENT})  # no person's turn ever runs on these


class Agents:
    def __init__(self, by_chat: Mapping[int, str] | None = None, *, by_person: Mapping[str, str] | None = None) -> None:
        self.by_chat = dict(by_chat or {})  # a member's Telegram id (their private chat) -> agent
        self.by_person = dict(by_person or {})  # a member's person id -> agent
        self.tab_of: Callable[[int], int | None] = lambda chat: None  # Klepa's own tab in a chat (topics.tab_of)

    @classmethod
    def of_members(cls, members: Iterable[Member], indexes: Mapping[str, int]) -> Agents:
        """Each member with a stored index gets their agent; one without stays on main until Core stores it."""
        mine = [(member, agent_id(indexes[member.person_id])) for member in members if member.person_id in indexes]
        return cls(
            {member.telegram_id: agent for member, agent in mine},
            by_person={member.person_id: agent for member, agent in mine},
        )

    def of(self, chat_id: int | None) -> str:
        return self.by_chat.get(chat_id, MAIN) if chat_id is not None else MAIN

    def person_key(self, chat_id: int, thread: int | None = None) -> str:
        """OpenClaw's session of a person's private chat, or of one of its topics (the phase-1b live capture). Klepa's
        own tab is one conversation with the chat itself (#718): the plugin binds it to the chat's session."""
        base = f"agent:{self.of(chat_id)}:telegram:direct:{chat_id}"
        own = thread is None or thread == self.tab_of(chat_id)
        return base if own else f"{base}:thread:{chat_id}:{thread}"

    def talks(self, threads: Callable[[int], Iterable[int]]) -> dict[str, set[str]]:
        """Every session each member's agent can have with them: the chat's, and one for each of its topics."""
        return {
            agent: {self.person_key(chat, thread) for thread in (None, *threads(chat))}
            for chat, agent in self.by_chat.items()
        }

    def say_key(self, host_message_id: int, person_id: str | None) -> str:
        """The session of one reminder message's words (2026-12-18), on the recipient's agent: its wording may use
        what that member's agent remembers."""
        agent = self.by_person.get(person_id, MAIN) if person_id is not None else MAIN
        return f"agent:{agent}:klepa-say:{host_message_id}"
