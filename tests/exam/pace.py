"""How long each answer took and what it cost (#789): the seconds from the person's side of the chat, the model's steps
and tokens from the conversations OpenClaw keeps in the exam's own home. Nothing else is read there: the sign-in is the
`main` agent's, and only the people's agents are looked at."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import statistics
import subprocess
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .checks import Played

UNPACK = (
    "const z=require('zlib');let s='';process.stdin.on('data',d=>s+=d).on('end',()=>process.stdout.write("
    "JSON.stringify(JSON.parse(s).map(h=>z.zstdDecompressSync(Buffer.from(h,'hex')).toString('utf8')))))"
)
TWICE_SECONDS = 2.0  # OpenClaw keeps an answer it has sent a second time, within a second or so


@dataclass(frozen=True)
class Step:
    """One answer of the model in a person's conversation: a look, a change, or the words."""

    at: float
    person: int  # by the number of their agent: 1 is the first
    tools: tuple[str, ...] = ()
    text: str = ""
    read: int = 0  # tokens, those from the cache too
    cached: int = 0
    written: int = 0


@dataclass(frozen=True)
class Pace:
    """What one step of the dialogue got."""

    number: int
    seconds: float | None  # until Klepa's first message; None: she wrote nothing
    steps: tuple[Step, ...]

    @property
    def line(self) -> str:
        took = "no answer" if self.seconds is None else f"{self.seconds:.1f} s"
        tools = " → ".join(
            "+".join(name.removeprefix("klepa__") for name in one.tools) or "words" for one in self.steps
        )
        return f"step {self.number}: {took}, {len(self.steps)} of the model's" + (f" ({tools})" if tools else "")


def step_of(event: dict[str, Any], at: float, person: int) -> Step | None:
    """A row of the conversation, when the model said it."""
    message = event.get("message") or {}
    if message.get("role") != "assistant":
        return None
    content, used = message.get("content"), message.get("usage") or {}
    blocks = [part for part in content if isinstance(part, dict)] if isinstance(content, list) else []
    text = content if isinstance(content, str) else " ".join(str(b.get("text", "")) for b in blocks if "text" in b)
    tools = tuple(str(block.get("name", "")) for block in blocks if block.get("type") == "toolCall")
    cached = int(used.get("cacheRead") or 0)
    read = int(used.get("input") or 0) + cached + int(used.get("cacheWrite") or 0)
    return Step(at, person, tools, " ".join(text.split()), read, cached, int(used.get("output") or 0))


def distinct(steps: Iterable[Step]) -> list[Step]:
    """Without the second copy of an answer, and without empty rows."""
    found: list[Step] = []
    for one in sorted(steps, key=lambda step: step.at):
        if not one.tools and not one.text:
            continue
        again = not one.tools and any(
            before.person == one.person and before.text == one.text and one.at - before.at <= TWICE_SECONDS
            for before in found
        )
        if not again:
            found.append(one)
    return found


def steps(state: Path, node: Path) -> list[Step]:
    """All the model's steps in the people's conversations of this dialogue. `state`: OpenClaw's folder of the exam's
    home; `node`: the runtime's, which can unpack the longer rows."""
    rows: list[tuple[float, int, str | None, bytes | None]] = []
    for path in state.glob("agents/m[0-9]*/agent/openclaw-agent.sqlite"):
        person = int(path.parts[-3][1:])
        with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)) as conn:
            for at, text, packed in conn.execute("SELECT created_at, event_json, event_zstd FROM transcript_events"):
                rows.append((float(at) / 1000, person, text, packed))
    long = [packed.hex() for _, _, text, packed in rows if text is None and packed is not None]
    unpacked: list[str] = []
    if long:
        done = subprocess.run(
            [str(node), "-e", UNPACK], input=json.dumps(long), capture_output=True, text=True, check=True
        )
        unpacked = json.loads(done.stdout)
    left = iter(unpacked)
    found = []
    for at, person, text, packed in rows:
        whole = text if text is not None else next(left) if packed is not None else None
        if whole is not None and (one := step_of(json.loads(whole), at, person)) is not None:
            found.append(one)
    return distinct(found)


def paces(played: Played, who: Sequence[int | None], made: Sequence[Step]) -> list[Pace]:
    """Each step of the dialogue with its answer. `who`: the person of each step, by number from 1; None: nobody wrote.
    Steps of one second are one message to Klepa, and the last of them has the answer."""
    found = []
    for index, person in enumerate(who):
        begin = played.sent[index]
        later = played.sent[index + 1] if index + 1 < len(played.sent) else float("inf")
        if person is None or later - begin < 1.0:
            continue
        first = next(
            (
                one.at
                for one in played.shown
                if one.chat == played.people[person - 1]
                and begin <= one.at < later
                and one.message.get("message_id") not in played.notices
            ),
            None,
        )
        mine = tuple(step for step in made if step.person == person and begin <= step.at < later)
        found.append(Pace(index + 1, None if first is None else first - begin, mine))
    return found


def summary(all_of_them: Sequence[Pace]) -> str | None:
    """The run's speed in one line, for #789: the same dialogues before and after a change."""
    took = sorted(one.seconds for one in all_of_them if one.seconds is not None)
    if not took:
        return None
    slow = took[min(len(took) - 1, int(len(took) * 0.9))]
    counted = [one for one in all_of_them if one.steps]
    line = f"{len(took)} answers: median {statistics.median(took):.1f} s, 90 % within {slow:.1f} s"
    if counted:
        at_once = sum(any("answer_now" in step.tools for step in one.steps) for one in counted)
        line += f"; {statistics.mean(len(one.steps) for one in counted):.1f} steps of the model each"
        line += f", {at_once} said in the step of the change"
    return line
