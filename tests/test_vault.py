"""Stage 3c: the old Klepa's vault, read only: its originals with their sidecars, its notes, nothing else."""

import hashlib
import os

import pytest

from klepa_core import vault


def sidecar(path, **fields):
    lines = ["---", *(f"{key}: {value}" for key, value in fields.items()), "---", "", "# Source"]
    path.with_name(path.name + ".source.md").write_text("\n".join(lines), encoding="utf-8")


def original(root, relative, data=b"%PDF-1.4 x", **fields):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    defaults = {
        "submitted_by": "Pasha",
        "telegram_user_id": "111111",
        "telegram_message_id": "42",
        "received_at": "2026-11-05T10:00:00+01:00",
        "original_filename": path.name,
        "mime_type": "application/pdf",
        "scope": "shared",
    }
    sidecar(path, **(defaults | fields))
    return path


def note(root, relative, text="---\ntype: document\nexpires: 2027-11-07\n---\n\n# Permit\nValid until 07.11.2027.\n"):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def root(tmp_path):
    return tmp_path / "Family Brain"


def test_an_original_is_read_with_its_sidecar(root):
    original(root, "raw/pasha/2026/11/Invoice 10.pdf", data=b"%PDF invoice")
    originals, notes, problems = vault.read(root)
    [item] = originals
    assert (item.path, item.name, item.kind, item.telegram_user_id, item.message_id, item.scope) == (
        "raw/pasha/2026/11/Invoice 10.pdf",
        "Invoice 10.pdf",
        "file",
        111111,
        42,
        "shared",
    )
    assert item.sha256 == hashlib.sha256(b"%PDF invoice").hexdigest()
    assert item.received_at == "2026-11-05T10:00:00+01:00"
    assert (notes, problems) == ([], [])


def test_a_voice_note_without_audio_is_its_transcript(root):
    audio = original(root, "raw/dasha/2026/09/voice.ogg", data=b"OggS", mime_type="audio/ogg")
    audio.with_name("voice.ogg.transcript.md").write_text("---\nderived: true\n---\nbuy milk\n", encoding="utf-8")
    kept = original(root, "raw/dasha/2026/10/voice-2.ogg", data=b"OggS2", mime_type="audio/ogg")
    kept.with_name("voice-2.ogg.transcript.md").write_text("call the bank\n", encoding="utf-8")
    audio.unlink()  # older than 90 days: the old Klepa kept only its sidecar and transcript
    originals, notes, _ = vault.read(root)
    assert [item.path for item in originals] == ["raw/dasha/2026/10/voice-2.ogg"]
    assert originals[0].kind == "voice"
    assert [item.path for item in notes] == ["raw/dasha/2026/09/voice.ogg.transcript.md"]


def test_only_the_listed_parts_are_imported(root):
    note(root, "wiki/documents/Permit.md")
    note(root, "wiki/tasks/Pay the bill.md")
    note(root, "CRITICAL_FACTS.md")
    note(root, "memory/2026-11-10.md")
    for skipped in (
        "memory/dreaming/rem/2026-12-01.md",
        "memory/.dreams/session-corpus/2026-12-02.txt",
        "DREAMS.md",
        "SYSTEM.md",
        "AGENTS.md",
        "_CLAUDE.md",
        "IDENTITY.md",
        "SOUL.md",
        "USER.md",
        "MEMORY.md",
        "index.md",
        "log.md",
        "Bases/Documents.base",
        "templates/document.md",
        "Logs/2026-10-17.md",
        "_trash/old.md",
        ".obsidian/app.json",
        "media/inbound/staged/x",
    ):
        note(root, skipped)
    originals, notes, problems = vault.read(root)
    assert sorted(item.path for item in notes) == [
        "CRITICAL_FACTS.md",
        "memory/2026-11-10.md",
        "wiki/documents/Permit.md",
        "wiki/tasks/Pay the bill.md",
    ]
    assert (originals, problems) == ([], [])


def test_a_link_out_of_the_vault_is_never_followed(root, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    (root / "wiki").mkdir(parents=True)
    os.symlink(outside, root / "wiki" / "link.md")
    _, notes, problems = vault.read(root)
    assert notes == []
    assert [(problem.path, problem.reason) for problem in problems] == [("wiki/link.md", "a link")]


def test_a_broken_sidecar_skips_its_original_and_is_reported(root):
    original(root, "raw/pasha/2026/11/good.pdf")
    lonely = root / "raw/pasha/2026/11/lonely.pdf"
    lonely.write_bytes(b"%PDF lonely")
    bad = original(root, "raw/pasha/2026/11/bad.pdf")
    bad.with_name("bad.pdf.source.md").write_text("no frontmatter here", encoding="utf-8")
    originals, _, problems = vault.read(root)
    assert [item.path for item in originals] == ["raw/pasha/2026/11/good.pdf"]
    assert sorted((problem.path, problem.reason) for problem in problems) == [
        ("raw/pasha/2026/11/bad.pdf", "bad sidecar"),
        ("raw/pasha/2026/11/lonely.pdf", "no sidecar"),
    ]


def test_frontmatter_reads_plain_keys_only():
    text = '---\ntype: document\nperson: "[[Pasha]]"\nassembled_from:\n  - path: x\nexpires: 2027-11-07\n---\nbody'
    assert vault.frontmatter(text) == {"type": "document", "person": "[[Pasha]]", "expires": "2027-11-07"}
    assert vault.frontmatter("no frontmatter") == {}


def test_a_date_that_cannot_be_read_is_a_problem_and_the_rest_comes(root):
    """The final review's I1."""
    original(root, "raw/pasha/2026/11/a.pdf", data=b"%PDF a")
    original(root, "raw/pasha/2026/11/b.pdf", data=b"%PDF b", received_at="5 Nov 2026")
    original(root, "raw/pasha/2026/11/c.pdf", data=b"%PDF c")
    originals, _, problems = vault.read(root)
    assert [item.path for item in originals] == ["raw/pasha/2026/11/a.pdf", "raw/pasha/2026/11/c.pdf"]
    assert [(problem.path, problem.reason) for problem in problems] == [("raw/pasha/2026/11/b.pdf", "bad date")]


def test_raw_itself_as_a_link_is_never_followed(root, tmp_path):
    """The final review's I2a."""
    outside = tmp_path / "elsewhere"
    original(outside, "secret.pdf")
    root.mkdir(parents=True)
    os.symlink(outside, root / "raw")
    originals, _, problems = vault.read(root)
    assert originals == []
    assert [(problem.path, problem.reason) for problem in problems] == [("raw", "a link")]


def test_a_linked_sidecar_is_never_read(root, tmp_path):
    """The final review's I2b: the original's metadata would come from outside the vault."""
    path = original(root, "raw/pasha/2026/11/a.pdf")
    side = path.with_name("a.pdf.source.md")
    outside = tmp_path / "outside.source.md"
    outside.write_text(side.read_text(encoding="utf-8"), encoding="utf-8")
    side.unlink()
    os.symlink(outside, side)
    originals, _, problems = vault.read(root)
    assert originals == []
    assert ("raw/pasha/2026/11/a.pdf", "no sidecar") in [(problem.path, problem.reason) for problem in problems]


def test_system_files_and_hidden_folders_are_left_out_at_any_depth(root):
    """The final review's I4: the plan's list by name, wherever it lies; memory/ only its dated summaries."""
    note(root, "wiki/documents/Permit.md")
    for skipped in ("wiki/index.md", "wiki/log.md", "wiki/templates/t.md", "wiki/_trash/x.md", "wiki/.hidden/y.md",
                    "wiki/Bases/b.md", "memory/DREAMS.md", "memory/notes.md"):  # fmt: skip
        note(root, skipped)
    note(root, "memory/2026-11-10-0930.md")
    original(root, "raw/.trash/2026/11/gone.pdf")
    originals, notes, _ = vault.read(root)
    assert sorted(item.path for item in notes) == ["memory/2026-11-10-0930.md", "wiki/documents/Permit.md"]
    assert originals == []


def test_a_file_that_cannot_be_read_is_a_problem(root):
    """The final review's M6: a file Drive cannot fetch is reported; the run goes on."""
    original(root, "raw/pasha/2026/11/a.pdf", data=b"%PDF a")
    locked = original(root, "raw/pasha/2026/11/b.pdf", data=b"%PDF b")
    locked.chmod(0)
    try:
        originals, _, problems = vault.read(root)
    finally:
        locked.chmod(0o600)
    assert [item.path for item in originals] == ["raw/pasha/2026/11/a.pdf"]
    assert [(problem.path, problem.reason) for problem in problems] == [("raw/pasha/2026/11/b.pdf", "unreadable")]


def test_a_sidecar_with_a_byte_order_mark_is_read(root):
    """The final review's M8."""
    path = original(root, "raw/pasha/2026/11/a.pdf")
    side = path.with_name("a.pdf.source.md")
    side.write_bytes(b"\xef\xbb\xbf" + side.read_bytes())
    originals, _, problems = vault.read(root)
    assert ([item.path for item in originals], problems) == (["raw/pasha/2026/11/a.pdf"], [])


def test_an_imported_mp3_is_audio_and_an_ogg_is_voice(root):
    """#392: only Telegram's own voice formats are voice notes, whose audio goes after 30 days; any other audio is a
    recording, kept for good."""
    for name in ("a.ogg", "b.OGA", "c.opus", "d.mp3", "e.m4a", "f.wav"):
        original(root, f"raw/pasha/2026/11/{name}", data=name.encode(), mime_type="audio/mpeg")
    originals, _, _ = vault.read(root)
    kinds = {item.name: item.kind for item in originals}
    assert kinds == {"a.ogg": "voice", "b.OGA": "voice", "c.opus": "voice", "d.mp3": "audio", "e.m4a": "audio",
                     "f.wav": "audio"}  # fmt: skip
