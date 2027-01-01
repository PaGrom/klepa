"""Runs dialogues one after another and says what a person would have got."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import fakemodel

from .budget import Budget, Stopped, may_go_on
from .checks import Verdict, as_told, check
from .dialogue import Dialogue, filled
from .judge import Ask, Judged, answers, judge
from .pace import Pace, paces, summary
from .player import ROUNDS, WATCHED, Player
from .stand import PEOPLE, Home, Turn, stand

AGAIN = 2  # a failed dialogue is played this often once more: how often it fails is worth knowing, a pass is no pardon


CUT = "cut short"


@dataclass
class Try:
    verdicts: list[Verdict] = field(default_factory=list)
    judged: Judged | None = None  # None: not asked
    chat: str = ""
    seconds: float = 0.0
    turns: int = 0
    paces: list[Pace] = field(default_factory=list)  # how long each answer took, and the model's steps for it
    broke: str | None = None  # the dialogue could not be played to its end

    @property
    def right(self) -> bool:
        """The facts alone."""
        return self.broke is None and all(one.ok for one in self.verdicts)

    @property
    def cut(self) -> bool:
        """The run was stopped in the middle of it: that says nothing of Klepa."""
        return (self.broke or "").startswith(("stopped: ", CUT))

    @property
    def unjudged(self) -> bool:
        """The facts are right, and the judge did not answer: no pass, and no reason to play it again."""
        return self.right and self.judged is not None and self.judged.answers is None

    @property
    def ok(self) -> bool:
        return self.right and (self.judged is None or self.judged.ok)


@dataclass
class Result:
    dialogue: Dialogue
    tries: list[Try] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.tries) and all(one.ok for one in self.tries)

    @property
    def left(self) -> bool:
        """Still to be played to its end."""
        return all(one.cut for one in self.tries)

    @property
    def line(self) -> str:
        whole = [one for one in self.tries if not one.cut]
        failed = sum(not one.ok and not one.unjudged for one in whole)
        how = "passed" if self.ok else f"FAILED {failed} of {len(whole)}" if failed else "NOT JUDGED"
        how = how if whole else "cut off"
        how = how if self.tries else "not played"
        return f"{how}: {self.dialogue.name} (#{self.dialogue.issue})"


@dataclass
class Exam:
    home: Home
    language: str
    model: str | fakemodel.FakeModel
    budget: Budget
    ask: Ask | None = None  # None: no judge
    most_used: float | None = None  # percent of the plan; None: any
    again: int = AGAIN
    say: Callable[[str], None] = print
    keep: Callable[[], None] = lambda: None  # after each dialogue: the report so far, for a run may be killed
    turn: Turn = nullcontext  # held while a gateway starts
    results: list[Result] = field(default_factory=list)
    used: list[dict[str, float]] = field(default_factory=list)  # the plan's windows, before and after each try
    stopped: str | None = None
    costs: list[dict[str, float]] = field(default_factory=list)  # of the plan's windows, in points, by each try
    began: dict[str, float] = field(default_factory=dict)  # what was used when the try before began

    async def run(self, dialogues: list[Dialogue]) -> bool:
        self.results = [Result(dialogue) for dialogue in dialogues]
        try:
            if self.ask is not None and (asked := answers(self.ask)).answers is None:
                raise Stopped(asked.why)
            for result in self.results:
                await self._try(result)
                if not result.ok and not result.tries[-1].unjudged:
                    for _ in range(self.again):
                        await self._try(result)
                self.say(result.line)
                try:
                    self.keep()
                except Exception as exc:  # it is written once more at the end
                    self.say(f"the report could not be kept: {type(exc).__name__}: {exc}")
        except Stopped as exc:
            self.stopped = str(exc)
        except Exception as exc:  # what was played before it is still worth a report
            self.stopped = f"the exam itself broke: {type(exc).__name__}: {exc}"
        except asyncio.CancelledError:
            self.stopped = "by hand"
            raise
        if self.stopped is not None:
            self.say(f"STOPPED: {self.stopped}")
        return self.stopped is None and all(result.ok for result in self.results)

    async def _try(self, result: Result) -> None:
        self.budget.on_time()
        dialogue, one, begun = result.dialogue, Try(), time.monotonic()
        try:
            async with stand(
                self.home, language=self.language, clock=dialogue.clock, model=self.model, turn=self.turn,
                extra=WATCHED if dialogue.watched else ROUNDS if dialogue.rounds else "",
            ) as made:  # fmt: skip
                real = isinstance(self.model, str)
                if real:
                    self._usage(await made.usage())
                player = Player(dialogue, made, self.budget)
                try:
                    played = await player.play()
                    with made.core() as conn:
                        self.budget.look(conn, made.failed)
                        one.verdicts = [check(wanted, played, conn, as_told) for wanted in dialogue.checks]
                    who = [None if step.hasten else 1 + (step.who == "second") for step in dialogue.steps]
                    try:
                        one.paces = paces(played, who, await made.steps())
                    except Exception as exc:  # a note for the report: never worth the night
                        self.say(f"the speed of {dialogue.name} is not known: {type(exc).__name__}")
                except LookupError as exc:
                    one.broke = str(exc)
                finally:
                    one.chat = player.chat(PEOPLE.get(self.language, PEOPLE["en"]))
                    if real:
                        self.used.append(await made.usage())
        except Exception as exc:
            one.broke = f"stopped: {exc}" if isinstance(exc, Stopped) else f"{type(exc).__name__}: {exc}"
            raise
        finally:
            one.turns, one.seconds = self.budget.now, time.monotonic() - begun
            self.budget.next()
            if one.broke is None and not one.verdicts:
                one.broke = CUT  # cancelled: nothing was checked, and that is no pass
            if one.chat or not (one.broke or "").startswith("stopped: "):  # stopped before a word: it was not played
                result.tries.append(one)
        if self.ask is not None and one.broke is None:
            truth = filled(dialogue.truth, played.begun, dialogue.language)
            one.judged = judge(truth, one.chat, self.ask)
            if one.judged.answers is None:
                one.judged = judge(truth, one.chat, self.ask)

    def _usage(self, used: dict[str, float]) -> None:
        """The gateway's number has not moved yet right after a dialogue: what one took is counted from its start to the
        next one's. The last one's is not known. A window that began anew meanwhile (its number fell) tells nothing."""
        if cost := {name: used[name] - was for name, was in self.began.items() if used.get(name, -1.0) >= was}:
            self.costs.append(cost)
        self.began = used
        self.used.append(used)
        most = {name: max(cost.get(name, 0.0) for cost in self.costs) for name in used} if self.costs else {}
        may_go_on(used, self.most_used, most)


def report(exam: Exam, build: str, model: str) -> str:
    """A page for the release: what passed, then each dialogue as the people saw it."""
    passed = sum(result.ok for result in exam.results)
    lines = [f"# Exam of {build}: {passed} of {len(exam.results)} dialogues passed", ""]
    lines += [f"Model {model}, language {exam.language}, {exam.budget.total} turns of {exam.budget.turns}."]
    if exam.ask is None:
        lines += ["", "The wording was not judged: the facts alone were checked."]
    if exam.stopped:
        lines += ["", f"**Stopped: {exam.stopped}**"]
    known = [used for used in exam.used if used]
    if known:
        change = ", ".join(f"{name} {known[0].get(name, 0):.0f} % → {left:.0f} %" for name, left in known[-1].items())
        lines += ["", f"The account's limits, before and after: {change}."]
        for name in known[-1]:
            costs = [cost[name] for cost in exam.costs if name in cost]
            if costs:
                each = f"{sum(costs) / len(costs):.1f} points of it on average, {max(costs):.0f} at most"
                lines.append(f"- {name}: a dialogue took {each} ({len(costs)} counted).")
    elif exam.used:
        lines += ["", "The gateway could not say how much of the account's limits is used."]
    everything = [pace for result in exam.results for one in result.tries for pace in one.paces]
    if (speed := summary(everything)) is not None:
        lines += ["", f"Speed: {speed}."]
    tokens = [step for pace in everything for step in pace.steps]
    if any(step.read for step in tokens) and model.startswith("openai/"):
        read, cached, written = (sum(getattr(step, name) for step in tokens) for name in ("read", "cached", "written"))
        lines += [f"The people's turns read {read:,} tokens ({cached:,} from the cache) and wrote {written:,}."]
    lines += ["", *(f"- {result.line}" for result in exam.results)]
    if left := [result.dialogue.name for result in exam.results if result.left]:
        lines += ["", f"To play what is left: python -m exam run {' '.join(left)}"]
    for result in exam.results:
        lines += ["", f"## {result.dialogue.name} (#{result.dialogue.issue})", "", result.dialogue.title]
        for number, one in enumerate(result.tries, 1):
            state = "passed" if one.ok else "NOT JUDGED" if one.unjudged else "cut off" if one.cut else "FAILED"
            lines += ["", f"### Try {number}: {state}, {one.seconds:.0f} s, {one.turns} turns", ""]
            if one.broke:
                lines.append(f"- broke: {one.broke}")
            lines += [f"- {'ok' if v.ok else 'WRONG'}: {v.what}; found: {v.found}" for v in one.verdicts]
            lines += [f"- {pace.line}" for pace in one.paces]
            if one.judged is not None:
                bad = [name for name, good in (one.judged.answers or {}).items() if not good]
                lines.append(
                    f"- judge: {'ok' if one.judged.ok else 'WRONG'} {', '.join(bad)} {one.judged.why}".rstrip()
                )
            lines += ["", "```", one.chat, "```"]
    return "\n".join(lines) + "\n"


def place(folder: Path) -> Path:
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder / f"{datetime.now():%Y-%m-%d-%H%M%S}.md"
