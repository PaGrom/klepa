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
from klepa_core.processing.readers import ReaderFailed, Readers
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
    data = asyncio.run(Readers(poppler(tmp_path), PlainRunner()).cut(original, [3, 1], folder))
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
        asyncio.run(Readers(poppler(tmp_path), PlainRunner()).cut(original, [1], folder))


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

    async def cut(self, original, pages, folder, *, deadline=None):
        self.calls.append((original.name, list(pages)))
        if self.fail is not None:
            raise self.fail
        return b"%PDF-1.4 cut of " + ",".join(map(str, pages)).encode()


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
