"""Shared test data. Synthetic members only: real names and IDs never go into the repository."""

import asyncio
import contextlib
import os
import random
import secrets
import socket
import sqlite3
from contextlib import closing

OWNER = 111111
MEMBER = 222222
STRANGER = 999999
TEST_TOKEN = "123:TEST-TOKEN"
SERVICE_TOKEN = "456:SERVICE-TOKEN"


def with_service_bot(text: str, token_file, api_root: str, *, snapshot_at="off", daily_line_at="off") -> str:
    """Config text with a service bot and the given schedule."""
    text = text.replace('snapshot_at = "off"', f'snapshot_at = "{snapshot_at}"')
    text = text.replace('daily_line_at = "off"', f'daily_line_at = "{daily_line_at}"')
    return text + f'\n[service_bot]\ntoken_file = "{token_file}"\napi_root = "{api_root}"\n'


def in_family(text: str, *, snapshot_at="off", daily_line_at="off") -> str:
    """Config text whose service part lives in the family bot (one-bot mode, 2026-12-13)."""
    text = text.replace('snapshot_at = "off"', f'snapshot_at = "{snapshot_at}"')
    text = text.replace('daily_line_at = "off"', f'daily_line_at = "{daily_line_at}"')
    return text + "\n[service_bot]\nin_family = true\n"


def with_host(
    text: str, socket_path, proxy_port: int, allow: tuple[str, ...] = (), model: str = "anthropic/claude-test"
) -> str:
    """Config text with a host: Core's own gateway, whose family bot is on the own Bot API server."""
    entries = ", ".join(f'"{entry}"' for entry in allow)
    if 'bot_api = "local"' not in text:
        text = text.replace("[telegram]\n", '[telegram]\nbot_api = "local"\n', 1)
    return text + (
        f'\n[host]\nmode = "channel"\nproxy_port = {proxy_port}\nsocket = "{socket_path}"\n'
        f'egress_allow = [{entries}]\nmodel = "{model}"\n'
    )


def channel_host(text: str) -> str:
    """#442: a config text whose [host] predates channel-only Klepa, made what Klepa accepts now: channel mode, the
    family bot allowed on the own Bot API server."""
    if 'bot_api = "local"' not in text:
        text = text.replace("[telegram]\n", '[telegram]\nbot_api = "local"\n', 1)
    if "\nmode = " not in text:
        text = text.replace("\n[host]\n", '\n[host]\nmode = "channel"\n', 1)
    return text


def free_port() -> int:
    """A port nobody listens on right now. Tests only: another process could take it first."""
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def free_ports(count: int) -> list[int]:
    """Ports nobody listens on right now, all different (#574): each socket stays bound until all are picked, and a
    port handed out again is skipped. Tests only: another process could take one first."""
    held: list[socket.socket] = []
    ports: list[int] = []
    try:
        while len(ports) < count:
            sock = socket.socket()
            held.append(sock)
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
            if port not in ports:
                ports.append(port)
    finally:
        for sock in held:
            sock.close()
    return ports


GATEWAY_PORTS = 111  # OpenClaw takes some up to its own + 110, and Core's local search its own + 5


def free_gateway_port() -> int:
    """A gateway's port with all it takes above it free (#537). Each xdist worker has blocks of its own, below the
    ports the system hands out, so no other stand's port lands in this one's. A small live run beside another one says
    KLEPA_TEST_BESIDE=1: its blocks (three workers' at most) lie above the other's."""
    worker = int(os.environ.get("PYTEST_XDIST_WORKER", "gw0").removeprefix("gw"))
    if os.environ.get("KLEPA_TEST_BESIDE"):
        worker += 6
    blocks = list(range(21_000 + worker * 3_000, 24_000 + worker * 3_000 - GATEWAY_PORTS, GATEWAY_PORTS))
    random.shuffle(blocks)
    for base in blocks:
        with contextlib.ExitStack() as held:
            try:
                for port in range(base, base + GATEWAY_PORTS):
                    held.enter_context(closing(socket.socket())).bind(("127.0.0.1", port))
            except OSError:
                continue
        return base
    raise AssertionError("no free block of ports for a gateway")


class Clock:
    """A clock that tests set by hand."""

    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


BASE_CONFIG = """
timezone = "Europe/Berlin"
locale = "en"

[paths]
data_dir = "{data_dir}"
documents_dir = "{documents_dir}"

[telegram]
token_file = "{token_file}"
api_root = "{api_root}"

[intake]
batch_window_seconds = 0.2
poll_timeout_seconds = 1
album_quiet_seconds = 0.3

[schedule]
snapshot_at = "off"
daily_line_at = "off"
full_path_at = "off"
release_check_at = "off"

[[members]]
person_id = "owner"
telegram_id = 111111
name = "Owner"
role = "owner"

[[members]]
person_id = "member"
telegram_id = 222222
name = "Member"
role = "member"
"""


def sent_texts(fake) -> list[str]:
    return [item["params"]["text"] for item in fake.sent]


def pdf(i: int) -> bytes:
    return b"%PDF-1.4\n" + f"test document {i}\n".encode() * 50


def receipts(fake) -> list[str]:
    return [text for text in sent_texts(fake) if text.startswith(("📄", "🎧"))]


def query(cfg, sql, *args):
    if not cfg.core_db_path.exists():
        return []
    with closing(sqlite3.connect(cfg.core_db_path)) as conn:
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, args).fetchall()
        except sqlite3.OperationalError:
            return []  # the schema is not created yet


def evidence_rows(cfg):
    return query(cfg, "SELECT * FROM evidence ORDER BY message_id")


def copied_count(cfg) -> int:
    return sum(1 for row in evidence_rows(cfg) if row["copy_state"] == "copied")


async def wait_until(condition, *, timeout=5.0):
    """Poll `condition()` until it is true: less often in a live run, where it mostly opens a database, for minutes."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    pause = 0.05 if os.environ.get("KLEPA_TEST_RUNTIME") else 0.01
    while not condition():
        if loop.time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(pause)


HOST_KEY = b"h" * 32  # the adapter key of tests that build the host's parts by hand


SPACES = ("shared", "personal:owner", "personal:member")  # the spaces of the test config's members


def reader_of(space, key=HOST_KEY):
    """The reader peer of a space (stage 2c-2)."""
    from klepa_core.host.peers import reader_peer

    return reader_peer(key, space)


def host_peers(key=HOST_KEY):
    """Each space's reader peer, as Core builds them."""
    from klepa_core.host.peers import Peers

    return Peers(key, SPACES)


def record(conn, record_id, *, chat_id, message_id, kind="file", name=None, mime=None, caption=None, tags=()):
    """An original as the evidence store keeps it, sent in a chat (stage 2b-2's tests)."""
    import json as _json

    person = {OWNER: "owner", MEMBER: "member"}.get(chat_id, "owner")
    conn.execute(
        "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size, sha256, "
        "received_at, message_date, channel, chat_id, message_id, update_id, authenticated_subject, ingest_key, state, "
        "caption, tags) "
        "VALUES (?, 'shared', ?, ?, ?, ?, ?, 3, ?, 't', 1700000000, 'telegram', ?, ?, ?, ?, ?, 'stored', ?, ?)",
        (
            record_id,
            kind,
            name,
            record_id,
            f"2026/10/{record_id}",
            mime,
            "a" * 64,
            chat_id,
            message_id,
            message_id,
            person,
            f"telegram:{chat_id}:{message_id}",
            caption,
            _json.dumps(list(tags)),
        ),
    )
    arrival(conn, record_id, chat_id=chat_id, message_id=message_id, caption=caption, tags=tags)


def arrival(conn, record_id, *, chat_id, message_id, caption=None, tags=(), received_at="t"):
    """A sending of a record (#62): the first one, or another of a document the space held already."""
    import json as _json

    person = {OWNER: "owner", MEMBER: "member"}.get(chat_id, "owner")
    conn.execute(
        "INSERT INTO arrival(ingest_key, evidence_id, update_id, chat_id, message_id, message_date, received_at, "
        "authenticated_subject, caption, tags) VALUES (?, ?, ?, ?, ?, 1700000000, ?, ?, ?, ?)",
        (
            f"telegram:{chat_id}:{message_id}",
            record_id,
            message_id,
            chat_id,
            message_id,
            received_at,
            person,
            caption,
            _json.dumps(list(tags)),
        ),
    )


def job_of(conn, record_id, kind, state="queued", *pages, note=None):
    """The record's job in this state; when done, its text, a page per argument (empty pages keep no row)."""
    conn.execute(
        "INSERT INTO job(evidence_id, kind, state, pages, note, created_at) VALUES (?, ?, ?, ?, ?, 1)",
        (record_id, kind, state, len(pages) if state == "done" else None, note),
    )
    conn.executemany(
        "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES (?, ?, ?, 'test', 1)",
        [(record_id, n, text) for n, text in enumerate(pages, 1) if text],
    )


LIVE_SUITES = ("KLEPA_TEST_RUNTIME", "KLEPA_TEST_PROCESSORS")


# The owner, 2026-12-05. With six (tried 2026-12-25) tests took twice as long and one failed: docs/architecture.md.
LIVE_WORKERS = 4


def live_suite_refusal(environ, numprocesses) -> str | None:
    """Why this run may not go on, or None (#71). The readers suite runs the real readers and runs alone (`-n 0`). The
    gateway suite loads launchd agents, each with a label, ports and folders of its own: up to four at a time."""
    live = [name for name in LIVE_SUITES if environ.get(name)]
    if not live or numprocesses in (None, 0):
        return None
    if live == ["KLEPA_TEST_RUNTIME"] and environ.get("KLEPA_TEST_BESIDE") and numprocesses not in (1, 2, 3):
        return "a live run beside another one has three workers at most: add -n 2"
    if live == ["KLEPA_TEST_RUNTIME"] and isinstance(numprocesses, int) and numprocesses <= LIVE_WORKERS:
        return None
    if live == ["KLEPA_TEST_RUNTIME"]:
        return f"the gateway's live suite runs on {LIVE_WORKERS} workers at most: add -n {LIVE_WORKERS} (or -n 0)"
    return f"{', '.join(live)} runs the live suite, which runs alone: add -n 0"


PLAIN_TEST_SECONDS = 150  # the slowest plain test takes some 10 s; four workers on a busy Mac make that 40


def silent_hang(environ, seconds) -> str | None:
    """Why a test that passed fails all the same, or None (#566): it sat out some 300 s timeout nobody meant."""
    if seconds < PLAIN_TEST_SECONDS or any(environ.get(name) for name in LIVE_SUITES):
        return None
    return f"passed, but after {seconds:.0f} s: something waited for a timeout that no test means to reach"


def agents_of_run() -> str:
    """How the labels of this run's gateway agents begin. Another run's are not its own to count (#834): the run's
    first process gives the name, and its workers take it over with the environment."""
    return f"klepa.gateway.test-{os.environ.setdefault('KLEPA_TEST_RUN', secrets.token_hex(3))}-"


def agents_left_behind(launchctl_list: str, prefix: str | None = None) -> list[str]:
    """The gateway agents still loaded, from `launchctl list`: this live run's, or all that begin so."""
    labels = [line.split("\t")[-1] for line in launchctl_list.splitlines()]
    return [label for label in labels if label.startswith(prefix or agents_of_run())]


def schemas_from(module, first):
    """The names of every migration's statements from `first` on, whatever the newest version is."""
    found = [name.removeprefix("SCHEMA_V") for name in vars(module) if name.startswith("SCHEMA_V")]
    return [f"SCHEMA_V{n}" for n in sorted(int(n) for n in found if n.isdigit()) if n >= first]


def at_schema_30(path):
    """A db migrated up to 30, before matters: reminders still hold their fact binding and their firings' done."""
    from unittest import mock

    import klepa_core.db as module

    conn = module.connect(path)
    names = ["SCHEMA_V31_DROP", *schemas_from(module, 31)]
    saved = [getattr(module, name) for name in names]
    for name in names:
        setattr(module, name, ())
    try:
        with (
            mock.patch("klepa_core.migrations.v31.migrate_reminders", return_value=None),
            mock.patch("klepa_core.db._v46_data", return_value=None),
        ):
            module.migrate(conn)
    finally:
        for name, statements in zip(names, saved, strict=True):
            setattr(module, name, statements)
    conn.execute("DELETE FROM schema_version WHERE version >= 31")
    return conn


def at_schema_45(path):
    """A db migrated up to 45, before bills and summaries (schema 46)."""
    from unittest import mock

    import klepa_core.db as module

    conn = module.connect(path)
    names = schemas_from(module, 46)
    saved = {name: getattr(module, name) for name in names}
    for name in names:
        setattr(module, name, ())
    try:
        with mock.patch("klepa_core.db._v46_data", return_value=None):
            module.migrate(conn)
    finally:
        for name, statements in saved.items():
            setattr(module, name, statements)
    conn.execute("DELETE FROM schema_version WHERE version >= 46")
    return conn


def item_for(conn, reminder: int) -> int:
    """The item a reminder hangs on, for a reminder a test wrote by hand (Core's own `create` makes it)."""
    from datetime import date as _date

    from klepa_core import matters
    from klepa_core.recurrence import Rule

    row = conn.execute("SELECT * FROM reminder WHERE id = ?", (reminder,)).fetchone()
    item = matters.new_item(
        conn,
        space_id=row["space_id"],
        created_by=row["created_by"],
        text=row["text"],
        on_date=_date.fromisoformat(row["start_date"]),
        rule=Rule.from_json(row["rule"]),
        todo=bool(row["until_done"]),
        now=1.0,
    )
    conn.execute("UPDATE reminder SET item_id = ? WHERE id = ?", (item, reminder))
    return item


def topic_table(conn, *rows):
    """The topics Klepa made, as Topics keeps them beside the inbound journal: (chat, purpose, thread) rows."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS topic (chat_id INTEGER NOT NULL, purpose TEXT NOT NULL, "
        "thread_id INTEGER NOT NULL, PRIMARY KEY (chat_id, purpose))"
    )
    conn.executemany("INSERT OR REPLACE INTO topic(chat_id, purpose, thread_id) VALUES (?, ?, ?)", rows)


def issue_waiting(queue):
    """Every waiting message that is ready, issued one by one as Core issues its own turns (HostQueue.issue). Returns
    the messages issued."""
    rows = queue.conn.execute(
        "SELECT m.* FROM host_message m LEFT JOIN host_update u ON u.host_message_id = m.id "
        "WHERE u.update_id IS NULL AND m.answered_at IS NULL AND m.joined_to IS NULL ORDER BY m.id"
    ).fetchall()
    issued = [queue.issue(row) for row in rows if queue.ready(row)]
    return [message for message in issued if message is not None]


def mark_answered(queue, chat_id, message=None):
    """The person's message is answered (one, or every issued one of the chat), as a closed turn leaves it."""
    now = queue.clock()
    rows = [message] if message is not None else [int(row["id"]) for row in queue.unanswered(chat_id)]
    queue.conn.executemany("UPDATE host_message SET answered_at = ? WHERE id = ?", [(now, row) for row in rows])


def told(conn):
    """What Core said in the chat about presses that were no good: OpenClaw answered their callbacks (#319)."""
    import json

    rows = conn.execute("SELECT payload FROM outbound WHERE idempotency_key LIKE 'expired:%' ORDER BY id")
    return [json.loads(row[0])["text"] for row in rows]
