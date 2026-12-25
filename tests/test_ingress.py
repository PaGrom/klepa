"""1b-8 (#381): a big file is told at once while OpenClaw downloads it, from the raw update OpenClaw admits first."""

import json
import sqlite3
import time

import pytest

from helpers import MEMBER, OWNER
from klepa_core.botapi import LOCAL_MAX_BYTES
from klepa_core.host.ingress import IngressWatch, read_album, read_last_sent, read_later, read_received, read_update

MB = 1024 * 1024
# OpenClaw 2026.10.33's table, as its state database holds it
SCHEMA = """CREATE TABLE channel_ingress_events (
  queue_name TEXT NOT NULL, event_id TEXT NOT NULL, channel_id TEXT NOT NULL, account_id TEXT NOT NULL,
  status TEXT NOT NULL, lane_key TEXT, payload_json TEXT NOT NULL, metadata_json TEXT, received_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL, claim_token TEXT, claim_owner TEXT, claimed_at INTEGER, attempts INTEGER NOT NULL
  DEFAULT 0, last_attempt_at INTEGER, last_error TEXT, failed_reason TEXT, failed_at INTEGER, completed_at INTEGER,
  completed_metadata_json TEXT, PRIMARY KEY (queue_name, event_id)) STRICT"""


class Outbox:
    def __init__(self):
        self.sent = []
        self.keys = set()

    def enqueue_text(self, key, chat_id, text, reply_to=None, *, thread=None):
        if key in self.keys:
            return False
        self.keys.add(key)
        self.sent.append((key, chat_id, text, reply_to, thread))
        return True


class Events:
    def __init__(self):
        self.kinds = []

    def log(self, kind, data=None):
        self.kinds.append(kind)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "openclaw.sqlite"
    conn = sqlite3.connect(path)
    conn.execute(SCHEMA)
    conn.commit()
    yield path, conn
    conn.close()


def admit(conn, event_id, message, *, status="pending", channel="telegram", ago=0.0):
    update = {"update_id": int(event_id), "message": message}  # as OpenClaw 2026.10.33 keeps it
    payload = "null" if message is None else json.dumps({"version": 1, "updateId": int(event_id), "update": update})
    conn.execute(
        "INSERT INTO channel_ingress_events(queue_name, event_id, channel_id, account_id, status, payload_json, "
        "received_at, updated_at) VALUES ('telegram:default', ?, ?, 'default', ?, ?, ?, ?)",
        (event_id, channel, status, payload, *[int((time.time() - ago) * 1000)] * 2),  # OpenClaw's are in ms
    )
    conn.commit()


def a_file(sender=MEMBER, *, size=25 * MB, kind="document", chat=None, thread=None, message_id=40):
    message = {"message_id": message_id, "chat": {"id": sender if chat is None else chat}, "from": {"id": sender},
               kind: {"file_id": "f", "file_size": size}}  # fmt: skip
    if thread is not None:
        message |= {"message_thread_id": thread, "is_topic_message": True}
    return message


def watch(path, outbox=None, events=None):
    return IngressWatch(path, {MEMBER, OWNER}, outbox or Outbox(), lambda: "downloading", events or Events())


async def test_a_members_big_file_is_told_once_as_a_reply(db):
    path, conn = db
    outbox = Outbox()
    w = watch(path, outbox)
    admit(conn, "0001", a_file())
    assert await w.tick() == 1
    assert await w.tick() == 0
    assert outbox.sent == [(f"big:{MEMBER}:40", MEMBER, "downloading", 40, None)]


async def test_a_big_file_in_a_topic_is_told_in_that_topic(db):
    path, conn = db
    outbox = Outbox()
    admit(conn, "0001", a_file(thread=77))
    await watch(path, outbox).tick()
    assert outbox.sent[0][4] == 77


@pytest.mark.parametrize("kind", ["video", "audio", "voice", "animation", "video_note"])
async def test_every_kind_of_file_counts(db, kind):
    path, conn = db
    admit(conn, "0001", a_file(kind=kind))
    assert await watch(path).tick() == 1


@pytest.mark.parametrize(
    ("message", "status"),
    [
        (a_file(), "completed"),  # downloaded already: OpenClaw hands it over now
        (a_file(size=5 * MB), "pending"),  # quick to download
        (a_file(size=LOCAL_MAX_BYTES + 1), "pending"),  # too large for any Bot API: told so in its turn
        (a_file(sender=999), "pending"),  # not a member
        (a_file(chat=-100), "pending"),  # a group
        (None, "pending"),  # no payload
        ({"message_id": 40, "chat": {"id": MEMBER}, "from": {"id": MEMBER}, "text": "hi"}, "pending"),
    ],
)
async def test_nothing_else_is_told(db, message, status):
    path, conn = db
    outbox = Outbox()
    admit(conn, "0001", message, status=status)
    assert await watch(path, outbox).tick() == 0
    assert outbox.sent == []


async def test_an_update_from_hours_ago_is_not_told(db):
    """Only a download still on its way: a row OpenClaw left failed long ago is not news (a Klepa first started)."""
    path, conn = db
    admit(conn, "0001", a_file(), status="failed", ago=2 * 3600)
    assert await watch(path).tick() == 0


async def test_a_data_folder_with_odd_characters_is_read(tmp_path):
    folder = tmp_path / "data ?#%"
    folder.mkdir()
    path = folder / "openclaw.sqlite"
    conn = sqlite3.connect(path)
    conn.execute(SCHEMA)
    admit(conn, "0001", a_file())
    conn.close()
    assert await watch(path).tick() == 1


async def test_another_channels_rows_are_not_read(db):
    path, conn = db
    admit(conn, "0001", a_file(), channel="discord")
    assert await watch(path).tick() == 0


async def test_a_table_of_another_shape_is_logged_once_and_no_longer_read(tmp_path):
    path = tmp_path / "openclaw.sqlite"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE channel_ingress_events (id TEXT)")
    conn.commit()
    conn.close()
    events = Events()
    w = watch(path, events=events)
    assert await w.tick() == 0
    assert await w.tick() == 0
    assert events.kinds == ["ingress_unread"]
    assert w.unread


async def test_no_database_yet_is_looked_for_again_quietly(tmp_path):
    events = Events()
    w = watch(tmp_path / "missing.sqlite", events=events)
    assert await w.tick() == 0
    assert events.kinds == []
    assert not w.unread


async def test_a_database_without_the_table_yet_is_looked_at_again_quietly(tmp_path):
    path = tmp_path / "openclaw.sqlite"
    sqlite3.connect(path).close()
    events = Events()
    w = watch(path, events=events)
    assert await w.tick() == 0
    assert events.kinds == []
    assert not w.unread


# ---- #353, #364: the raw update at dispatch ----
def test_the_raw_update_is_read_by_its_id_while_openclaw_keeps_it(db):
    path, conn = db
    admit(conn, "0000000914022684", a_file(), status="claimed")
    message = read_update(path, 914022684)
    assert message["document"]["file_size"] == 25 * MB
    assert read_update(path, 914022685) is None  # not admitted


def test_a_completed_update_has_no_message_any_more(db):
    path, conn = db
    admit(conn, "0000000914022684", None, status="completed")
    assert read_update(path, 914022684) is None


def test_when_openclaw_took_an_update_in_is_known_in_seconds(db):
    path, conn = db
    admit(conn, "0000000914022684", a_file(), status="claimed")
    conn.execute("UPDATE channel_ingress_events SET received_at = 1797320655250")
    conn.commit()
    assert read_received(path, 914022684) == 1797320655.25
    assert read_received(path, 914022685) is None


def test_the_last_message_openclaw_sent_into_a_chat_behind_another(tmp_path):
    """#383: a long answer's last part, by the ids OpenClaw's Telegram channel keeps of what it sent."""
    path = tmp_path / "openclaw.sqlite"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE plugin_state_entries (plugin_id TEXT NOT NULL, namespace TEXT NOT NULL, entry_key TEXT NOT NULL, "
        "value_json TEXT NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER, "
        "PRIMARY KEY (plugin_id, namespace, entry_key)) STRICT"
    )
    now = int(time.time() * 1000)
    sent = "telegram.sent-messages"
    for number, (plugin, space, chat, message, at) in enumerate((
        ("telegram", sent, "222222", "99", now), ("telegram", sent, "222222", "100", now),
        ("telegram", sent, "222222", "101", now), ("telegram", sent, "111111", "105", now),
        ("telegram", sent, "222222", "900", now - 3_600_000), ("telegram", "another", "222222", "901", now),
        ("another", sent, "222222", "902", now),
    )):  # fmt: skip
        value = json.dumps({"scopeKey": "k", "chatId": chat, "messageId": message, "timestamp": at})
        conn.execute("INSERT INTO plugin_state_entries VALUES (?, ?, ?, ?, ?, NULL)",
                     (plugin, space, str(number), value, at))  # fmt: skip
    conn.commit()
    assert read_last_sent(path, 222222, 99) == 101
    assert read_last_sent(path, 222222, 101) is None  # it is the last itself
    assert read_last_sent(path, 333333, 1) is None


def test_no_table_or_no_database_reads_nothing(tmp_path):
    assert read_last_sent(tmp_path / "missing.sqlite", 1, 1) is None
    assert read_update(tmp_path / "missing.sqlite", 1) is None
    assert read_received(tmp_path / "missing.sqlite", 1) is None
    path = tmp_path / "openclaw.sqlite"
    sqlite3.connect(path).close()
    assert read_update(path, 1) is None
    assert read_received(path, 1) is None
    assert read_last_sent(path, 1, 1) is None


def test_an_albums_parts_are_read_in_their_messages_order(db):
    """#388, #560: every part of an album OpenClaw still holds, of that chat and that album alone."""
    path, conn = db

    def part(message_id, group="77001", chat=MEMBER):
        return a_file(chat, message_id=message_id) | {"media_group_id": group}

    admit(conn, "0000000000000003", part(12), status="claimed")
    admit(conn, "0000000000000002", part(11), status="claimed")
    admit(conn, "0000000000000004", part(13, group="77002"))
    admit(conn, "0000000000000005", part(14, chat=MEMBER + 1))
    admit(conn, "0000000000000006", a_file(message_id=15))
    admit(conn, "0000000000000001", None, status="completed")
    assert [message["message_id"] for message in read_album(path, MEMBER, "77001")] == [11, 12]
    assert read_album(path.with_name("missing.sqlite"), MEMBER, "77001") == []


def test_what_a_person_sent_behind_a_message_is_read_while_openclaw_has_it(db):
    """#728: of that chat alone, in the order sent, and nothing OpenClaw is done with."""
    path, conn = db
    admit(conn, "0000000000000001", a_file(message_id=9))
    admit(conn, "0000000000000003", a_file(message_id=12), status="claimed")
    admit(conn, "0000000000000002", a_file(message_id=11))
    admit(conn, "0000000000000004", a_file(message_id=13), status="failed")
    admit(conn, "0000000000000005", a_file(MEMBER + 1, message_id=14))
    admit(conn, "0000000000000006", None, status="completed")
    assert [message["message_id"] for message in read_later(path, MEMBER, 10)] == [11, 12]
    assert read_later(path.with_name("missing.sqlite"), MEMBER, 10) == []
