"""The setup run (installer design, section 3): one question at a time, to a running Klepa.

`klepa_core setup` asks where to keep things, what to call this Klepa, the bots' tokens and who is in the family,
then installs and starts it. It remembers what is done in `<data_dir>/setup.json` (never a secret), so a run that
stopped goes on where it was; `--from STEP` does a step again.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

STEP_NAMES = ("checks", "folders", "bot", "members", "service-bot", "model", "reading", "botapi", "paper", "start")
# stage 6, `setup --move-from`: the old Klepa's bot and people, never its token on disk, and no start (move does it)
MOVE_STEP_NAMES = ("checks", "folders", "old-bot", "old-members", "model", "reading", "botapi", "paper", "prepare")

if TYPE_CHECKING:
    from .steps import Context, Step
    from .texts import Texts
    from .ui import Asker


def choose_instance(ask: Asker, texts: Texts, agents_dir: Path, programs_home: Path) -> str:
    """This Klepa's name: `family` unless another install has it. A name another install uses is refused, unless
    its own setup is the one being resumed."""
    from ..instance import validate
    from . import discover
    from .steps import StepFailed

    used = {found.instance for found in discover.installs(agents_dir)}
    started = sorted(name for name in used if name and (programs_home / name / "setup.json").exists())
    candidates = ("family", *(f"family{n}" for n in range(2, 100)))
    # a Klepa this Mac already set up comes first: running setup again goes on with it, never starts another
    default = started[0] if started else next(name for name in candidates if name not in used)
    typed = os.environ.get("KLEPA_INSTANCE")  # set up by its own command: this one, whatever others are here (#464)
    default = typed or default
    name = ask.text("instance", default).strip()
    try:
        validate(name)
    except ValueError as exc:
        raise StepFailed(texts.get("bad_instance", name=name, why=exc)) from None
    if typed is not None and name != typed:  # its agents would run this install's Python, which an upgrade removes
        raise StepFailed(texts.get("instance_not_mine", name=name))
    if name in used and not (programs_home / name / "setup.json").exists():
        raise StepFailed(texts.get("instance_taken", name=name))
    return name


def run_steps(ctx: Context, steps: Sequence[Step], from_step: str | None = None) -> int:
    """Each step not done yet, in order; a step is marked done only after it returned. The steps are plain blocking
    code, so the first Ctrl-C stops one at once."""
    from .steps import StepFailed, StepSkipped, botapi_due
    from .ui import Missing

    if from_step is not None:
        # #536: channel mode needs the bot on the own server (review of #567, I4)
        moving = any(step.name == "botapi" for step in steps) and botapi_due(ctx, from_step)
        if ctx.progress.done("start") and (from_step != "start" or moving):
            ctx.stop_running_core()  # one poller per bot; the start step brings Core back with what changed
            ctx.progress.redo("start")
        ctx.progress.redo(from_step)
        if moving:
            ctx.progress.redo("botapi")
    pending = [step for step in steps if not ctx.progress.done(step.name)]
    if not pending:
        ctx.say("already_done", instance=ctx.instance)
        return 0
    skipped: list[str] = []
    for step in pending:
        try:
            step.run(ctx)
        except StepSkipped:
            skipped.append(step.name)
            continue
        except StepFailed as exc:
            ctx.ask.say(str(exc))
            ctx.say("resume_hint", instance=ctx.instance)
            return 1
        except Missing as exc:
            ctx.ask.say(str(exc))
            return 2
        except KeyboardInterrupt:
            ctx.say("stopped", instance=ctx.instance)
            return 130
        except Exception as exc:  # a timeout, a host or launchd error: said plainly, with how to go on
            ctx.say("unexpected", what=f"{type(exc).__name__}: {exc}")
            ctx.say("resume_hint", instance=ctx.instance)
            return 1
        ctx.progress.mark(step.name)
    for name in skipped:
        ctx.say("finish_later", instance=ctx.instance, step=name)
    return 0


def run(args: argparse.Namespace) -> int:
    from ..instance import PROGRAMS_HOME, program_root
    from . import discover, steps, ui
    from .state import Progress
    from .texts import Texts

    texts = Texts(discover.mac_locale())
    flags = {
        key: value
        for key, value in {
            "instance": args.instance,
            "data_dir": args.data_dir,
            "documents_dir": args.documents_dir,
            "timezone": args.timezone,
            "model": args.model,
            "model_id": args.model_id,
            "reading": args.reading,
            "service_mode": args.service_bot,
            "move_owner": getattr(args, "move_owner", None),
            "locale": getattr(args, "locale", None),
        }.items()
        if value is not None
    }
    asker: ui.Asker
    if args.yes:
        asker = ui.Scripted(flags, {}, read_secret=ui.secret_from_stdin, echo=True)
    else:
        asker = ui.WithFlags(ui.Terminal(texts.label, pastes={"setup_token": _paste}), flags)
    try:
        instance = choose_instance(asker, texts, Path.home() / "Library" / "LaunchAgents", PROGRAMS_HOME)
        texts.use_instance(instance)
    except (steps.StepFailed, ui.Missing) as exc:
        print(f"klepa: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    progress = Progress(program_root(instance) / "setup.json")
    stored = progress.answers.get("move_from")  # a move install goes on with the move's steps
    given = args.move_from if args.move_from is not None else (Path(stored) if stored else None)
    move_from = None if given is None else given.expanduser()
    if move_from is None and (getattr(args, "locale", None) or getattr(args, "move_owner", None)):
        print("klepa: --locale and --move-owner are for a move: give --move-from", file=sys.stderr)
        return 2
    ctx = steps.Context(instance=instance, ask=asker, progress=progress, texts=texts, move_from=move_from)
    chosen = steps.STEPS if move_from is None else steps.MOVE_STEPS
    if args.from_step is not None and args.from_step not in {step.name for step in chosen}:
        print(f"klepa: {args.from_step} is not a step of this setup", file=sys.stderr)
        return 2
    return run_steps(ctx, chosen, args.from_step)


def _paste() -> str:
    from ..__main__ import _read_token

    return _read_token()
