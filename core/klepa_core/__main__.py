"""The klepa command line (#242: each install has its own `klepa` command; `klepa-core` stays the entry point)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import faulthandler
import getpass
import os
import re
import select
import signal
import sqlite3
import sys
import termios
from collections.abc import Iterator
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp

from . import botapi, db, instance, macos, restore, setup
from .app import AlreadyRunning, acquire_lock, init_layout, run_service
from .config import (
    NO_HOST,
    Config,
    ConfigError,
    brave_key_stored,
    load_config,
    log_gone,
    read_service_token,
    set_web_search,
)
from .events import EventLog
from .host import install as host
from .host.reference import model_profile
from .host.runtime import HostRuntimeError, write_private
from .host.websearch import MONTH_DAYS, WebSearches
from .keys import KeyFileError, ensure_private_dir, key_from_paper, load_key, paper_copy, restore_key
from .logs import configure_logging
from .modules import command as module_command
from .rounds import command as rounds_command
from .servicebot import bind_owner_chat, new_bind_code
from .setup import MOVE_STEP_NAMES, STEP_NAMES
from .setup.discover import LOCALES
from .telegram.client import BotApi
from .watchdog import note_planned_restart

PAPER_NOTE = (
    "The snapshot signing key of this installation. Write the lines below on paper and keep the paper safe:\n"
    "the key proves that snapshots are yours. Never type it into a chat or a website.\n"
)


PASTE_SETTLE_SECONDS = 0.3  # the lines of one paste arrive together; a line typed later is not part of it


def read_paste(fd: int, settle: float = PASTE_SETTLE_SECONDS) -> str:
    """The first line, then every line that follows within `settle` seconds: the rest of the same paste. A terminal
    in canonical mode hands over one line per read, so the lines still queued are the paste's own."""
    chunks = [os.read(fd, 65536)]
    while chunks[-1] and select.select([fd], [], [], settle)[0]:
        chunks.append(os.read(fd, 65536))
    return b"".join(chunks).decode("utf-8", "replace")


@contextlib.contextmanager
def _no_echo(fd: int) -> Iterator[None]:
    old = termios.tcgetattr(fd)
    new = termios.tcgetattr(fd)
    new[3] &= ~termios.ECHO
    termios.tcsetattr(fd, termios.TCSAFLUSH, new)
    try:
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, old)


def _read_token(prompt: str = "Paste the setup-token (it is not shown): ") -> str:
    """The setup-token or another secret, never shown. From a pipe (`pbpaste | klepa host login …`), all of it; from a
    terminal, the whole paste, also when the display that printed it broke it into lines (getpass took the first line
    only, and the rest of the paste ran in the shell)."""
    if not sys.stdin.isatty():
        return sys.stdin.read()
    fd = sys.stdin.fileno()
    print(prompt, end="", flush=True)
    with _no_echo(fd):
        paste = read_paste(fd)
    print()
    return paste


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="klepa")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "run"):
        commands.add_parser(name).add_argument("--config", required=True, type=Path)
    vault_import = commands.add_parser("import-vault")  # stage 3c: the old Klepa's originals and notes
    vault_import.add_argument("--config", required=True, type=Path)
    vault_import.add_argument("--vault", required=True, type=Path)
    vault_import.add_argument("--dry-run", action="store_true")
    service_bot = commands.add_parser("service-bot").add_subparsers(dest="action", required=True)
    service_bot.add_parser("bind").add_argument("--config", required=True, type=Path)
    service = commands.add_parser("service").add_subparsers(dest="action", required=True)
    install = service.add_parser("install")
    install.add_argument("--config", required=True, type=Path)
    install.add_argument("--python", type=Path, default=Path(sys.executable))
    for name in ("uninstall", "restart", "status"):
        service.add_parser(name).add_argument(
            "--config", type=Path
        )  # optional: else the install this Python runs from (#488)
    gateway = commands.add_parser("host").add_subparsers(dest="action", required=True)
    for name in ("install", "login", "models", "status", "uninstall"):
        gateway.add_parser(name).add_argument("--config", required=True, type=Path)
    own = commands.add_parser("botapi").add_subparsers(dest="action", required=True)  # an own Bot API server, #137
    for name in ("install", "keys", "serve", "use", "leave", "status"):
        own.add_parser(name).add_argument("--config", required=True, type=Path)
    restore = commands.add_parser("restore")  # stage 4c part 4B: from a snapshot, by the owner at the Mac
    restore.add_argument("--config", required=True, type=Path)
    leave = restore.add_mutually_exclusive_group(required=True)
    leave.add_argument("--snapshot", type=Path)
    leave.add_argument("--done", action="store_true", help="leave the hold after a restore, Core stopped")
    moving = commands.add_parser("move")  # stage 6: the family moves from the old Klepa (docs/move.md)
    moving.add_argument("--config", required=True, type=Path)
    what = moving.add_mutually_exclusive_group()
    what.add_argument("--draft", action="store_true", help="write the move file from the old Klepa")
    what.add_argument("--check", action="store_true", help="say what keeps the move file from applying")
    what.add_argument("--back", action="store_true", help="emergency: stop this install, start the old Klepa again")
    setup_run = commands.add_parser("setup")  # the installer's questions (docs/setup.md)
    setup_run.add_argument("--instance")
    setup_run.add_argument("--from", dest="from_step", choices=sorted({*STEP_NAMES, *MOVE_STEP_NAMES}))
    setup_run.add_argument("--move-from", type=Path, help="prepare a move from the old Klepa there (~/.openclaw)")
    setup_run.add_argument("--yes", action="store_true", help="take every default; secrets come on stdin")
    setup_run.add_argument("--data-dir", type=Path)
    setup_run.add_argument("--documents-dir", type=Path)
    setup_run.add_argument("--timezone")
    setup_run.add_argument("--model", choices=("claude", "chatgpt"))
    setup_run.add_argument("--model-id", help="one of the models the account offers (setup lists them), as provider/id")
    setup_run.add_argument("--reading", action=argparse.BooleanOptionalAction, default=None)
    setup_run.add_argument("--service-bot", choices=("family", "separate"), help="family: one bot, with a System tab")
    setup_run.add_argument("--move-owner", help="with --move-from: the owner's Telegram id (#404)")
    setup_run.add_argument("--locale", choices=LOCALES, help="with --move-from: the family's language (#414)")
    upgrade_run = commands.add_parser("upgrade")  # the installer design, section 6: at the Mac, or Core's job
    which = upgrade_run.add_mutually_exclusive_group(required=True)
    which.add_argument("--config", type=Path)
    which.add_argument("--instance", help="the Klepa of this name; its config is the one its agent runs")
    upgrade_run.add_argument("--to", help="a release version, such as 0.3.0; the latest when left out")
    upgrade_run.add_argument("--venv", type=Path, help="the new version's venv, built already (install.sh)")
    upgrade_run.add_argument("--report", action="store_true", help="tell the owner also a failure to start (the job)")
    search = commands.add_parser("web-search").add_subparsers(dest="action", required=True)  # #63
    for name in ("key", "on", "off", "status"):
        action = search.add_parser(name)
        action.add_argument("--config", required=True, type=Path)
        if name in ("on", "off"):
            action.add_argument("--person", required=True, help="the member's person_id in the config")
    module = commands.add_parser("module").add_subparsers(dest="action", required=True)  # #635
    for name in ("check", "install", "on", "off", "remove", "list"):
        action = module.add_parser(name)
        if name in ("check", "install"):
            action.add_argument("module", help="its folder, or the name of a module shipped with Klepa")
        elif name != "list":
            action.add_argument("module", help="its id, as `module list` shows it")
        action.add_argument("--config", required=True, type=Path)
        if name in ("on", "off"):
            action.add_argument("--person", required=True, help="the member's person_id in the config")
    rounds = commands.add_parser("rounds").add_subparsers(dest="action", required=True)  # #638
    shown = rounds.add_parser("picture")
    shown.add_argument("--config", required=True, type=Path)
    shown.add_argument("--person", required=True, help="the member's person_id in the config")
    keys = commands.add_parser("keys").add_subparsers(dest="action", required=True)
    for name in ("paper-backup", "restore"):
        keys.add_parser(name).add_argument("--config", required=True, type=Path)
    return parser


EXIT_RESTART = 75  # EX_TEMPFAIL: launchd's KeepAlive starts Core again after an exit that is not clean


def stack_on_signal() -> None:
    """SIGUSR1 writes every thread's stack to stderr (launchd's core.err.log): the watchdog sends it before it restarts
    a hung Core, so what blocked the loop is on record (#491). The C-level handler runs even while the loop is stuck."""
    faulthandler.register(signal.SIGUSR1, all_threads=True)


def _serve(cfg: Config) -> int:
    """Core's run; one that ended in order is noted for the watchdog, so restarts are no crash loop (#161)."""
    stack_on_signal()
    code = asyncio.run(_run_with_signals(cfg))
    with contextlib.suppress(OSError):  # unnoted, the watchdog may count it: a false loop alert, never a lost one
        note_planned_restart(cfg.data_dir)
    return code


async def _run_with_signals(cfg: Config) -> int:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    return EXIT_RESTART if await run_service(cfg, stop) else 0


async def _bind(cfg: Config, token: str) -> int:
    code = new_bind_code()
    conn = db.connect(cfg.core_db_path)
    try:
        async with aiohttp.ClientSession() as session:
            api = BotApi(session, cfg.service_api_root, token)
            me = await api.get_me()
            print(f"From the owner's Telegram account open https://t.me/{me.get('username')}?start={code}")
            print(f"or send the service bot: /start {code}")
            chat = await bind_owner_chat(cfg, api, conn, code, lambda q: input(q).strip().lower() in {"y", "yes"})
    finally:
        conn.close()
    if chat is None:
        print("klepa: the service bot was not bound", file=sys.stderr)
        return 4
    print("klepa: the service bot is bound to the owner's chat")
    return 0


def _bind_service_bot(cfg: Config) -> int:
    if cfg.service_in_family:  # binding would poll the family bot, and the family's messages would be lost
        print("klepa: not needed in one-bot mode: the owner's chat with the family bot is the service chat",
              file=sys.stderr)  # fmt: skip
        return 2
    ensure_private_dir(cfg.data_dir)
    lock_fd = acquire_lock(cfg.data_dir / "core.lock")  # Core must not poll the service bot at the same time
    try:
        init_layout(cfg)
        return asyncio.run(_bind(cfg, read_service_token(cfg)))
    finally:
        os.close(lock_fd)


def _exclude_keys_from_backups(cfg: Config) -> None:
    """keys/ and the bot tokens never go into Time Machine backups (spec 5.3), wherever the config keeps them; nor does
    modules/, where a module may keep what it read of a person's account (#635)."""
    ensure_private_dir(cfg.modules_dir)  # tmutil refuses a path that is not there
    paths = [cfg.keys_dir, cfg.modules_dir]
    for token_file in (cfg.token_file, cfg.service_token_file):
        if token_file is not None and not token_file.is_relative_to(cfg.keys_dir):
            paths.append(token_file)
    for path in paths:
        problem = macos.exclude_from_time_machine(path)
        if problem is not None:
            print(f"klepa: warning: {path.name} is not excluded from Time Machine: {problem}", file=sys.stderr)


def _own_install(cfg: Config) -> None:
    """An install's command runs its own Python: with another's config it would migrate that one's data by its own
    version, or write its own Python into that one's agent, and its next upgrade removes that Python (#464)."""
    typed = os.environ.get("KLEPA_INSTANCE")  # only an install's command sets it
    if typed is not None and typed != (cfg.instance or ""):
        whose = f"the Klepa '{cfg.instance}'" if cfg.instance else "the unnamed Klepa"
        theirs = instance.program_root(cfg.instance) / "klepa"
        how = f"use its own command:\n{instance.command(cfg.instance)}" if theirs.exists() else "it has no command here"
        raise ConfigError(f"this config is of {whose}, not of the Klepa whose command this is; {how}")


def _service(action: str, config: Path | None) -> int:
    """The launchd commands that need no config; with one, they act on its instance (instance.py), without one on the
    install whose command was typed (#488, #501)."""
    name = instance.told(os.environ, Path(sys.prefix)) if config is None else load_config(config).instance
    who = "klepa (the unnamed install)" if name is None else f"klepa ({name})"
    if action == "uninstall":
        macos.uninstall(instance=name)
        macos.unload_gateway(instance=name)  # without Core nobody gives the gateway messages; it goes too
        print(f"{who}: the launchd agents of Core and its watchdog are removed")
    elif action == "restart":
        macos.restart(instance=name)
        print(f"{who}: Core is restarting")
    else:
        print(f"{who}: {macos.status(instance=name)}")
    return 0


def _move(cfg: Config, args: argparse.Namespace) -> int:
    from datetime import UTC, datetime

    from .move import cutover, movefile
    from .move.old import OldKlepa, OldKlepaError

    deps = cutover.Deps(old_root=cutover.old_root(cfg))  # a rehearsal's copy never moves the real one
    try:
        if args.draft:
            path = movefile.write_draft(cfg, OldKlepa.open(deps.old_root), datetime.now(UTC))
            print(f"klepa: the move file is {path}; complete it, then run:\n{cfg.locale.run('move --check')}")
            return 0
        if args.check:
            problems = movefile.check(movefile.load(cfg), OldKlepa.open(deps.old_root), cfg, datetime.now(UTC))
            for problem in problems:
                print(f"klepa: {problem}")
            again = movefile.changed(movefile.load(cfg), OldKlepa.open(deps.old_root).jobs())
            if again:
                print(f"klepa: changed since the draft, the rules will map them again: {', '.join(again)}")
            print("klepa: the move file is ready" if not problems else "klepa: the move file is not ready")
            return 1 if problems else 0
    except (movefile.MoveFileError, OldKlepaError) as exc:
        print(f"klepa: {exc}", file=sys.stderr)
        return 1
    if args.back:
        return cutover.back(cfg, deps)
    return cutover.run(cfg, args.config, deps)


def _upgrade(args: argparse.Namespace) -> int:
    from . import upgrade  # it imports the app: only for this command

    cfg: Config | None = None
    try:
        config_path = args.config or upgrade.core_config(instance.validate(args.instance))
        cfg = load_config(config_path)
        _own_install(cfg)  # before Core is stopped: the commands the upgrade itself runs would be refused after it
        outcome = upgrade.upgrade(cfg, config_path, to=args.to, venv=args.venv)
    except (upgrade.UpgradeError, ValueError) as exc:
        print(f"klepa: {exc}", file=sys.stderr)
        if args.report and cfg is not None:
            log = cfg.data_dir / "logs" / upgrade.LOG_NAME
            upgrade.tell_owner(cfg, "upgrade_not_done", version=args.to or "?", log=log)
        return 2
    print(f"klepa: {outcome.value}")
    return 0 if outcome in (upgrade.Outcome.UPGRADED, upgrade.Outcome.CURRENT) else 1


def _keys(cfg: Config, action: str) -> int:
    if action == "paper-backup":
        print(PAPER_NOTE)
        print("\n".join(paper_copy(load_key(cfg.signing_key_path))))
        return 0
    print("Type the lines of the paper copy, then press Ctrl-D:", file=sys.stderr)
    restore_key(cfg.signing_key_path, key_from_paper(sys.stdin.read()))
    print("klepa: the signing key is restored")
    return 0


_BRAVE_KEY = re.compile(r"[!-~]{1,200}")


def _web_search(cfg: Config, args: argparse.Namespace) -> int:
    """Who may search the web, and the search provider's key (#63). Each change counts from Core's next start."""
    klepa, config = cfg.locale.command, cfg.locale.config_path
    if args.action == "status":
        return _web_search_status(cfg)
    if args.action == "key":
        key = _read_token("Paste the Brave Search API key (it is not shown): ").strip()
        if not _BRAVE_KEY.fullmatch(key):
            raise ConfigError("that is not one key without spaces; nothing was stored")
        ensure_private_dir(cfg.keys_dir)
        write_private(cfg.brave_key_path, key.encode())
        print("klepa: the Brave key is stored")
    else:
        known = [member.person_id for member in cfg.members]
        if args.person not in known:
            raise ConfigError(f"no member {args.person!r} in the config; it has: {', '.join(known)}")
        people = [person for person in cfg.web_search if person != args.person]
        if args.action == "on":
            people = list(dict.fromkeys([*cfg.web_search, args.person]))
        set_web_search(args.config, people)
        print(f"klepa: web search is {args.action} for {args.person}")
        if args.action == "on" and not brave_key_stored(cfg):
            print(f"There is no Brave key yet: {klepa} web-search key --config {config}")
    print(f"It counts from Core's next start: {klepa} service restart --config {config}")
    return 0


def _web_search_status(cfg: Config) -> int:
    """Counts only: what a person searched for is theirs."""
    print("klepa: a Brave key is stored" if brave_key_stored(cfg) else "klepa: no Brave key is stored")
    counts: dict[str, int] = {}
    month = 0
    with (
        contextlib.suppress(sqlite3.OperationalError),  # no core.db yet, or one from before web search
        contextlib.closing(sqlite3.connect(f"{cfg.core_db_path.as_uri()}?mode=ro", uri=True)) as conn,
    ):
        searches = WebSearches(conn, EventLog(conn), zone=ZoneInfo(cfg.timezone))
        counts = {member.person_id: searches.today(member.person_id) for member in cfg.members}
        month = searches.in_month()
    print(f"  the household: {month} of {cfg.web_search_month} searches in the last {MONTH_DAYS} days")
    for member in cfg.members:
        on = member.person_id in cfg.web_search
        today = f", searches today: {counts.get(member.person_id, 0)}" if on else ""
        print(f"  {member.person_id}: {'on' if on else 'off'}{today}")
    return 0


def _host(cfg: Config, action: str) -> int:
    """The gateway's runtime and model access (spec 7.1). Core starts and watches the gateway itself."""
    if action == "install":
        runtime = host.install(cfg)
        print("klepa: the gateway's runtime is installed. Next:")
        klepa, config = cfg.locale.command, cfg.locale.config_path
        if cfg.host is not None and cfg.host.provider == "openai":
            print(f"  1. Sign the gateway in to ChatGPT: {klepa} host login --config {config}")
            print("     shows a link and a device code; open the link in any browser, sign in, enter the code.")
        else:
            print("  1. Give the gateway the model: in your own terminal run `claude setup-token`, then")
            print(f"     {klepa} host login --config {config}, and paste the token when it asks.")
        if cfg.host is not None and cfg.host.model is None:
            print(f"  2. Pick the model: {klepa} host models --config {config} lists those the account offers;")
            print('     put one under [host] as model = "<provider/id>".')
        print(
            f"  3. Restart Core ({klepa} service restart --config {config}): it starts the gateway and checks it "
            "before it gets messages."
        )
        print(f"  OpenClaw as the engine runs it, for your own use: {runtime.wrapper}")
        return 0
    if action == "login" and cfg.host is not None and cfg.host.provider == "openai":
        try:
            taken = host.login_device(cfg, say=print)
        except KeyboardInterrupt:
            print("\nklepa: the sign-in was stopped; the gateway starts again as before", file=sys.stderr)
            return 130
        profile = model_profile("openai")
        print(f"klepa: the gateway is signed in to ChatGPT ({profile}); OpenClaw refreshes the sign-in itself")
        print(
            {
                "now": "The running gateway uses it now.",
                "restarted": "The gateway was stopped for it: Core starts it again (if Core runs).",
            }.get(taken, "The gateway uses it when Core starts it.")
        )
        return 0
    if action == "login":
        paste = _read_token()
        taken = host.login(cfg, paste)
        size = len(host.setup_token(paste))
        print(f"klepa: the setup-token is stored for the gateway ({host.PROFILE_ID}), {size} characters")
        print(
            {
                "now": "The running gateway uses it now.",
                "restarted": "The gateway was stopped for it: Core starts it again with the new token (if Core runs).",
            }.get(taken, "The gateway reads it when Core starts it.")
        )
        return 0
    if action == "models":
        offered = host.available_models(cfg)
        if not offered:
            login = cfg.locale.run("host login")
            print(f"klepa: the account's models could not be read: sign in first:\n{login}", file=sys.stderr)
            return 1
        print("klepa: the models the account offers:")
        for key, name in offered:
            print(f"  {key}  {name}")
        print(f"Put one under [host] as host.model, then run:\n{cfg.locale.run('service restart')}")
        return 0
    if action == "status":
        for line in host.status(cfg):
            print(line)
        return 0
    host.uninstall(cfg)
    print("klepa: the gateway is unloaded; its runtime and folder stay")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    os.umask(0o077)
    try:
        if args.command == "setup":
            return setup.run(args)
        if args.command == "service" and args.action != "install":
            return _service(args.action, args.config)
        if args.command == "upgrade":
            return _upgrade(args)
        cfg = load_config(args.config)
        _own_install(cfg)
        if args.command == "init":
            init_layout(cfg)
            cfg.documents_dir.mkdir(parents=True, exist_ok=True)
            _exclude_keys_from_backups(cfg)
            print("klepa: initialized")
            return 0
        if args.command == "import-vault":
            return _import_vault(cfg, args.vault, args.dry_run)
        if args.command == "service-bot":
            return _bind_service_bot(cfg)
        if args.command == "keys":
            return _keys(cfg, args.action)
        if args.command == "web-search":
            return _web_search(cfg, args)
        if args.command == "module":
            return module_command.run(cfg, args)
        if args.command == "rounds":
            return rounds_command.run(cfg, args)
        if args.command == "restore" and args.done:
            return restore.leave_hold(cfg, agent_loaded=lambda: macos.status(instance=cfg.instance) != "not installed")
        if args.command == "restore":
            return restore.run_cli(
                cfg,
                load_key(cfg.signing_key_path),
                args.snapshot,
                agent_loaded=lambda: macos.status(instance=cfg.instance) != "not installed",
            )
        if args.command == "move":
            return _move(cfg, args)
        if args.command == "host":
            return _host(cfg, args.action)
        if args.command == "botapi":
            return _botapi(cfg, args.action, args.config)
        if args.command == "service":
            if cfg.host is None:  # #442: Core runs only with its own gateway in channel mode
                raise ConfigError(NO_HOST)
            path = macos.install(cfg, args.config, args.python)
            _exclude_keys_from_backups(cfg)
            print(f"klepa: installed {path}; Core and its watchdog now run under launchd")
            print(
                "If macOS asks whether Python may open the documents folder, allow it, then run:\n"
                + cfg.locale.run("service restart")
            )
            return 0
        configure_logging()  # launchd keeps stderr in a file: a token must never reach it
        log_gone(cfg)
        return _serve(cfg)
    except (ConfigError, KeyFileError) as exc:
        print(f"klepa: {exc}", file=sys.stderr)
        return 2
    except AlreadyRunning:
        print("klepa: another instance is running", file=sys.stderr)
        return 3

    except macos.ServiceError as exc:
        print(f"klepa: {exc}", file=sys.stderr)
        return 5
    except HostRuntimeError as exc:
        print(f"klepa: {exc}", file=sys.stderr)
        return 6
    except botapi.BotApiError as exc:
        print(f"klepa: {exc}", file=sys.stderr)
        return 7


def _botapi(cfg: Config, action: str, config_path: Path) -> int:
    """An own Telegram Bot API server (#137): the owner types the keys; nothing secret is printed."""
    if action == "keys":
        api_id = getpass.getpass("api_id from my.telegram.org (it is not shown): ")
        api_hash = getpass.getpass("api_hash (it is not shown): ")
        botapi.write_keys(cfg, api_id, api_hash)
        print("klepa: the Bot API keys are stored")
        return 0
    if action == "serve":
        botapi.serve(cfg)
        return 0
    if action == "install":
        missing = botapi.prerequisites()
        if missing:
            print("klepa: the build needs: " + "; ".join(missing), file=sys.stderr)
            return 7
        botapi.read_keys(cfg)
        print("klepa: building Telegram's Bot API server; this takes ten to twenty minutes")
        program = botapi.build(botapi.server_root(cfg))
        for problem in botapi.exclude_from_backups(cfg):
            print(f"klepa: could not keep the server's folder out of Time Machine: {problem}", file=sys.stderr)
        path = botapi.install_agent(cfg, config_path, Path(sys.executable))
        print(f"klepa: built {program} and installed {path}")
        print(f"Then run:\n{cfg.locale.run('botapi use')}")
        return 0
    if action == "status":
        print(f"klepa: the family bot is on the {botapi.status(cfg)}")
        return 0
    if action == "leave":  # #442: the move's rollback still sends the bot back itself (move/cutover.py)
        raise botapi.BotApiError(
            "Klepa runs only on its own Bot API server, so the family bot does not go back to the cloud; "
            f"where it is:\n{cfg.locale.run('botapi status')}\nand to move it back:\n{cfg.locale.run('botapi use')}"
        )
    return botapi.switch(cfg, action, say=print)


def _import_vault(cfg: Config, root: Path, dry_run: bool) -> int:
    """Stage 3c: counts and each problem's path, never a note's text."""
    from . import importer

    if not root.is_dir():
        print(f"klepa: no vault at {root}", file=sys.stderr)
        return 2
    try:
        report = importer.run(cfg, root, dry_run=dry_run)
    except AlreadyRunning:
        print(f"klepa: Core is running: stop it first:\n{cfg.locale.run('service uninstall')}", file=sys.stderr)
        return 3
    except importer.NotInitialized:
        print("klepa: run init first", file=sys.stderr)
        return 2
    print(
        f"klepa: {'would import' if dry_run else 'imported'}: originals {report.originals_new} new, "
        f"{report.originals_known} known, {report.originals_same} before; notes {report.notes_new} new, "
        f"{report.notes_changed} changed, {report.notes_same} the same; photo groups {report.groups}; "
        f"problems {len(report.problems)}"
    )
    for problem in report.problems:
        print(f"  {problem.path}: {problem.reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
