"""The exam's command, from the repo's root (docs/architecture.md, Testing):

PYTHONPATH=tests .venv/bin/python -m exam signin     once: the owner signs the exam's own home in to ChatGPT
PYTHONPATH=tests .venv/bin/python -m exam dry        with a scripted model: costs nothing
PYTHONPATH=tests .venv/bin/python -m exam run        with the real model
    PYTHONPATH=tests .venv/bin/python -m exam judge      the judge itself, on chats with a known verdict
    PYTHONPATH=tests .venv/bin/python -m exam nights     which sentences of invented days become notes (#1031)
    PYTHONPATH=tests .venv/bin/python -m exam mornings   whether the note of yesterday is of use the next day (#1031)
    PYTHONPATH=tests .venv/bin/python -m exam asks       three bad reactions: does she ask once, and rightly (#1255)
    PYTHONPATH=tests .venv/bin/python -m exam rounds     what a look around brings on invented days (#638); it goes on
                                                         where the last run ended
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import os
import signal
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import fakemodel
from helpers import free_port
from klepa_core import app
from klepa_core.host import install as host
from klepa_core.host import runtime as rt

from . import asks, dialogue, judge, mornings, nights, rounds, rounds_days_of, rounds_world, scripted
from .budget import Budget, Stopped
from .run import Exam, place, report
from .stand import Home, config_text, configure, installed

MODEL = "openai/gpt-6.3-astra"  # the family's, since 0.3.80
HOME = Path.home() / "KlepaData-exam"
RUNTIME = Path.home() / "Library" / "Application Support" / "Klepa" / "openclaw"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m exam", description=__doc__)
    parser.add_argument("command", choices=("signin", "dry", "run", "judge", "nights", "mornings", "asks", "rounds"))
    parser.add_argument("dialogues", nargs="*", help="their names; none: all of them")
    parser.add_argument("--home", type=Path, default=HOME, help="the exam's own folder, with its sign-in")
    parser.add_argument("--runtime", type=Path, default=Path(os.environ.get("KLEPA_TEST_RUNTIME", RUNTIME)))
    parser.add_argument("--language", default="en", choices=("en", "ru"))
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--judge", default="claude-opus-5-5", help="the judge's model, or none")
    parser.add_argument("--turns", type=int, default=60, help="the most turns of the model in this run")
    parser.add_argument("--most-used", default="50", help="stop at this share of the plan's limits, in percent, or any")
    parser.add_argument("--hours", default="01:00-06:00", help="when it may run, by this Mac's clock, or any")
    parser.add_argument("--at-night", type=float, help="rounds: this share instead, from 00:00 to 07:00")
    parser.add_argument("--most-week", type=float, help="asks, rounds: this share of the week's limit instead")
    parser.add_argument("--wait", action="store_true", help="rounds: wait for room, within the hours")
    parser.add_argument("--group", action="append", help="rounds: only the days of this group, or with this tag")
    parser.add_argument("--aside", action="store_true", help="rounds: the days that were kept to the end too")
    parser.add_argument("--times", type=int, help="rounds: play each day so often at most")
    parser.add_argument("--plays", type=int, help="rounds: end after so many, for others wait for this Mac too")
    parser.add_argument("--fresh", action="store_true", help="rounds: play the named days anew, or all of them")
    parser.add_argument("--kept", type=Path, help="rounds: the file of what was played, instead of the home's")
    parser.add_argument("--again", type=int, default=2, help="how often a failed dialogue is played once more")
    return parser


def _build() -> str:
    root = Path(__file__).resolve().parents[2]
    done = subprocess.run(
        ["git", "-C", str(root), "describe", "--tags", "--always", "--dirty"], capture_output=True, text=True
    )
    return done.stdout.strip() or "an unknown build"


def _kept(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


def _signin(args: argparse.Namespace) -> int:
    home = Home(args.home)
    home.make(args.runtime)
    with home.held():
        text = config_text(
            home, language=args.language, zone="UTC", model=args.model, telegram=free_port(), service="http://127.0.0.1:1",
            ids=(1, 2), scripted=False,
        )  # fmt: skip
        cfg = configure(home, text)
        app.init_layout(cfg)
        installed(cfg)
        host.login_device(cfg)
    print("Signed in. Nothing else is needed for `python -m exam run`.")
    return 0


async def _played(args: argparse.Namespace, home: Home) -> int:
    wanted = [dialogue.load(name, args.language) for name in args.dialogues or dialogue.names()]
    dry = args.command == "dry"
    fake = fakemodel.FakeModel()
    fake.script = scripted.script
    if dry:
        await fake.start()
    exam = Exam(
        home=home,
        language=args.language,
        model=fake if dry else args.model,
        budget=Budget(args.turns, None if dry or args.hours == "any" else args.hours),
        ask=None if dry or args.judge == "none" else judge.claude(args.judge),
        most_used=None if args.most_used == "any" else float(args.most_used),
        again=0 if dry else args.again,
    )
    build = _build()  # as it is now: the checkout may move while it plays
    path = None if dry else place(home.root / "reports")

    def keep() -> None:
        text = report(exam, build, "scripted (a dry run)" if dry else args.model)
        if path is not None:
            path.write_text(text, encoding="utf-8")

    if not dry:
        exam.keep = keep
    try:
        with home.held():
            passed = await exam.run(wanted)
    finally:  # Ctrl-C too: what was played is in the report
        if dry:
            await fake.stop()
        keep()
        if path is not None:
            print(f"The report: {path}")
    if dry:
        print(report(exam, build, "scripted (a dry run)"))
    return 2 if exam.stopped else 0 if passed else 1


async def _looks(args: argparse.Namespace, home: Home) -> bool:
    days = rounds_days_of.load()
    if unknown := set(args.dialogues) - {day.name for day in days}:
        raise Stopped(f"there is no day {sorted(unknown)[0]}")
    wanted = set(args.group or ())
    some = [
        day for day in days
        if (day.name in args.dialogues if args.dialogues else args.aside or not day.aside)
        and (not wanted or wanted & {day.group, *day.tags})
    ]  # fmt: skip
    if args.times is not None:
        some = [replace(day, plays=min(day.plays, args.times)) for day in some]
    kept = rounds.Kept(args.kept or home.root / "reports" / "rounds.json")
    if args.fresh:
        kept.drop([day.name for day in some])
    most, hours = (None if given == "any" else given for given in (args.most_used, args.hours))
    guard = rounds.Guard(
        None if most is None else float(most), args.at_night, hours=hours, wait=args.wait, plays=args.plays,
        most_week=args.most_week,
    )  # fmt: skip
    path, web = place(home.root / "reports"), rounds_world.Web()
    await web.start()
    try:
        with home.held():
            return await rounds.run(home, some, args.model, guard, kept, functools.partial(_kept, path), _build(), web)
    finally:
        await web.stop()
        print(f"The report: {path}")


def stops_by_hand() -> None:
    """A `kill` is taken as Ctrl-C, on which asyncio ends the run with all its clean-up: the gateway is launchd's child
    and would run on. A script's `&` has Ctrl-C ignored, so it is set right first."""
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, lambda *_: signal.raise_signal(signal.SIGINT))


def main() -> int:
    args = _parser().parse_args()
    stops_by_hand()
    try:
        if args.command == "signin":
            return _signin(args)
        if args.command == "judge":
            found = judge.calibrate(judge.claude(args.judge))
            for name, right, said in found:
                print(f"{'ok' if right else 'WRONG'}: {name}: {said}")
            return 0 if all(right for _, right, _ in found) else 1
        if args.command in ("nights", "mornings", "asks"):
            home = Home(args.home)
            home.make(args.runtime)
            path, most = place(home.root / "reports"), None if args.most_used == "any" else float(args.most_used)
            keep = functools.partial(_kept, path)
            with home.held():
                if args.command == "nights":
                    days = [day for day in nights.load() if not args.dialogues or day.name in args.dialogues]
                    good = asyncio.run(nights.run(home, days, args.model, most, keep, _build()))
                elif args.command == "asks":
                    guard = rounds.Guard(
                        most, hours=None if args.hours == "any" else args.hours, most_week=args.most_week
                    )
                    good = asyncio.run(asks.run(home, args.model, guard, keep, _build(), only=args.dialogues))
                else:
                    good = asyncio.run(mornings.run(home, args.model, most, keep, _build(), only=args.dialogues))
            print(f"The report: {path}")
            return 0 if good else 1
        if args.command == "rounds":
            home = Home(args.home)
            home.make(args.runtime)
            return 0 if asyncio.run(_looks(args, home)) else 1
        if args.command == "run":
            home = Home(args.home)
            home.make(args.runtime)
            return asyncio.run(_played(args, home))
        if args.language != "en":
            raise Stopped("the scripted model knows the English words only")
        with tempfile.TemporaryDirectory(prefix="klepa-exam-", dir="/tmp") as folder:
            home = Home(Path(folder).resolve() / "home")
            home.make(args.runtime)
            return asyncio.run(_played(args, home))
    except (Stopped, dialogue.DialogueError, rt.HostRuntimeError) as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
