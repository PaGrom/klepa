"""Channel mode (v3 1b-6): the table the plugin masks members' Telegram ids, usernames and last names with."""

import asyncio
from typing import Any

from klepa_core.config import Member
from klepa_core.host.masks import REFRESH_SECONDS, RETRY_SECONDS, Masks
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
        {"id": "22222", "stand_in": "member1", "name": "Member", "last_name": "", "username": ""},
        {"id": "111111", "stand_in": "member2", "name": "Owner", "last_name": "Quaxley", "username": "annq"},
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
