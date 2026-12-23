"""Channel mode (v3 1b-6): the table the plugin masks members' Telegram ids, usernames and last names with."""

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from klepa_core import db
from klepa_core.config import Member
from klepa_core.host import standins
from klepa_core.host.masks import REFRESH_SECONDS, RETRY_SECONDS, UNREAD_ALERT_AFTER, Masks
from klepa_core.telegram.client import BadRequest, NotSent

OWNER = Member("p-owner", 111111, "Owner", "owner")
MEMBER = Member("p-member", 22222, "Member", "member")


class Api:
    """getChat as the Bot API answers it, or fails."""

    def __init__(self, chats: dict[int, dict[str, Any]]) -> None:
        self.chats = chats
        self.failing: set[int] = set()
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, method: str, params: dict[str, Any], *, timeout: float) -> Any:
        self.calls.append((method, params))
        chat = int(params["chat_id"])
        if chat in self.failing:
            raise NotSent("down")
        return self.chats[chat]


class Events:
    def __init__(self) -> None:
        self.logged: list[tuple[str, Any]] = []

    def log(self, kind: str, data: Any = None) -> None:
        self.logged.append((kind, data))


def chats() -> dict[int, dict[str, Any]]:
    return {
        111111: {"id": 111111, "type": "private", "first_name": "Ann", "last_name": "Quaxley", "username": "annq"},
        22222: {"id": 22222, "type": "private", "first_name": "Bob"},
    }


def test_the_table_lists_members_by_telegram_id_with_their_stand_ins_and_names():
    masks = Masks([OWNER, MEMBER], Api(chats()), Events())
    asyncio.run(masks.refresh())
    assert masks.table() == [
        {
            "id": "22222",
            "stand_in": "member1",
            "name": "Member",
            "last_name": "",
            "username": "",
            "last_names": [],
            "usernames": [],
        },
        {
            "id": "111111",
            "stand_in": "member2",
            "name": "Owner",
            "last_name": "Quaxley",
            "username": "annq",
            "last_names": [],
            "usernames": [],
        },
    ]


def test_no_table_until_every_member_was_read_once():
    """A table of ids alone would open the plugin's gate with last names and usernames unmasked (final review)."""
    api = Api(chats())
    masks = Masks([OWNER, MEMBER], api, Events())
    assert masks.table() is None
    api.failing.add(111111)
    asyncio.run(masks.refresh())
    assert masks.table() is None
    api.failing.clear()
    asyncio.run(masks.refresh())
    assert masks.table() is not None


def test_a_chat_telegram_does_not_know_counts_as_read_with_no_names():
    """A member who never wrote the bot: getChat says the chat is not found, so there is nothing to mask."""
    api = Api(chats())
    masks = Masks([OWNER, MEMBER], api, Events())
    refused = BadRequest("getChat", 400, "Bad Request: chat not found")

    async def call(method: str, params: dict[str, Any], *, timeout: float) -> Any:
        if int(params["chat_id"]) == 22222:
            raise refused
        return api.chats[int(params["chat_id"])]

    api.call = call  # type: ignore[method-assign]
    asyncio.run(masks.refresh())
    rows = {row["id"]: row for row in masks.table() or []}
    assert (rows["22222"]["last_name"], rows["22222"]["username"]) == ("", "")


def test_an_unread_member_is_asked_again_in_half_a_minute_not_an_hour():
    api = Api(chats())
    masks = Masks([OWNER, MEMBER], api, Events())
    api.failing.add(111111)
    asyncio.run(masks.refresh())
    assert masks.next_wait() == RETRY_SECONDS == 30
    api.failing.clear()
    asyncio.run(masks.refresh())
    assert masks.next_wait() == REFRESH_SECONDS


def test_a_failed_get_chat_keeps_what_was_read_before_and_is_logged_without_the_id():
    api, events = Api(chats()), Events()
    masks = Masks([OWNER, MEMBER], api, events)
    asyncio.run(masks.refresh())
    api.failing.add(111111)
    api.chats[22222] = {"id": 22222, "type": "private", "first_name": "Bob", "last_name": "Newname"}
    asyncio.run(masks.refresh())
    rows = {row["id"]: row for row in masks.table() or []}
    assert rows["111111"]["last_name"] == "Quaxley"  # kept
    assert rows["22222"]["last_name"] == "Newname"  # read anew
    assert events.logged == [("names_unread", None)]


@pytest.mark.parametrize("known", [False, True])
def test_the_owner_hears_when_nobody_can_be_answered_for_want_of_names(known):
    """#349: without everyone's names there is no mask table, and the plugin refuses every turn."""
    api, events, raised = Api(chats()), Events(), []
    masks = Masks([OWNER, MEMBER], api, events, alerts=SimpleNamespace(raise_=raised.append))  # type: ignore[arg-type]
    if known:
        asyncio.run(masks.refresh())  # read once: its names stay, and turns go on
    api.failing.add(111111)
    for _ in range(UNREAD_ALERT_AFTER - 1):
        asyncio.run(masks.refresh())
    assert raised == []
    asyncio.run(masks.refresh())
    assert raised == ([] if known else ["names_unread"])
    assert events.logged == [("names_unread", None)]  # the change, not every round


def test_a_network_away_at_the_start_is_no_word_to_the_owner():
    """It would come once the network is back, as the names are read."""
    api, raised = Api(chats()), []
    masks = Masks([OWNER, MEMBER], api, Events(), alerts=SimpleNamespace(raise_=raised.append))  # type: ignore[arg-type]
    api.failing.update((111111, 22222))
    for _ in range(UNREAD_ALERT_AFTER + 3):
        asyncio.run(masks.refresh())
    assert raised == []


def test_an_odd_answer_is_read_as_no_names():
    api = Api({111111: {"id": 111111, "last_name": 7, "username": None}, 22222: "nonsense"})  # type: ignore[dict-item]
    masks = Masks([OWNER, MEMBER], api, Events())
    asyncio.run(masks.refresh())
    assert {(row["last_name"], row["username"]) for row in masks.table() or []} == {("", "")}


def test_the_refresh_asks_get_chat_for_each_member():
    api = Api(chats())
    asyncio.run(Masks([OWNER, MEMBER], api, Events()).refresh())
    assert sorted(params["chat_id"] for method, params in api.calls if method == "getChat") == [22222, 111111]


def test_a_refused_get_chat_keeps_names_read_before():
    """A later 4xx is no proof the names are gone: keep them, or they would go unmasked for an hour (re-review A)."""
    api = Api(chats())
    masks = Masks([OWNER, MEMBER], api, Events())
    asyncio.run(masks.refresh())

    async def call(method: str, params: dict[str, Any], *, timeout: float) -> Any:
        raise BadRequest("getChat", 400, "Bad Request: chat not found")

    api.call = call  # type: ignore[method-assign]
    asyncio.run(masks.refresh())
    rows = {row["id"]: row for row in masks.table() or []}
    assert (rows["111111"]["last_name"], rows["111111"]["username"]) == ("Quaxley", "annq")


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    db.migrate(conn)
    return conn


def test_stand_ins_come_from_the_stored_index(tmp_path: Path):
    """#494: an index is the member's own, whatever their Telegram id's order among the members."""
    conn = _db()
    standins.assign(conn, [OWNER])  # the owner came first: member1
    masks = Masks([OWNER, MEMBER], Api(chats()), Events(), conn=conn, roots=(tmp_path,))
    asyncio.run(masks.refresh())
    assert {row["id"]: row["stand_in"] for row in masks.table() or []} == {"111111": "member1", "22222": "member2"}


def test_a_new_member_skips_an_index_an_agent_folder_holds(tmp_path: Path):
    conn = _db()
    standins.assign(conn, [OWNER])
    (tmp_path / "agents" / "m2").mkdir(parents=True)  # e.g. restored state of someone who left
    masks = Masks([OWNER, MEMBER], Api(chats()), Events(), conn=conn, roots=(tmp_path,))
    asyncio.run(masks.refresh())
    assert {row["id"]: row["stand_in"] for row in masks.table() or []}["22222"] == "member3"


def test_a_read_name_is_remembered_as_a_form(tmp_path: Path):
    conn = _db()
    asyncio.run(Masks([OWNER, MEMBER], Api(chats()), Events(), conn=conn, roots=(tmp_path,)).refresh())
    assert standins.forms(conn)["p-owner"] == {"last_name": ["Quaxley"], "username": ["annq"]}


def test_past_forms_travel_in_the_table(tmp_path: Path):
    """A last name changed or cleared: text stored under the old one still masks and unmasks (#494)."""
    conn = _db()
    standins.see(conn, "p-owner", "Oldname", "oldnick", 1.0)
    masks = Masks([OWNER, MEMBER], Api(chats()), Events(), conn=conn, roots=(tmp_path,))
    asyncio.run(masks.refresh())
    owner = next(row for row in masks.table() or [] if row["id"] == "111111")
    assert (owner["last_name"], owner["last_names"]) == ("Quaxley", ["Oldname"])
    assert (owner["username"], owner["usernames"]) == ("annq", ["oldnick"])


def test_the_table_is_built_by_the_refresh_not_by_each_heartbeat(tmp_path: Path):
    """table() runs every heartbeat: it serves what the last refresh worked out, without touching core.db."""
    conn = _db()
    masks = Masks([OWNER, MEMBER], Api(chats()), Events(), conn=conn, roots=(tmp_path,))
    asyncio.run(masks.refresh())
    first = masks.table()
    conn.close()  # any use of the database now raises
    assert masks.table() == first


def test_no_table_until_core_db_gave_the_indexes(tmp_path: Path, monkeypatch):
    """With core.db, a table numbered by order could name the wrong person: none until assign() succeeded (re-review
    of #507)."""
    conn = _db()
    masks = Masks([OWNER, MEMBER], Api(chats()), Events(), conn=conn, roots=(tmp_path,))

    def locked(*args: Any, **kwargs: Any) -> dict[str, int]:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(standins, "assign", locked)
    with pytest.raises(sqlite3.OperationalError):
        asyncio.run(masks.refresh())
    assert masks.table() is None


def _known(conn: sqlite3.Connection, *members: Member) -> None:
    """core.db's rows of these people, as db.seed writes them; nothing removes one."""
    for m in members:
        conn.execute("INSERT INTO member VALUES (?, ?, ?, ?)", (m.person_id, m.telegram_id, m.name, m.role))
    conn.commit()


def test_a_member_who_left_stays_masked_after_the_current_ones(tmp_path: Path):
    """#703: old texts name them still. Telegram is not asked about them, and their names go as forms read before, so
    a current member's name wins where both have it."""
    conn = _db()
    _known(conn, OWNER, MEMBER)
    standins.assign(conn, [MEMBER])
    standins.see(conn, "p-member", "Quaxley", "bobq", 1.0)
    api = Api(chats())
    masks = Masks([OWNER], api, Events(), conn=conn, roots=(tmp_path,))
    asyncio.run(masks.refresh())
    rows = masks.table() or []
    assert [row["id"] for row in rows] == ["111111", "22222"]
    assert rows[1] == {
        "id": "22222",
        "stand_in": "member1",
        "name": "Member",
        "last_name": "",
        "username": "",
        "last_names": ["Quaxley"],
        "usernames": ["bobq"],
    }
    assert [params["chat_id"] for _, params in api.calls] == [111111]
    asyncio.run(masks.refresh())
    assert masks.table() == rows


def test_one_who_left_before_the_stored_indexes_gets_one_of_their_own(tmp_path: Path):
    """#703: their id stands in the sources of facts; no name of theirs was ever stored."""
    conn = _db()
    _known(conn, OWNER, MEMBER)
    standins.assign(conn, [OWNER])
    (tmp_path / "agents" / "m2").mkdir(parents=True)
    for _ in range(2):  # and keeps it at the next start
        masks = Masks([OWNER], Api(chats()), Events(), conn=conn, roots=(tmp_path,))
        asyncio.run(masks.refresh())
        assert {row["id"]: row["stand_in"] for row in masks.table() or []} == {"111111": "member1", "22222": "member3"}


def test_a_member_who_returns_is_read_again(tmp_path: Path):
    conn = _db()
    _known(conn, OWNER, MEMBER)
    api = Api(chats())
    asyncio.run(Masks([OWNER, MEMBER], api, Events(), conn=conn, roots=(tmp_path,)).refresh())
    asyncio.run(Masks([OWNER], api, Events(), conn=conn, roots=(tmp_path,)).refresh())
    api.chats[22222]["last_name"] = "Newname"
    masks = Masks([OWNER, MEMBER], api, Events(), conn=conn, roots=(tmp_path,))
    asyncio.run(masks.refresh())
    rows = [row for row in masks.table() or [] if row["id"] == "22222"]
    assert [(row["stand_in"], row["last_name"]) for row in rows] == [("member1", "Newname")]
