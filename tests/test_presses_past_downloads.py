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


async def test_a_quick_answer_waits_for_what_the_chat_sent_before_it(fake_tg, make_config, monkeypatch):
    """A quick answer is the person's message: its callback is answered at once, its text goes after the file and the
    words sent before it (#116 review)."""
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

    async def pressed(self, update_id, c):
        order.append("press")
        self.journal.mark(update_id, "done")

    monkeypatch.setattr(Gatekeeper, "_ingest", slow_ingest)
    monkeypatch.setattr(Gatekeeper, "_reply", reply)
    monkeypatch.setattr(Gatekeeper, "_press", pressed)
    monkeypatch.setattr(Gatekeeper, "_is_answer", lambda self, c: True)
    asyncio.get_running_loop().call_later(3.0, released.set)
    fake_tg.add_document(OWNER, "big.pdf", pdf(1))
    fake_tg.add_text(OWNER, "this is the bill")
    fake_tg.press(OWNER, {"message_id": 99, "chat": {"id": OWNER, "type": "private"}, "date": 1}, "a" * 32)
    seen: dict[str, bool] = {}

    def done():
        if fake_tg.answered and "acked_early" not in seen:
            seen["acked_early"] = not released.is_set()
            released.set()
        return len(order) == 3

    await run_until(cfg, done)
    assert seen["acked_early"]
    assert order == ["file", "text", "press"]
    assert len(fake_tg.answered) == 1


async def test_a_quick_answer_waits_for_a_file_that_waits_to_be_fetched_again(fake_tg, make_config, monkeypatch):
    """#116 re-review: the chat's earlier file failed to download and waits for its retry; the quick answer pressed
    after it and after a text still comes last."""
    cfg = make_config(api_root=fake_tg.url)
    real_ingest = Gatekeeper._ingest
    order: list[str] = []

    async def ingest(self, update_id, c):
        await real_ingest(self, update_id, c)
        if update_id not in self._retry_chat:  # stored, not waiting to be fetched again
            order.append("file")

    real_reply = Gatekeeper._reply

    def reply(self, update_id, c, key):
        order.append("text")
        return real_reply(self, update_id, c, key)

    async def pressed(self, update_id, c):
        order.append("press")
        self.journal.mark(update_id, "done")

    monkeypatch.setattr(Gatekeeper, "_ingest", ingest)
    monkeypatch.setattr(Gatekeeper, "_reply", reply)
    monkeypatch.setattr(Gatekeeper, "_press", pressed)
    monkeypatch.setattr(Gatekeeper, "_is_answer", lambda self, c: True)
    fake_tg.fail("getFile", drop=True)
    fake_tg.add_document(OWNER, "big.pdf", pdf(1))
    fake_tg.add_text(OWNER, "this is the bill")
    fake_tg.press(OWNER, {"message_id": 99, "chat": {"id": OWNER, "type": "private"}, "date": 1}, "a" * 32)
    await run_until(cfg, lambda: len(order) == 3)
    assert order == ["file", "text", "press"]
