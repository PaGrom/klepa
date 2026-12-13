"""#116: a press is answered at once, never after a download that came before it."""

import asyncio

from helpers import OWNER, evidence_rows, pdf, run_until
from klepa_core.gatekeeper.service import Gatekeeper


async def test_a_press_is_answered_while_a_file_downloads(fake_tg, make_config, monkeypatch):
    cfg = make_config(api_root=fake_tg.url)
    released = asyncio.Event()
    real_ingest = Gatekeeper._ingest

    async def slow_ingest(self, update_id, c):
        await released.wait()  # a large file still downloading
        return await real_ingest(self, update_id, c)

    monkeypatch.setattr(Gatekeeper, "_ingest", slow_ingest)
    asyncio.get_running_loop().call_later(3.0, released.set)  # the download ends in any case
    fake_tg.add_document(OWNER, "big.pdf", pdf(1))
    fake_tg.press(OWNER, {"message_id": 99, "chat": {"id": OWNER, "type": "private"}, "date": 1}, "a" * 32)
    seen: dict[str, bool] = {}

    def done():
        if fake_tg.answered and "before_the_file" not in seen:
            seen["before_the_file"] = not released.is_set()
            released.set()
        return "before_the_file" in seen and len(evidence_rows(cfg)) == 1

    await run_until(cfg, done)
    assert seen["before_the_file"]


async def test_a_message_still_waits_for_the_file_sent_before_it(fake_tg, make_config, monkeypatch):
    """Spec 6.1 item 5 holds: only presses go past the queue."""
    cfg = make_config(api_root=fake_tg.url)
    released = asyncio.Event()
    real_ingest = Gatekeeper._ingest
    order: list[str] = []

    async def slow_ingest(self, update_id, c):
        await released.wait()
        order.append("file")
        return await real_ingest(self, update_id, c)

    real_reply = Gatekeeper._reply

    def reply(self, update_id, c, key):
        order.append("text")
        return real_reply(self, update_id, c, key)

    monkeypatch.setattr(Gatekeeper, "_ingest", slow_ingest)
    monkeypatch.setattr(Gatekeeper, "_reply", reply)
    asyncio.get_running_loop().call_later(0.5, released.set)
    fake_tg.add_document(OWNER, "big.pdf", pdf(1))
    fake_tg.add_text(OWNER, "hello")
    await run_until(cfg, lambda: len(order) == 2)
    assert order == ["file", "text"]
