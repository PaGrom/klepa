"""The channel feed (#442 PR 2): faketg-shaped updates become the facts the real plugin sends Core."""

import re
from pathlib import Path

from channelfeed import facts_of, press_of
from helpers import MEMBER

PLUGIN = Path(__file__).parents[1] / "core" / "klepa_core" / "host" / "openclaw" / "adapter" / "index.ts"


def plugin_keys(block_start: str) -> set[str]:
    """The keys the plugin writes in the block of index.ts from `block_start` to the line that closes it."""
    source = PLUGIN.read_text()
    start = source.index(block_start)
    end = re.compile(r"^\s*\}\)?;$", flags=re.MULTILINE).search(source, start)
    assert end is not None
    return set(re.findall(r"^\s*([a-z_]+):", source[start : end.start()], flags=re.MULTILINE))


async def test_a_text_update_becomes_the_plugins_dispatch_facts(fake_tg):
    update = fake_tg.add_text(MEMBER, "hi")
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


async def test_the_feeds_keys_are_the_plugins(fake_tg, tmp_path):
    dispatch = plugin_keys("const facts: Record<string, Json | undefined> = {")
    press = plugin_keys('await link.send("press", {')
    text = facts_of(fake_tg.add_text(MEMBER, "hi", message_thread_id=7))
    photo = facts_of(fake_tg.add_photo(MEMBER, b"\xff\xd8jpeg"), inbound=tmp_path, files=fake_tg.files)
    message = {"message_id": 3, "message_thread_id": 7, "chat": {"id": MEMBER}}
    pressed = press_of(fake_tg.press(MEMBER, message, "klepa:1"))
    assert set(text) | set(photo) == dispatch  # a topic's text and a file carry every key the plugin writes
    assert set(pressed) == press
    bare = press_of(fake_tg.press(MEMBER, message, "a" * 32))
    assert press - set(bare) == {"message_id"}  # an old button's press: OpenClaw lost which message it was under
