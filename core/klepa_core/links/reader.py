"""The runs of the model that read a page (#737), in a lane of their own (host/lane.py): a turn of the person's waits in
`read` for what a page says, and the run gives back one text (`say`), which Core checks."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from typing import Any

from ..host.lane import DELETE_WAIT_MAX_SECONDS, DELETE_WAIT_SECONDS, LAUNCH_SECONDS, Asked, Lane
from ..host.tools import ToolRefused
from ..host.turns import link_key
from .look import Look
from .sentence import LIMIT, LIMIT_WITH_QUESTION, checked, page_text, worth_reading

__all__ = ["DELETE_WAIT_MAX_SECONDS", "DELETE_WAIT_SECONDS", "LAUNCH_SECONDS", "LinkReader"]


@dataclass(eq=False)
class _Page(Asked):
    limit: int
    words: str = field(repr=False)


class LinkReader(Lane[_Page]):
    def __init__(
        self,
        conn: sqlite3.Connection,
        *given: Any,
        names: Callable[[], Collection[str] | None],  # None: not known yet, and then no job starts
        **more: Any,
    ) -> None:
        def used() -> bool:
            """Whether there was a look, by the rows kept: where nobody has links, the gateway is asked nothing."""
            return conn.execute("SELECT 1 FROM link_look LIMIT 1").fetchone() is not None

        super().__init__(*given, key=link_key, used=used, **more)
        self.names = names

    def ready(self) -> bool:
        return self.names() is not None

    async def read(
        self, look_id: int, person_id: str, seen: Look, question: str | None, until: float
    ) -> tuple[str, str]:
        """How the reading ended, by `until` at the latest, and what the page says when that is "ok"."""
        if (ending := self._stopped(person_id)) is not None:
            return ending, ""
        if not worth_reading(seen):
            return "nothing", ""
        words = "\n".join((seen.site, seen.title, seen.description, seen.text, question or ""))
        limit, result = LIMIT_WITH_QUESTION if question else LIMIT, asyncio.get_running_loop().create_future()
        return await self.ask(_Page(person_id, page_text(seen, question), until, result, limit, words))

    def say(self, host_message_id: int, text: str) -> None:
        page = self.waited(host_message_id)
        said = text
        if len(text) <= 4 * page.limit:  # what is taken out may make it shorter
            said = checked(text, names=self.names() or (), known=page.words)
        if len(said) > page.limit:
            raise ToolRefused(f"Too long: at most {page.limit} characters. Say it shorter.", reason="link long")
        self.answered(host_message_id, "ok" if said else "nothing", said)
