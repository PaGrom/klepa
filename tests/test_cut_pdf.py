"""#126: pages cut out of a large PDF into a PDF of their own, by poppler's pdfseparate and pdfunite: a lossless copy,
stored as a record Core made from its source (its space and withholding), its pages' texts copied, its unread pages
queued for reading, never queued for extraction, and sent to the person as an original."""

import asyncio
import json
import shutil
import subprocess

import pytest

from fakereaders import PlainRunner, processing_config
from helpers import MEMBER, OWNER
from klepa_core.events import EventLog
from klepa_core.evidence import EvidenceStore
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host import cut as cut_module
from klepa_core.host.cut import Cutter, parse_pages
from klepa_core.host.pictures import Pictures
from klepa_core.host.tools import ToolBox, ToolRefused
from klepa_core.processing.readers import ReaderFailed, ReaderMissing, Readers, TooLarge
from klepa_core.processing.sandbox import ProcessingStopped, ProcessingTimeout
from test_tools import KEY, NOW, issue, signed, store

POPPLER = shutil.which("pdfseparate") and shutil.which("pdfunite") and shutil.which("cupsfilter")


def pdf_of(pages, path):
    """A PDF with one page per text, made by macOS's cupsfilter (a form feed starts a page)."""
    source = path.with_suffix(".txt")
    source.write_text("\f".join(pages) + "\n")
    path.write_bytes(subprocess.run(["cupsfilter", str(source)], capture_output=True, check=True).stdout)
    return path


def poppler(tmp_path):
    """The stand-in readers, but the real pdfseparate and pdfunite."""
    from dataclasses import replace
    from pathlib import Path

    real = {name: Path(str(shutil.which(name))) for name in ("pdfseparate", "pdfunite")}
    return replace(processing_config(tmp_path), **real)


def text_of(path):
    return subprocess.run(["pdftotext", str(path), "-"], capture_output=True, check=True, text=True).stdout


# ---- the copy itself, with the real programs -------------------------------------------------------------------------
@pytest.mark.skipif(not POPPLER, reason="poppler and cupsfilter are not installed")
def test_readers_cut_copies_the_pages_asked_in_their_order(tmp_path):
    original = pdf_of(["alpha page", "beta page", "gamma page"], tmp_path / "pack.pdf")
    folder = tmp_path / "job"
    folder.mkdir()
    data = asyncio.run(Readers(poppler(tmp_path), PlainRunner()).cut(original, [3, 1], folder, max_bytes=1 << 20))
    out = tmp_path / "cut.pdf"
    out.write_bytes(data)
    text = text_of(out)
    assert "gamma" in text
    assert "alpha" in text
    assert "beta" not in text
    assert text.index("gamma") < text.index("alpha")


@pytest.mark.skipif(not POPPLER, reason="poppler is not installed")
def test_a_broken_pdf_cannot_be_cut(tmp_path):
    original = tmp_path / "bad.pdf"
    original.write_bytes(b"not a pdf at all")
    folder = tmp_path / "job"
    folder.mkdir()
    with pytest.raises(ReaderFailed):
        asyncio.run(Readers(poppler(tmp_path), PlainRunner()).cut(original, [1], folder, max_bytes=1 << 20))


def test_a_cut_too_large_to_send_is_never_read_into_memory(tmp_path):
    original = tmp_path / "pack.pdf"
    original.write_bytes(b"one PAGEBREAK two")
    folder = tmp_path / "job"
    folder.mkdir()
    readers = Readers(processing_config(tmp_path), PlainRunner())
    assert asyncio.run(readers.cut(original, [2], folder, max_bytes=3)) == b"two"
    with pytest.raises(TooLarge) as refused:
        asyncio.run(readers.cut(original, [2], folder, max_bytes=2))
    assert refused.value.size == 3


# ---- which pages -----------------------------------------------------------------------------------------------------
def test_pages_take_numbers_and_ranges_in_the_order_given():
    assert parse_pages("3, 5-6,1", 6) == [3, 5, 6, 1]


@pytest.mark.parametrize(
    ("pages", "says"),
    [
        ("", "at least one"),
        ("1-51", "at most 50"),
        ("0", "no page 0"),
        ("4", "no page 4: the PDF has 3"),
        ("1, 1-2", "page 1 twice"),
        ("2-1", "2-1"),
        ("x", "x"),
    ],
)
def test_pages_out_of_range_repeated_or_malformed_are_refused(pages, says):
    with pytest.raises(cut_module.CutRefused, match=says):
        parse_pages(pages, 3)


# ---- the tool --------------------------------------------------------------------------------------------------------
class StubReaders:
    """Readers.cut drawing nothing: the real copy is tested above."""

    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    async def cut(self, original, pages, folder, *, max_bytes, deadline=None):
        self.calls.append((original.name, list(pages)))
        if self.fail is not None:
            raise self.fail
        data = b"%PDF-1.4 cut of " + ",".join(map(str, pages)).encode()
        if len(data) > max_bytes:
            raise TooLarge(len(data))
        return data


@pytest.fixture
def box(core_db):
    cfg, conn, _ = core_db
    persons = {member.telegram_id: member.person_id for member in cfg.members}
    names = {member.person_id: member.name for member in cfg.members}
    events = EventLog(conn)
    box = ToolBox(conn, KEY, persons, names, Outbox(conn, None, events, bot="family"), cfg.incoming_dir,
                  clock=lambda: NOW)  # fmt: skip
    box.evidence_store = EvidenceStore(conn, cfg.incoming_dir, cfg.documents_dir, b"k" * 32, cfg.timezone, events)
    return box


def armed(box, readers=None):
    readers = readers or StubReaders()
    box.pictures = Pictures(box.conn, readers, box.incoming_dir, box.incoming_dir.parent / "jobs")
    box.cutter = Cutter(box.conn, box.evidence_store, box.pictures)
    return readers


def package(box, record="d1", person="owner", *, private=False, pages=3, read=(1, 2), unread=(3,)):
    """A stored PDF of `pages` pages: `read` with their texts, `unread` waiting for the model to read them."""
    store(box.conn, record, person, "package.pdf", private=private, path=f"2026/10/{record}.pdf")
    path = box.incoming_dir / "2026" / "10" / f"{record}.pdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"%PDF-1.4 the package")
    box.conn.execute(
        "INSERT INTO job(evidence_id, kind, state, pages, created_at, ended_at) VALUES (?, 'pdf', 'done', ?, ?, ?)",
        (record, pages, NOW, NOW),
    )
    box.conn.executemany(
        "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES (?, ?, ?, 'pdftotext', ?)",
        [(record, page, f"text of page {page}", "2026-10-05T10:00:00Z") for page in read],
    )
    box.conn.executemany("INSERT INTO scan_page(evidence_id, page) VALUES (?, ?)", [(record, p) for p in unread])


def cut(box, params, run="run-1", call="c1"):
    return asyncio.run(box.call("cut_pdf", signed("cut_pdf", params, run, call)))


def made(box):
    return box.conn.execute("SELECT * FROM evidence WHERE channel = 'core'").fetchall()


def test_a_cut_has_the_pages_asked_and_their_texts_and_is_sent(box):
    issue(box.conn, OWNER, "run-1")
    package(box)
    readers = armed(box)
    answer = cut(box, {"id": "d1", "pages": "2, 1", "title": "Ticket"})
    assert (answer["sent"], answer["pages"], answer["name"]) == (True, 2, "Ticket.pdf")
    assert readers.calls == [("d1.pdf", [2, 1])]
    [row] = made(box)
    assert json.loads(row["derived_from"]) == ["d1"]
    assert row["ingest_key"] == "cut:d1:2,1"
    texts = box.conn.execute(
        "SELECT page, text FROM evidence_text WHERE evidence_id = ? ORDER BY page", (row["id"],)
    ).fetchall()
    assert [tuple(t) for t in texts] == [(1, "text of page 2"), (2, "text of page 1")]
    sent = box.conn.execute("SELECT chat_id, payload FROM outbound WHERE method = 'sendDocument'").fetchall()
    assert [(s["chat_id"], json.loads(s["payload"])["evidence_id"]) for s in sent] == [(OWNER, row["id"])]


def test_an_unread_page_is_queued_for_reading(box):
    issue(box.conn, OWNER, "run-1")
    package(box)
    armed(box)
    cut(box, {"id": "d1", "pages": "2-3"})
    [row] = made(box)
    pages = box.conn.execute("SELECT page FROM scan_page WHERE evidence_id = ?", (row["id"],)).fetchall()
    assert [tuple(page) for page in pages] == [(2,)]


def test_the_same_cut_again_returns_the_record_made(box):
    issue(box.conn, OWNER, "run-1")
    package(box)
    readers = armed(box)
    first = cut(box, {"id": "d1", "pages": "1,2"})
    again = cut(box, {"id": "d1", "pages": "1-2"}, call="c2")
    assert len(made(box)) == 1
    assert len(readers.calls) == 1  # nothing copied again
    assert first["record"] == again["record"]


def test_a_cut_keeps_the_sources_space(box):
    issue(box.conn, OWNER, "run-1")
    package(box, private=True)
    armed(box)
    cut(box, {"id": "d1", "pages": "1"})
    [row] = made(box)
    assert row["space_id"] == "personal:owner"


def test_another_persons_record_is_never_cut(box):
    issue(box.conn, MEMBER, "run-1")
    package(box, private=True)
    armed(box)
    with pytest.raises(ToolRefused):
        cut(box, {"id": "d1", "pages": "1"})
    assert made(box) == []


def test_a_cut_is_never_queued_for_extraction(box):
    issue(box.conn, OWNER, "run-1")
    package(box)
    armed(box)
    cut(box, {"id": "d1", "pages": "1"})
    [row] = made(box)
    assert "migrated" not in json.loads(row["tags"])
    jobs = box.conn.execute("SELECT state FROM job WHERE evidence_id = ?", (row["id"],)).fetchall()
    assert [tuple(job) for job in jobs] == [("done",)]


def test_a_cut_over_the_send_limit_is_refused_with_its_size(box, monkeypatch):
    issue(box.conn, OWNER, "run-1")
    package(box)
    armed(box)
    monkeypatch.setattr(cut_module, "SEND_MAX_BYTES", 10)
    with pytest.raises(ToolRefused, match="bytes"):
        cut(box, {"id": "d1", "pages": "1"})
    assert made(box) == []


def test_a_pdf_poppler_cannot_open_is_refused_plainly(box):
    issue(box.conn, OWNER, "run-1")
    package(box)
    armed(box, StubReaders(fail=ReaderFailed("pdfseparate exited with 1", 1)))
    with pytest.raises(ToolRefused, match="locked or broken"):
        cut(box, {"id": "d1", "pages": "1"})
    assert made(box) == []


def test_a_record_that_is_no_pdf_is_refused(box):
    issue(box.conn, OWNER, "run-1")
    store(box.conn, "p1", "owner", "p.jpg", mime="image/jpeg", path="2026/10/p1.jpg")
    armed(box)
    with pytest.raises(ToolRefused, match="no PDF"):
        cut(box, {"id": "p1", "pages": "1"})


def test_a_cut_follows_its_source_into_the_shared_space(box):
    """Made while the source's album may still take a private caption, the cut is its maker's own; once the album
    is quiet and the source shared, the copy pass makes the cut shared too (derived_from, as make_pdf's PDFs)."""
    issue(box.conn, OWNER, "run-1")
    package(box)
    box.conn.execute(
        "UPDATE evidence SET media_group_id = 'album', chat_id = ?, received_at = ? WHERE id = 'd1'",
        (OWNER, "2099-01-01T00:00:00Z"),
    )
    armed(box)
    cut(box, {"id": "d1", "pages": "1"})
    [row] = made(box)
    assert row["space_id"] == "personal:owner"
    box.conn.execute("UPDATE evidence SET received_at = '2026-10-05T10:00:00Z' WHERE id = 'd1'")
    assert box.evidence_store.derived_ready(row, 60.0, now=4_102_444_800.0)
    assert made(box)[0]["space_id"] == "shared"


# ---- the final review (#467) -----------------------------------------------------------------------------------------
@pytest.mark.skipif(not POPPLER, reason="poppler and cupsfilter are not installed")
def test_the_sandbox_lets_pdfseparate_and_pdfunite_run(tmp_path):
    """Task 1's check, as Core runs them: the real programs in the real sandbox."""
    from klepa_core.processing.sandbox import sandbox_available, sandbox_for

    if not sandbox_available():
        pytest.skip("sandbox-exec exists on macOS only")
    processing = poppler(tmp_path / "readers")
    original = pdf_of(["alpha page", "beta page", "gamma page"], tmp_path / "pack.pdf")
    folder = tmp_path / "jobs" / "cut"
    folder.mkdir(parents=True)
    data = asyncio.run(
        Readers(processing, sandbox_for(processing, ())).cut(original, [3, 1], folder, max_bytes=1 << 20)
    )
    out = tmp_path / "out.pdf"
    out.write_bytes(data)
    text = text_of(out)
    assert text.index("gamma") < text.index("alpha")
    assert "beta" not in text


def leftovers(box):
    jobs = box.incoming_dir.parent / "jobs"
    return sorted(path.name for path in jobs.iterdir()) if jobs.exists() else []


@pytest.mark.parametrize(
    ("fail", "says"),
    [
        (ProcessingTimeout("pdfseparate ran past 60 s"), "took too long"),
        (ProcessingStopped("pdfunite wrote past its folder's limit"), "took too long"),
        (ReaderMissing("pdfseparate"), "cannot be cut right now"),
        (ReaderFailed("pdfunite exited with 255", 255), "locked or broken"),  # an owner password, 2+ pages
    ],
)
def test_a_cut_that_cannot_finish_is_refused_plainly_and_leaves_nothing(box, fail, says):
    issue(box.conn, OWNER, "run-1")
    package(box)
    armed(box, StubReaders(fail=fail))
    with pytest.raises(ToolRefused, match=says):
        cut(box, {"id": "d1", "pages": "1,2"})
    assert made(box) == []
    assert leftovers(box) == []


def test_a_cut_out_of_time_is_not_called_broken(box, monkeypatch):
    """The deadline spent between two steps: Readers says 'had no time left', which is no broken PDF."""
    issue(box.conn, OWNER, "run-1")
    package(box)
    armed(box, StubReaders(fail=ReaderFailed("pdfseparate had no time left")))
    monkeypatch.setattr(cut_module, "CUT_SECONDS", -1.0)
    with pytest.raises(ToolRefused, match="took too long"):
        cut(box, {"id": "d1", "pages": "1"})


def test_a_cut_waits_less_than_the_shim(box):
    """The MCP shim gives up after 30 s: a cut must answer before it, as view_page does."""
    from klepa_core.host.pictures import VIEW_SECONDS

    assert cut_module.CUT_SECONDS <= 25.0
    assert VIEW_SECONDS <= cut_module.CUT_SECONDS


def test_a_source_whose_album_is_still_open_is_withheld_from_another_person(box):
    issue(box.conn, MEMBER, "run-1")
    package(box)
    box.conn.execute(
        "UPDATE evidence SET media_group_id = 'album', chat_id = ?, received_at = ? WHERE id = 'd1'",
        (OWNER, "2099-01-01T00:00:00Z"),
    )
    armed(box)
    with pytest.raises(ToolRefused, match="no such record"):
        cut(box, {"id": "d1", "pages": "1"})
    assert made(box) == []


def test_a_scanned_page_with_a_little_text_of_its_own_is_still_read_on_the_cut(box):
    """A scan keeps pdftotext's few letters (a page number) until the model reads it: still unread."""
    issue(box.conn, OWNER, "run-1")
    package(box, read=(1,), unread=(2, 3))
    box.conn.execute(
        "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) "
        "VALUES ('d1', 2, '12', 'pdftotext', '2026-10-05T10:00:00Z')"
    )
    armed(box)
    cut(box, {"id": "d1", "pages": "2-3"})
    [row] = made(box)
    pages = box.conn.execute("SELECT page FROM scan_page WHERE evidence_id = ? ORDER BY page", (row["id"],))
    assert [tuple(page) for page in pages] == [(1,), (2,)]


def test_a_cut_made_in_an_open_album_moves_with_it(box):
    issue(box.conn, OWNER, "run-1")
    package(box)
    box.conn.execute(
        "UPDATE evidence SET media_group_id = 'album', chat_id = ?, received_at = ? WHERE id = 'd1'",
        (OWNER, "2099-01-01T00:00:00Z"),
    )
    armed(box)
    cut(box, {"id": "d1", "pages": "1"})
    box.evidence_store.move_album(OWNER, "album", "personal:owner")
    assert made(box)[0]["space_id"] == "personal:owner"


def test_two_identical_cuts_at_once_make_one_record(box):
    issue(box.conn, OWNER, "run-1")
    package(box)
    armed(box)
    row = box.conn.execute("SELECT * FROM evidence WHERE id = 'd1'").fetchone()

    async def both():
        args = {"person_id": "owner", "chat_id": OWNER, "message_id": 1}
        return await asyncio.gather(box.cutter.cut(row, [1], "", **args), box.cutter.cut(row, [1], "", **args))

    first, second = asyncio.run(both())
    assert first.evidence_id == second.evidence_id
    assert len(made(box)) == 1


# ---- #470 ------------------------------------------------------------------------------------------------------------
def test_a_cut_made_before_is_sent_with_a_word_that_the_new_title_is_not_its_name(box):
    issue(box.conn, OWNER, "run-1")
    package(box)
    armed(box)
    assert "note" not in cut(box, {"id": "d1", "pages": "1", "title": "Ticket"})
    again = cut(box, {"id": "d1", "pages": "1", "title": "Boarding pass"}, call="c2")
    assert again["name"] == "Ticket.pdf"
    assert "under the name it has" in again["note"]
    assert "note" not in cut(box, {"id": "d1", "pages": "1"}, call="c3")


def test_a_cut_still_in_anothers_space_is_not_handed_over_with_its_title(box):
    """The first cut stays its maker's until the copy pass sees its source settled."""
    issue(box.conn, OWNER, "run-1")
    issue(box.conn, MEMBER, "run-2")
    package(box)
    armed(box)
    cut(box, {"id": "d1", "pages": "1", "title": "A surprise"})
    box.conn.execute("UPDATE evidence SET space_id = 'personal:owner' WHERE channel = 'core'")
    answer = cut(box, {"id": "d1", "pages": "1"}, run="run-2")
    assert answer["name"] == "package (part).pdf"
    assert len(made(box)) == 2
    again = cut(box, {"id": "d1", "pages": "1"}, run="run-2", call="c2")
    assert again["record"] == answer["record"]


def test_a_pdf_that_could_not_be_read_is_not_said_to_be_read_later(box):
    issue(box.conn, OWNER, "run-1")
    package(box)
    box.conn.execute("UPDATE job SET state = 'failed', pages = NULL")
    box.conn.execute("UPDATE evidence SET state = 'failed'")
    armed(box)
    with pytest.raises(ToolRefused, match="could not be counted"):
        cut(box, {"id": "d1", "pages": "1"})


def test_no_more_than_two_cuts_are_made_at_once(box):
    package(box)
    readers = armed(box)
    row = box.conn.execute("SELECT * FROM evidence WHERE id = 'd1'").fetchone()
    now, most = 0, 0
    real = readers.cut

    async def slow(*args, **kwargs):
        nonlocal now, most
        now += 1
        most = max(most, now)
        await asyncio.sleep(0.01)
        now -= 1
        return await real(*args, **kwargs)

    readers.cut = slow

    async def three():
        args = {"person_id": "owner", "chat_id": OWNER, "message_id": 1}
        await asyncio.gather(*(box.cutter.cut(row, [page], "", **args) for page in (1, 2, 3)))

    asyncio.run(three())
    assert (most, len(made(box))) == (2, 3)


def test_a_source_that_moved_away_while_it_was_cut_leaves_no_record(box):
    issue(box.conn, MEMBER, "run-1")
    package(box)
    readers = armed(box)
    real = readers.cut

    async def moved(*args, **kwargs):
        box.conn.execute("UPDATE evidence SET space_id = 'personal:owner' WHERE id = 'd1'")
        return await real(*args, **kwargs)

    readers.cut = moved
    with pytest.raises(ToolRefused, match="no such record"):
        cut(box, {"id": "d1", "pages": "1"})
    assert made(box) == []


def test_a_cut_of_a_merged_twin_is_the_kept_records(box):
    from klepa_core.merge import merge_records

    issue(box.conn, OWNER, "run-1")
    package(box, "d1")
    package(box, "d2")
    box.conn.execute("UPDATE evidence SET sha256 = ?, channel = 'telegram'", ("a" * 64,))
    box.conn.execute("UPDATE evidence SET received_at = '2030-01-01T00:00:00Z' WHERE id = 'd2'")
    armed(box)
    of_twin = cut(box, {"id": "d2", "pages": "1"})["record"]
    cut(box, {"id": "d2", "pages": "2"}, call="c2")
    of_kept = cut(box, {"id": "d1", "pages": "2"}, call="c3")["record"]
    assert merge_records(box.conn, ["d1", "d2"]) == "d1"
    assert cut(box, {"id": "d1", "pages": "1"}, call="c4")["record"] == of_twin
    assert cut(box, {"id": "d1", "pages": "2"}, call="c5")["record"] == of_kept


@pytest.mark.parametrize("pages", [([1], [1]), ([1], [2])])  # the same cut, and another with no slot free
def test_a_cut_that_waits_too_long_for_others_is_refused_in_time(box, monkeypatch, pages):
    package(box)
    readers = armed(box)
    row = box.conn.execute("SELECT * FROM evidence WHERE id = 'd1'").fetchone()
    monkeypatch.setattr(cut_module, "CUT_SECONDS", 0.05)
    box.cutter._slots = asyncio.Semaphore(1)
    real = readers.cut

    async def slow(*args, **kwargs):
        await asyncio.sleep(0.2)
        return await real(*args, **kwargs)

    readers.cut = slow

    async def both():
        args = {"person_id": "owner", "chat_id": OWNER, "message_id": 1}
        return await asyncio.gather(*(box.cutter.cut(row, p, "", **args) for p in pages), return_exceptions=True)

    first, second = asyncio.run(both())
    assert first.pages == 1
    assert "try again in a moment" in str(second)
    assert len(made(box)) == 1
    readers.cut = real
    assert asyncio.run(box.cutter.cut(row, pages[1], "", person_id="owner", chat_id=OWNER, message_id=1)).pages == 1
