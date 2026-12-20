"""The channel feed (#442 PR 2): faketg-shaped updates reach Core as the plugin's dispatch and press facts, so the plain
suite tests the gatekeeper on channel mode's own path instead of Core's poll of the family bot."""

import re
from pathlib import Path

from channelfeed import facts_of, press_of
from helpers import MEMBER
from klepa_core.host.intake import press_update_id

PLUGIN = Path(__file__).parents[1] / "core" / "klepa_core" / "host" / "openclaw" / "adapter" / "index.ts"


def plugin_keys(block_start: str) -> set[str]:
    """The keys the plugin writes in a block of index.ts that starts with `block_start`, up to its closing `});`."""
    source = PLUGIN.read_text()
    start = source.index(block_start)
    block = source[start : source.index("});", start)]
    return set(re.findall(r"^\s*([a-z_]+):", block, flags=re.MULTILINE))


def test_a_text_update_becomes_the_plugins_dispatch_facts(channel_feed):
    update = channel_feed.tg.add_text(MEMBER, "hi")
    facts = facts_of(update)
    message = update["message"]
    assert facts == {
        "sender_id": str(MEMBER),
        "chat_id": str(MEMBER),
        "message_id": str(message["message_id"]),
        "session_key": f"agent:main:telegram:direct:{MEMBER}",
        "text": "hi",
        "date": message["date"] * 1000,
        "update_id": str(update["update_id"]),
    }


def test_the_feeds_keys_are_the_plugins(channel_feed, tmp_path):
    dispatch = {"sender_id", "message_id", "session_key"} | plugin_keys("Object.assign(facts, {")
    press = plugin_keys('await link.send("press", {')
    text = facts_of(channel_feed.tg.add_text(MEMBER, "hi", message_thread_id=7))
    photo = facts_of(channel_feed.tg.add_photo(MEMBER, b"\xff\xd8jpeg"), inbound=tmp_path, files=channel_feed.tg.files)
    pressed = press_of(channel_feed.tg.press(MEMBER, {"message_id": 3, "chat": {"id": MEMBER}}, "klepa:1"))
    assert set(text) | set(photo) == dispatch  # a topic's text and a file carry every key the plugin writes
    assert set(pressed) == press


async def test_a_photo_update_is_saved_and_kept_as_evidence(channel_feed):
    update = channel_feed.tg.add_photo(MEMBER, b"\xff\xd8jpeg-bytes")
    assert await channel_feed.send(update) is True  # a file is Core's message: no turn
    await channel_feed.settle()
    kinds = [row["kind"] for row in channel_feed.conn.execute("SELECT kind FROM evidence")]
    assert kinds == ["photo"]
    assert list(channel_feed.inbound.iterdir()) == []  # Core took the file out of OpenClaw's folder


async def test_a_press_reaches_the_intake(channel_feed):
    update = channel_feed.tg.press(MEMBER, {"message_id": 3, "chat": {"id": MEMBER}}, "klepa:42")
    assert await channel_feed.send(update) is True
    pressed = press_update_id(MEMBER, update["callback_query"]["id"])
    assert channel_feed.journal.get(pressed) is not None
