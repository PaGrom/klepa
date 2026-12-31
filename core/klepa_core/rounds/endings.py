"""How a look ends (#638): with one find, with nothing, or with a time to look again. Core takes the ending only when it
rests on what the look was shown; what is refused says why, and after two refusals the look is over.

A find taken is not sent yet (`send.py`): Core looks once more right before.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from ..db import transaction
from ..events import EventLog
from ..host.served import clean
from ..host.tools import ToolRefused
from ..host.websearch import WEB_SEARCH
from . import sorts
from .again import Again, Unfit, moment_of
from .ask_town import SORT, AskTown
from .box import Box, Turn
from .mark import OVER
from .question import named_in
from .said import Seen, rests, tidy, wrong
from .shown import WEB, Shown, bare_host
from .still import MODULE, of_module, sender_of
from .store import REFUSED, on_since

if TYPE_CHECKING:
    from ..modules.hub import ModuleHub
    from .new import New

ENDINGS = ("bring", "leave", "look_again")
ASK_TOWN = "ask_town"  # ends it too, where it is offered (ask_town.py)
DO = ("put it down", "remind me", "show it")
LEAVE = ("nothing new", "known already", "not important", "unsure")
FAMILY = "family"  # `from` of a find that rests on what they have themselves
_APART = re.compile(r"[\s,;+&]+")  # between the names in `from`
ASKED_FOR = "asked for"
MOST_ALSO = 3
REFUSALS = 2
FIRST_DAY_SECONDS = 86400.0
KEPT_SECONDS = 24 * 3600.0  # a find that could not go out by then is dropped
AGAIN_REFUSED = "refused again"  # `round.why`
SAY_DONE = "This look has ended. Answer with the one word: done."


class Endings:
    def __init__(self, box: Box, shown: Shown, again: Again, town: AskTown, events: EventLog) -> None:
        self.box, self.shown, self.again, self.town, self.events = box, shown, again, town, events
        self.pictures, self.marks, self.still = box.pictures, box.marks, again.still
        self.conn: sqlite3.Connection = box.conn
        self._town_said: set[int] = set()
        self._refused: dict[int, int] = {}

    def ended(self, look: int) -> None:
        self._refused.pop(look, None)
        self._town_said.discard(look)

    # ---- the three ---------------------------------------------------------------------------------------------------
    def leave(self, turn: Turn, params: Mapping[str, Any]) -> dict[str, Any]:
        self._on(turn)
        why = params["why"] if params["why"] in LEAVE else LEAVE[-1]
        with transaction(self.conn):
            self._end(turn, "leave", why)
        return {"status": "left", "say": SAY_DONE}

    def look_again(self, turn: Turn, params: Mapping[str, Any]) -> dict[str, Any]:
        self._on(turn)
        try:
            [key] = self._keys(turn, [params["about"]], "about", wishes=True)
            at = moment_of(params["at"], self.pictures.zone)
            self.again.fits(turn.person, key, at, params["because"], self.seen(turn.number))
        except Unfit as why:
            raise self._refuse(turn, str(why)) from None
        with transaction(self.conn):
            self._end(turn, "look_again", None, keep=[key])
            self._came(turn.number, key, "waiting")
            self.again.put(turn.number, turn.person, key, at, params["because"], self.pictures.clock())
        return {"status": "noted", "say": SAY_DONE}

    def ask_town(self, turn: Turn, params: Mapping[str, Any]) -> dict[str, Any]:
        """The question goes the way of a find: it is this look's one message."""
        self._on(turn)
        try:
            [key] = self._keys(turn, [params["about"]], "about")
            _, seen = self.box.matter(turn, str(params["about"]))
            if not seen.own or seen.kept:
                raise Unfit("about: a matter in the family's own words, which nobody keeps")
            if (why := self.town.why_not(turn.person, key)) is not None:
                raise Unfit(why)
            self._not_muted(turn.person, key, "matter")
            text = tidy(clean(str(params["text"])))
            if "?" not in text:
                raise Unfit("text: the question itself, to them")
            if (why := wrong(text, self.seen(turn.number, of=()))) is not None:
                raise Unfit(why)
        except Unfit as why:
            raise self._refuse(turn, str(why)) from None
        now = self.pictures.clock()
        with transaction(self.conn):
            self._end(turn, "bring", None, keep=[key])
            self._came(turn.number, key, "told")
            self.conn.execute(
                "INSERT INTO find(round_id, person_id, about, sort, text, state, made_at) "
                "VALUES (?, ?, ?, ?, ?, 'waiting', ?)",
                (turn.number, turn.person, key, SORT, text, now),
            )
        self.events.log("find_made", {"sort": SORT})
        return {"status": "noted", "say": SAY_DONE}

    async def bring(
        self, turn: Turn, params: Mapping[str, Any], *, old: Collection[str], hub: ModuleHub | None, news: New | None
    ) -> dict[str, Any]:
        """`old`: the keys of the remarks that were laid into the picture."""
        self._on(turn)
        about: list[str] = []
        try:
            about = self._keys(turn, params["about"], "about", wishes=params["sort"] == ASKED_FOR)
            if not about:
                raise Unfit("about: name the matter it is about, by its number")
            text = tidy(clean(str(params["text"])))
            self._theirs(turn, about, params["sort"], old, news)
            also = [key for key in self._keys(turn, params.get("also", []), "also") if key not in about]
            if len(also) > MOST_ALSO:
                raise Unfit(f"also: {MOST_ALSO} at most")
            hints = () if hub is None else tuple(hub.hints(turn.person))
            if (why := wrong(text, self.seen(turn.number, hints=hints))) is not None:
                raise Unfit(why)
            source, tools = self._source(turn, str(params.get("from", "")), about, text)
            self._names_its_town(turn, text, tools, {*about, *also})
            until = None
            if params.get("until"):
                until = moment_of(params["until"], self.pictures.zone, end=True).timestamp()
                if until <= self.pictures.clock():
                    raise Unfit("until: that is over already")
            wish = self._wish(turn, params, about)
            if params.get("do") not in (None, *DO):
                raise Unfit(f"do is one of: {', '.join(DO)}")
        except Unfit as why:
            raise self._refuse(turn, str(why), about) from None
        if hub is not None and await self._first_letter(turn, about, hub):
            source["new"] = True
        now, main = self.pictures.clock(), next((key for key in about if key in old), about[0])
        with transaction(self.conn):
            back = sorts.holds(self.conn, turn.person, params["sort"], now)
            self._end(turn, "bring", None, keep=[*about, *also])
            for key in [] if back else about:
                self._came(turn.number, key, "told")
            self.conn.execute(
                "INSERT INTO find(round_id, person_id, about, sort, text, until, do, source, interest_id, also, state, "
                "why, made_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    turn.number, turn.person, main, params["sort"], text, until, params.get("do"),
                    json.dumps(source) if source else None, wish, json.dumps(also) if also else None,
                    "dropped" if back else "waiting", sorts.HELD if back else None, now,
                ),
            )  # fmt: skip
        self.events.log("find_held" if back else "find_made", {"sort": params["sort"]})
        return {"status": "noted", "say": SAY_DONE}

    # ---- the round's row ---------------------------------------------------------------------------------------------
    def _on(self, turn: Turn) -> None:
        if self.marks.over(turn.number):
            raise ToolRefused(SAY_DONE, reason="round over")

    def _refuse(self, turn: Turn, why: str, about: Sequence[str] = ()) -> ToolRefused:
        """Twice, and the look is over: what it was about may come once more, at the next one."""
        self._refused[turn.number] = self._refused.get(turn.number, 0) + 1
        self.events.log("ending_refused", {"why": why.partition(":")[0][:40]})
        if self._refused[turn.number] < REFUSALS:
            return ToolRefused(f"Not taken. {why}. Mend it once, or leave.", reason="round ending")
        before = self.conn.execute(
            "SELECT id, why FROM round WHERE person_id = ? AND id < ? AND state IN ('done', 'failed') "
            "ORDER BY id DESC LIMIT 1", (turn.person, turn.number),
        ).fetchone()  # fmt: skip
        again = before is not None and before["why"] in (REFUSED, AGAIN_REFUSED)
        waited = set[str]()
        if before is not None and again:
            waited = {
                str(row[0])
                for row in self.conn.execute(
                    "SELECT key FROM round_matter WHERE round_id = ? AND came = 'waiting'", (before["id"],)
                )
            }
        over = bool(about) and waited.issuperset(about)
        with transaction(self.conn):
            self._end(turn, "bring", AGAIN_REFUSED if over else REFUSED, left=False)
            for key in about:
                self._came(turn.number, key, "left" if key in waited else "waiting")
            self._leave_picks(turn.number, waited.intersection(about))
        return ToolRefused(f"Not taken. {why}. {SAY_DONE}", reason="round ending")

    def _end(self, turn: Turn, ending: str, why: str | None, *, keep: Collection[str] = (), left: bool = True) -> None:
        """Inside a transaction. What she opened or was laid before her, and did not tell, counts as looked at and
        left, but for `keep`."""
        made = self.conn.execute(
            "UPDATE round SET ending = ?, why = ? WHERE id = ? AND state = 'running' AND ending IS NULL",
            (ending, why, turn.number),
        )
        if not made.rowcount:  # two of one step
            raise ToolRefused(OVER, reason="round over")
        if not left:
            return
        kept = json.dumps(sorted(keep))
        self.conn.execute(
            "UPDATE round_matter SET came = 'left' WHERE round_id = ? AND came = 'looked' "
            "AND key NOT IN (SELECT value FROM json_each(?))", (turn.number, kept),
        )  # fmt: skip
        picks = self.conn.execute("SELECT kind || ':' || ref FROM round_pick WHERE round_id = ?", (turn.number,))
        self._leave_picks(turn.number, {str(row[0]) for row in picks}.difference(keep))

    def _leave_picks(self, look: int, keys: Collection[str]) -> None:
        self.conn.execute(
            "UPDATE round_pick SET state = 'left', at = ? WHERE round_id = ? AND state = 'waiting' "
            "AND kind || ':' || ref IN (SELECT value FROM json_each(?))",
            (self.pictures.clock(), look, json.dumps(sorted(keys))),
        )

    def _came(self, look: int, key: str, came: str) -> None:
        its = of_module(key)
        self.conn.execute(
            "INSERT INTO round_matter(round_id, key, number, came, at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT DO UPDATE SET came = excluded.came, at = excluded.at",
            (look, key, key if its is None else its[1], came, self.pictures.clock()),
        )

    # ---- what is checked ---------------------------------------------------------------------------------------------
    def seen(self, look: int, of: Collection[str] | None = None, *, hints: tuple[str, ...] = ()) -> Seen:
        """`of`: the sources it is held against, besides what the family has itself; None: all there were."""
        return Seen(self.shown.text(look, of), self.shown.loose(look, of), self.pictures.today(), hints)

    def _keys(self, turn: Turn, numbers: Sequence[object], what: str, *, wishes: bool = False) -> list[str]:
        """What the numbers stand for: matters of this look, and things a module returned in it. A wish is one only
        where it is what the find answers, or what waits for its answer."""
        found = []
        for one in dict.fromkeys(str(one).strip().rstrip(".") for one in numbers):
            key = self.box.key(turn.number, one)
            if key is None:
                row = self.conn.execute(
                    "SELECT module_id FROM module_seen WHERE person_id = ? AND number = ? AND round_id = ? "
                    "AND seen_by = 'round'", (turn.person, one, turn.number),
                ).fetchone()  # fmt: skip
                key = None if row is None else f"{MODULE}:{row[0]}:{one}"
            if key is None or (key.startswith("wish:") and not wishes):
                raise Unfit(f"{what}: {one[:40]!r} is no number of anything you were shown in this look")
            found.append(key)
        return list(dict.fromkeys(found))

    def _theirs(self, turn: Turn, about: Sequence[str], sort: str, old: Collection[str], news: New | None) -> None:
        """Whether this may be told to them at all."""
        if (why := sorts.unsorted(about, old, sort)) is not None:
            raise Unfit(why)
        muted = {
            (str(row["kind"]), str(row["value"]))
            for row in self.conn.execute(
                "SELECT kind, value FROM taste WHERE person_id = ? AND undone_at IS NULL", (turn.person,)
            )
        }
        senders = {
            ("sender", sender) for key in about if (sender := sender_of(self.conn, turn.person, key)) is not None
        }
        if ("sort", sort) in muted or muted & ({("matter", key) for key in about} | senders):
            raise Unfit("they asked not to hear of this: leave it")
        told = [key for key in about if self._told(turn, key, sort)]
        if len(told) == len(about) or any(of_module(key) is not None for key in told):
            raise Unfit("you told them this before, and nothing has changed: leave it")
        since, letters = on_since(self.conn, turn.person), [its for key in about if (its := of_module(key))]
        if since is not None and self.pictures.clock() - since < FIRST_DAY_SECONDS and news is not None:
            fresh = news.fresh(turn.number)
            if any(its not in fresh for its in letters):
                raise Unfit("that is older than their wish to hear from you: leave it")

    def _told(self, turn: Turn, key: str, sort: str) -> bool:
        """Told them as this very sort of thing, and the same since: of a plan there may be another thing to tell. A
        wish may be met again and again, and when it was last stands in the picture."""
        if key.startswith("wish:"):
            return False
        rows = self.conn.execute(
            "SELECT m.at FROM round_matter m JOIN find f ON f.round_id = m.round_id WHERE f.person_id = ? "
            "AND f.state = 'sent' AND f.sort = ? AND m.key = ? AND m.came = 'told'", (turn.person, sort, key),
        ).fetchall()  # fmt: skip
        if of_module(key) is not None:
            return bool(rows)
        return any(not self.still.changed(turn.person, key, float(row["at"])) for row in rows)

    def _source(self, turn: Turn, given: str, about: Sequence[str], text: str) -> tuple[dict[str, Any], set[str]]:
        """Where it comes from, for Core's own line: sites and modules, or nothing when the family has it itself; and
        the sources it is held against. A letter's day and the forecast for it are two."""
        look, there = turn.number, self.shown.outside(turn.number)
        hosts, asked = self.shown.hosts(look), there - {WEB}
        modules, sites = dict.fromkeys(its[0] for key in about if (its := of_module(key))), dict[str, None]()
        names = [one for one in _APART.split(given.lower()) if one not in ("", "and")]
        if not names and there and not modules:
            raise Unfit(f"from: name what it rests on: {self._these(hosts, asked)}")
        for one in names:
            if one == FAMILY:
                continue
            if (module := next((its for its in asked if one == its or one.startswith(f"{its}_")), None)) is not None:
                modules[module] = None
            elif (host := bare_host(one)) in hosts:
                sites[host] = None
            else:
                raise Unfit(f"from: {one[:40]!r} is none of what it can rest on: {self._these(hosts, asked)}")
        of = {*modules, *([WEB] if sites else [])}
        if there - of and not rests(text, self.seen(look, of)):  # it was shown, but not by these
            raise Unfit(self._unnamed(look, text, of, there - of))
        for site in sites:
            self._not_muted(turn.person, site)
        return ({"sites": [*sites], "modules": [*modules]} if of else {}), of

    def _unnamed(self, look: int, text: str, of: set[str], others: set[str]) -> str:
        """Which source a find took its words from and did not name: said the other way round, it was read as if they
        were not from there."""
        one = [source for source in sorted(others) if rests(text, self.seen(look, {*of, source}))]
        sites, modules = sorted(self.shown.hosts(look))[:20], [its for its in one or sorted(others) if its != WEB]
        web = f"{'one of ' if len(sites) > 1 else ''}{', '.join(sites)}" if WEB in (one or others) and sites else ""
        these = (" or " if one else " and ").join([web] * bool(web) + modules)
        if not these:
            return "from: a day, a time or a number in the text has no source you could name: say it without"
        return (
            f"from: a day, a time or a number in the text comes from {these}, which you did not name. "
            "Name it in from as well (with commas, if it is several)"
        )

    def _names_its_town(self, turn: Turn, text: str, of: Collection[str], about: Collection[str]) -> None:
        """What was asked for one town says which, so that the person sees a wrong one: asked of a source it names, or
        about the same matter or none that is known, for she may leave a source out. Said once, and it does not count
        as a refusal: in the family's language the town may have a name of its own, which Core does not know."""
        if turn.number in self._town_said:
            return
        asked = self.conn.execute(
            "SELECT tool, about, words FROM round_question WHERE round_id = ? AND state = 'asked' "
            "AND words IS NOT NULL", (turn.number,),
        ).fetchall()  # fmt: skip
        named = [
            str(row["words"]) for row in asked
            if any(row["tool"] == WEB_SEARCH if one == WEB else str(row["tool"]).startswith(f"{one}_") for one in of)
        ]  # fmt: skip
        near = [str(row["words"]) for row in asked if row["about"] is None or row["about"] in about]
        where = self.pictures.places.where(turn.person).towns
        for questions, sure in ((named, True), (near, False)):
            towns = [one for one in where if any(named_in(words, one) for words in questions)]
            if not towns or any(named_in(text, one) for one in towns):
                continue
            self._town_said.add(turn.number)
            these, name = " or ".join(towns), "as one says it in their language"
            said = f"name in the text the town it holds for, {name}: {these}. Then bring it again"
            if not sure:
                said = (
                    f"If the text has anything of what you were told for {these}, name that town in it, {name}, and "
                    "its source in `from`. Else bring it again as it is"
                )
            raise ToolRefused(f"Not taken yet. {said}.", reason="round town")

    @staticmethod
    def _these(hosts: Collection[str], modules: Collection[str]) -> str:
        these = ", ".join([*sorted(hosts)[:20], *sorted(modules)])
        return f"{these} (with commas, if it is several); or {FAMILY}, when nothing in it is from outside"

    def _not_muted(self, person: str, value: str, kind: str = "sender") -> None:
        muted = "SELECT 1 FROM taste WHERE person_id = ? AND kind = ? AND value = ? AND undone_at IS NULL"
        if self.conn.execute(muted, (person, kind, value)).fetchone() is not None:
            raise Unfit("they asked not to hear of this: leave it")

    def _wish(self, turn: Turn, params: Mapping[str, Any], about: Sequence[str]) -> int | None:
        given = str(params.get("interest") or "").strip()
        key = self.box.key(turn.number, given) if given else next((one for one in about if one[:5] == "wish:"), None)
        if key is None and not given:
            if params["sort"] == ASKED_FOR:
                raise Unfit("interest: which of their wishes is it, by its number")
            return None
        row = self.conn.execute(
            "SELECT id FROM round_interest WHERE person_id = ? AND ended_at IS NULL AND 'wish:' || id = ?",
            (turn.person, key),
        ).fetchone()
        if row is None:
            raise Unfit("interest: that is no wish of theirs")
        return int(row[0])

    async def _first_letter(self, turn: Turn, about: Sequence[str], hub: ModuleHub) -> bool:
        """Whether one of the letters is from an address that never wrote to them before, as far as can be told."""
        for key in about:
            its, sender = of_module(key), sender_of(self.conn, turn.person, key)
            if its is not None and sender is not None and await hub.wrote_before(turn.person, *its, sender) is False:
                return True
        return False
