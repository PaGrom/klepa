"""The attachment readers: what each kind of file yields, page by page, and what a reader that fails or overruns
leaves behind. They run with stand-in programs: without a sandbox everywhere, and in the real sandbox on macOS."""

import asyncio
import dataclasses
import io
import json
import os
import shutil
import sys
import threading
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from fakereaders import INSIDE, PDFTOTEXT, PlainRunner, processing_config
from klepa_core.processing import readers as readers_module
from klepa_core.processing.readers import (
    FRAGMENT_CHARS,
    OutputTooLarge,
    ReaderFailed,
    ReaderMissing,
    Readers,
    decode,
    fragments,
    program_version,
)
from klepa_core.processing.sandbox import ProcessingTimeout, Sandbox, sandbox_available, sandbox_for

# A page of a document's text layer: enough letters to be taken for text, not for a scan.
POLICY = (
    "The policy covers the house and the car against fire, theft and water damage until the end of next year, "
    "and the garden too."
)
TERMS = (
    "The terms of the policy: the deductible is one hundred euros, and claims are made within thirty days "
    "of the damage, with photos."
)


@pytest.fixture(params=["plain", "sandbox"])
def setup(request, tmp_path):
    if request.param == "sandbox" and not sandbox_available():
        pytest.skip("sandbox-exec exists on macOS only")
    processing = processing_config(tmp_path)
    runner = PlainRunner() if request.param == "plain" else Sandbox(hidden=(tmp_path / "home",))
    return processing, runner, tmp_path


def read(setup, kind, content, name="original.bin", **limits):
    processing, runner, tmp_path = setup
    source = tmp_path / "incoming" / name
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(content)
    job = tmp_path / "jobs" / kind
    job.mkdir(parents=True)
    return asyncio.run(Readers(processing, runner, **limits).read(kind, source, job))


def test_a_voice_message_is_transcribed(setup):
    pages = read(setup, "voice", b"hello there", "voice.ogg")
    assert pages.texts == ["transcript: hello there"]
    assert pages.extractor == "whisper.cpp speech.bin"


def test_a_pdf_with_a_text_layer_is_read_page_by_page(setup):
    pages = read(setup, "pdf", f"{POLICY} PAGEBREAK {TERMS}".encode(), "policy.pdf")
    assert pages.texts == [POLICY, TERMS]
    assert (pages.extractor, pages.note) == ("pdftotext", None)


def test_scans_past_the_limit_are_left_and_the_pages_say_so(setup, monkeypatch):
    """The model reads at most SCAN_PAGES scanned pages of one PDF; the note says how many it reads of how many."""
    monkeypatch.setattr(readers_module, "SCAN_PAGES", 1)
    pages = read(setup, "pdf", b"SCAN", "scan.pdf")
    assert pages.scan_pages == (1,)
    assert pages.note == "the model reads the first 1 of 2 scanned pages"


@pytest.mark.skipif(not sandbox_available(), reason="sandbox-exec exists on macOS only")
@pytest.mark.parametrize("quote", ["'", '"'])
def test_a_python_reader_installed_under_a_path_with_a_space_runs_in_the_sandbox(tmp_path, quote):
    """Under a path with a space, as in "Application Support", an installer (uv, pip) begins a Python program with a
    shell that starts its interpreter, and no shell may run in the sandbox: Core starts the interpreter itself, with the
    script (found in the live run of stage 2b-1)."""
    tool = tmp_path / "Application Support" / "bin" / "pdftotext"
    tool.parent.mkdir(parents=True)
    trampoline = "#!/bin/sh\n'''exec' " + quote + sys.executable + quote + ' "$0" "$@"\n' + "' '''\n"
    tool.write_text(f"{trampoline}import sys\n{INSIDE}\n{PDFTOTEXT}")
    tool.chmod(0o755)
    processing = dataclasses.replace(processing_config(tmp_path), pdftotext=tool)
    source = tmp_path / "incoming" / "scan.pdf"
    source.parent.mkdir()
    source.write_bytes(POLICY.encode())
    job = tmp_path / "jobs" / "scan"
    job.mkdir(parents=True)
    pages = asyncio.run(Readers(processing, sandbox_for(processing, ())).read("pdf", source, job))
    assert pages.texts == [POLICY]


def test_a_text_file_is_read_as_it_is(setup):
    pages = read(setup, "text", "notes\nline two é".encode(), "notes.txt")
    assert pages.texts == ["notes\nline two é"]
    assert (pages.extractor, pages.note) == ("text", None)


WORD = "\u0434\u043e\u0433\u043e\u0432\u043e\u0440 \u0430\u0440\u0435\u043d\u0434\u044b"  # a lease, in Russian


@pytest.mark.parametrize(
    ("data", "text"),
    [
        (WORD.encode("cp1251"), WORD),  # a CSV that Excel saved on a Russian Windows
        ("\ufeffBills;Water".encode(), "Bills;Water"),  # UTF-8 with a byte order mark
        (("Bills;" + WORD).encode("utf-16"), "Bills;" + WORD),  # UTF-16 with its mark
        (b"Bills \xff\xfe2026", "Bills \ufffd\ufffd2026"),  # nothing fits: replaced, never failed
    ],
)
def test_a_text_file_is_decoded_as_it_was_saved(data, text):
    assert decode(data) == text


def test_a_text_past_the_limit_is_kept_in_part_and_says_so(setup, monkeypatch):
    monkeypatch.setattr(readers_module, "MAX_TEXT_BYTES", 100)
    pages = read(setup, "text", b"word " * 100, "long.txt")
    assert len("".join(pages.texts)) <= 100
    assert pages.note == "the text was cut at 2 MB"


def test_a_text_a_reader_left_as_a_link_is_refused_not_followed(setup):
    """A reader broken by a planted file may leave a link where its text goes: Core may read what the reader may not,
    and must not follow it (final review, C1)."""
    secret = setup[2] / "secret.txt"
    secret.write_text("123:NOT-FOR-THE-MODEL")
    with pytest.raises(ReaderFailed, match=r"transcript\.txt is not a plain file"):
        read(setup, "voice", f"LINK {secret}".encode(), "voice.ogg")


def test_a_text_a_reader_left_as_a_pipe_fails_at_once(setup):
    """Or a pipe, which an open would wait on forever, and Core with it."""
    errors: list[str] = []

    def attempt():
        try:
            read(setup, "voice", b"PIPE", "voice.ogg")
        except ReaderFailed as exc:
            errors.append(str(exc))

    thread = threading.Thread(target=attempt, daemon=True)
    thread.start()
    thread.join(10)
    if thread.is_alive():  # free the open that waits, so that the test run ends
        os.close(os.open(setup[2] / "jobs" / "voice" / "transcript.txt", os.O_WRONLY | os.O_NONBLOCK))
        thread.join(5)
    assert errors == ["transcript.txt is not a plain file"]


def test_a_reader_that_fails_is_reported_by_its_exit_code_alone(setup):
    """Its output may carry the file's content: it never reaches the error."""
    with pytest.raises(ReaderFailed) as caught:
        read(setup, "voice", b"BROKEN secret words", "voice.ogg")
    assert str(caught.value) == "whisper-cli exited with 3"


def test_a_reader_that_overruns_is_stopped(setup):
    with pytest.raises(ProcessingTimeout):
        read(setup, "voice", b"SLOW", "voice.ogg", seconds=1.0)


def test_without_a_speech_model_a_voice_message_is_kept_unread(setup):
    processing, runner, tmp_path = setup
    no_model = (dataclasses.replace(processing, whisper_model=None), runner, tmp_path)
    with pytest.raises(ReaderFailed, match="no speech model"):
        read(no_model, "voice", b"hello", "voice.ogg")


def test_the_reader_gets_a_copy_in_its_job_folder(setup):
    """Each stand-in refuses a file outside its job folder: a reader broken by a planted file must not reach the
    other originals in incoming/."""
    _, _, tmp_path = setup
    read(setup, "document", b"text", "letter.rtf")
    assert (tmp_path / "jobs" / "document" / "input.rtf").read_bytes() == b"text"


def test_a_long_transcript_is_kept_in_fragments_cut_between_sentences(setup):
    """A page of text is what get returns at once: a long recording's transcript is kept in fragments (spec 5.4)."""
    sentence = "We need to renew the insurance before the end of the month. "
    pages = read(setup, "voice", (sentence * 200).encode(), "voice.ogg")
    assert len(pages.texts) > 1
    assert all(len(text) <= FRAGMENT_CHARS for text in pages.texts)
    assert all(text.endswith("month.") for text in pages.texts)
    assert " ".join(pages.texts) == ("transcript: " + sentence * 200).strip()


def test_a_long_text_file_is_cut_between_paragraphs(setup):
    paragraph = "A line of the family's notes about the car and the house.\n" * 10
    pages = read(setup, "text", ((paragraph + "\n") * 20).encode(), "notes.txt")
    assert len(pages.texts) > 1
    assert all(len(text) <= FRAGMENT_CHARS and text.endswith("house.") for text in pages.texts)


def test_a_text_without_breaks_is_cut_at_the_size():
    assert [len(piece) for piece in fragments("x" * 9000)] == [FRAGMENT_CHARS, FRAGMENT_CHARS, 1000]
    assert fragments("  ") == []


def test_an_image_past_the_pixel_limit_is_not_read(setup):
    """Its size is read first, from its header (spec 8: pixel limits): a small file can unpack into gigabytes."""
    with pytest.raises(ReaderFailed, match="larger than 100 megapixels"):
        read(setup, "image", b"PIXELS 20000x20000", "huge.png")


def test_an_image_whose_size_cannot_be_read_is_not_read(setup):
    with pytest.raises(ReaderFailed, match="size could not be read"):
        read(setup, "image", b"PIXELS 0x0", "broken.png")


def test_what_each_kind_of_original_lacks_to_be_read_is_named(tmp_path):
    processing = processing_config(tmp_path)
    assert Readers(processing, PlainRunner()).unavailable() == {}
    broken = dataclasses.replace(processing, whisper=tmp_path / "nowhere" / "whisper-cli", whisper_model=None)
    assert Readers(broken, PlainRunner()).unavailable() == {
        "voice": ["whisper-cli", "whisper_model"],
        "video": ["whisper-cli", "whisper_model"],
    }
    processing.pdftoppm.unlink()  # it draws a PDF's page for the model
    assert Readers(processing, PlainRunner()).unavailable() == {"pdf": ["pdftoppm"]}
    processing.ffmpeg.unlink()  # it joins a HEIC photo's tiles
    assert set(Readers(processing, PlainRunner()).unavailable()) == {"voice", "video", "image", "pdf"}


def test_without_pillow_cores_renderer_of_pages_is_named_unavailable(tmp_path, monkeypatch):
    """Core's renderer draws photos and pages for the model, and the PDFs of drafts."""
    processing = processing_config(tmp_path)
    monkeypatch.setattr(readers_module, "_has_pillow", lambda: False)
    assert Readers(processing, PlainRunner()).unavailable() == {
        "pdf": ["pillow"],
        "image": ["pillow"],
        "pages": ["pillow"],
    }


def test_a_programs_version_is_read_from_where_homebrew_put_it(tmp_path):
    """A text names the program, the model and the version that read it (spec 5.4): Homebrew keeps each version in a
    folder of its own, and its link in bin/ points there."""
    cellar = tmp_path / "Cellar" / "ffmpeg" / "8.0.1" / "bin"
    cellar.mkdir(parents=True)
    (cellar / "ffmpeg").write_text("")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "ffmpeg").symlink_to(cellar / "ffmpeg")
    assert program_version(tmp_path / "bin" / "ffmpeg") == "8.0.1"
    assert program_version(tmp_path / "elsewhere" / "ffmpeg") is None


def test_a_word_document_is_read_through_textutil(setup):
    pages = read(setup, "document", b"the lease of the flat", "lease.docx")
    assert pages.texts == ["document text: the lease of the flat"]
    assert pages.extractor == "textutil"


def test_a_word_document_that_is_a_zip_reaches_textutil_made_anew(setup):
    """By its content, whatever its name says: textutil too goes by that."""
    _, _, tmp_path = setup
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<d>the lease</d>")
        archive.writestr("word/vbaProject.bin", b"macro")
    read(setup, "document", data.getvalue(), "lease.doc")
    given = Path(json.loads((tmp_path / "jobs" / "document" / "textutil.args").read_text())[-1])
    assert given.name == "made.doc"
    with zipfile.ZipFile(given) as archive:
        assert archive.namelist() == ["[Content_Types].xml", "word/document.xml"]


def test_a_zip_that_is_no_document_is_not_read(setup):
    with pytest.raises(ReaderFailed, match="documents exited with 3"):
        read(setup, "document", b"PK and no zip", "lease.docx")


def test_a_spreadsheet_is_read_sheet_by_sheet(setup):
    """Core's own reader of spreadsheets runs as a program, in the sandbox like the others."""
    tmp_path = setup[2]
    source = tmp_path / "bills.xlsx"
    workbook = (
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
        '<sheet name="Bills" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    relations = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>'
    )
    sheet = (
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1">'
        '<c r="A1" t="inlineStr"><is><t>Water</t></is></c><c r="B1"><v>31.2</v></c></row></sheetData></worksheet>'
    )
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", relations)
        archive.writestr("xl/worksheets/sheet1.xml", sheet)
    pages = read(setup, "sheet", source.read_bytes(), "bills.xlsx")
    assert pages.texts == ["Bills\nWater\t31.2"]
    assert pages.extractor == "sheets"


def test_a_file_that_is_no_spreadsheet_fails_as_one(setup):
    with pytest.raises(ReaderFailed, match="sheets exited with 3"):
        read(setup, "sheet", b"not a zip", "fake.xlsx")


def test_a_heic_photo_is_turned_into_png_by_ffmpeg_then_read(setup):
    """Pillow cannot open HEIC, and macOS's sips cannot work in the sandbox (it reads the home folder and writes in
    the user's temporary folder): ffmpeg makes the PNG, joining an iPhone photo's tiles, and Core draws it."""
    pages = read(setup, "image", a_photo(), "photo.HEIC")
    assert pages.texts == [""]
    assert pages.pictures[1].name == "picture-1.jpg"
    folder = setup[2] / "jobs" / "image"
    assert json.loads((folder / "ffmpeg.args").read_text())[-1].endswith("joined.png")


def test_a_tiled_photo_is_measured_by_its_whole_grid(setup):
    """ffprobe names an iPhone photo's grid with its 512-pixel tiles: the limit counts the grid."""
    with pytest.raises(ReaderFailed, match="larger than 100 megapixels"):
        read(setup, "image", b"GRID 12000x9000", "photo.heic")


def test_a_videos_sound_is_transcribed(setup):
    pages = read(setup, "video", b"a birthday wish", "clip.mp4")
    assert pages.texts == ["transcript: a birthday wish"]


def test_a_video_without_sound_has_no_text_and_says_so(setup):
    pages = read(setup, "video", b"MUTE animation", "funny.mp4")
    assert (pages.texts, pages.note) == ([], "the video has no sound")


def test_a_recording_past_the_limit_is_transcribed_in_part_and_says_so(setup, monkeypatch):
    monkeypatch.setattr(readers_module, "MAX_AUDIO_SECONDS", 60)
    pages = read(setup, "voice", b"0" * (32_000 * 61 + 44), "long.ogg")  # the stand-in's WAV: 61 s of sound
    assert pages.note == "only the first 1 minutes were transcribed"


@pytest.mark.parametrize("kind", ["voice", "video"])
def test_a_silent_recording_has_no_text_and_says_so(setup, kind):
    """whisper makes words up for silence ("Thank you." for a silent video note, found in the live run of 2b-1): a
    recording whose loudest sound stays under -45 dBFS gets no text, and whisper is not run."""
    pages = read(setup, kind, b"SILENT", "circle.mp4")
    assert (pages.texts, pages.note) == ([], "the recording is silent")
    assert not (setup[2] / "jobs" / kind / "whisper-cli.args").exists()


def test_a_quiet_recording_is_still_transcribed(setup):
    read(setup, "voice", b"AUDIBLE", "voice.ogg")
    assert (setup[2] / "jobs" / "voice" / "whisper-cli.args").exists()


def test_whisper_is_told_not_to_make_up_words_for_silence(setup):
    read(setup, "voice", b"hello", "voice.ogg")
    _, _, tmp_path = setup
    assert "--suppress-nst" in json.loads((tmp_path / "jobs" / "voice" / "whisper-cli.args").read_text())


def test_a_program_gone_since_start_is_named_missing_not_failed(setup):
    """Homebrew upgrades a program under the same path: the job waits for it rather than failing for good."""
    setup[0].ffprobe.unlink()
    with pytest.raises(ReaderMissing, match="ffprobe"):
        read(setup, "image", b"receipt", "photo.jpg")


def test_a_crafted_suffix_never_reaches_a_readers_arguments(setup):
    """The name came from the sender's device: the copy keeps only a suffix of letters and digits (finding M6)."""
    read(setup, "document", b"letter", "letter.rtf -o deu")
    _, _, tmp_path = setup
    args = json.loads((tmp_path / "jobs" / "document" / "textutil.args").read_text())
    assert args[-1].endswith("/input")
    assert "deu" not in args


def test_cores_renderer_draws_a_pdf_of_the_pages_in_the_sandbox(setup):
    processing, runner, tmp_path = setup
    job = tmp_path / "jobs" / "draft"
    job.mkdir(parents=True)
    Image.new("RGB", (60, 80), "red").save(job / "page-1.jpg")
    Image.new("RGB", (60, 80), "blue").save(job / "page-2.png")
    inputs = [job / "page-1.jpg", job / "page-2.png"]
    renderer = Readers(processing, runner)
    document = asyncio.run(renderer.pages("pdf", inputs, job, max_bytes=10 << 20))
    assert document.startswith(b"%PDF-1.4")
    assert (job / "page-1.jpg").read_bytes() in document  # the JPEG as it came


def test_what_the_renderer_cannot_draw_or_draws_too_large_is_refused(setup):
    processing, runner, tmp_path = setup
    job = tmp_path / "jobs" / "draft"
    job.mkdir(parents=True)
    Image.new("RGB", (60, 80), "red").save(job / "page-1.jpg")
    (job / "page-2.jpg").write_bytes(b"not an image")
    renderer = Readers(processing, runner)
    with pytest.raises(OutputTooLarge, match=r"^document\.pdf is larger than 0 MB$"):
        asyncio.run(renderer.pages("pdf", [job / "page-1.jpg"], job, max_bytes=100))
    with pytest.raises(ReaderFailed, match=r"^pages exited with 3$"):
        asyncio.run(renderer.pages("pdf", [job / "page-1.jpg", job / "page-2.jpg"], job, max_bytes=10 << 20))


FIT = "scale='min(iw,720)':'min(ih,720)':force_original_aspect_ratio=decrease"


def test_a_heic_page_is_turned_into_a_png_no_larger_than_asked(setup):
    """An iPhone's photo is a grid of tiles, which ffmpeg 9 joins in a filter graph: the scale goes after the join.
    A HEIC with no grid takes the scale as a plain filter (both seen with the real ffmpeg 9.0.2)."""
    processing, runner, tmp_path = setup
    job = tmp_path / "jobs" / "draft"
    job.mkdir(parents=True)
    (job / "page-1.heic").write_bytes(b"heic")
    (job / "page-2.heic").write_bytes(b"heic NOGRID")
    readers = Readers(processing, runner)
    asyncio.run(readers.to_png(job / "page-1.heic", job / "page-1.png", job, max_side=720))
    args = json.loads((job / "ffmpeg.args").read_text())
    assert args[args.index("-filter_complex") + 1 :][:3] == [f"[0:g:0]{FIT}[page]", "-map", "[page]"]
    asyncio.run(readers.to_png(job / "page-2.heic", job / "page-2.png", job, max_side=720))
    args = json.loads((job / "ffmpeg.args").read_text())
    assert args[args.index("-vf") + 1] == FIT
    assert (job / "page-2.png").read_bytes() == b"heic NOGRID"


# ---- pictures for the model (stage 2c-2) ----
def a_photo(size=(1200, 900)):
    import io

    buffer = io.BytesIO()
    Image.new("RGB", size, "#c8d6e5").save(buffer, "JPEG")
    return buffer.getvalue()


def picture(setup, kind, content, name, page=1, *, side=1568, max_bytes=400_000, deadline=None):
    processing, runner, tmp_path = setup
    source = tmp_path / "incoming" / name
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(content)
    folder = tmp_path / "jobs" / f"view-{name}-{page}"
    folder.mkdir(parents=True)
    readers = Readers(processing, runner)
    return asyncio.run(readers.picture(kind, source, page, folder, side=side, max_bytes=max_bytes, deadline=deadline))


def test_a_photo_is_drawn_for_the_model_within_its_side_and_bytes(setup):
    data = picture(setup, "image", a_photo((4000, 3000)), "photo.jpg", side=800, max_bytes=120_000)
    assert data[:3] == b"\xff\xd8\xff"
    assert len(data) <= 120_000
    import io

    with Image.open(io.BytesIO(data)) as image:
        assert max(image.size) == 800


def test_a_heic_photo_is_joined_by_ffmpeg_then_drawn(setup):
    data = picture(setup, "image", a_photo(), "photo.heic")
    assert data[:3] == b"\xff\xd8\xff"
    tmp_path = setup[2]
    assert (tmp_path / "jobs" / "view-photo.heic-1" / "ffmpeg.args").exists()


def test_a_photo_too_large_is_refused_before_anything_draws_it(setup):
    with pytest.raises(ReaderFailed, match="megapixels"):
        picture(setup, "image", b"PIXELS 12000x10000", "huge.jpg")
    tmp_path = setup[2]
    assert not (tmp_path / "jobs" / "view-huge.jpg-1" / "ffmpeg.args").exists()


def test_a_photo_has_one_page_and_a_voice_message_none(setup):
    with pytest.raises(ReaderFailed, match="page"):
        picture(setup, "image", a_photo(), "photo.jpg", page=2)
    with pytest.raises(ReaderFailed, match="no pages"):
        picture(setup, "voice", b"hello", "voice.ogg")


def test_a_pdf_page_is_drawn_and_a_page_it_lacks_is_refused(setup):
    data = picture(setup, "pdf", f"{POLICY} PAGEBREAK {TERMS}".encode(), "policy.pdf", page=2)
    assert data[:3] == b"\xff\xd8\xff"
    with pytest.raises(ReaderFailed):
        picture(setup, "pdf", f"{POLICY} PAGEBREAK {TERMS}".encode(), "other.pdf", page=3)


def test_a_view_out_of_time_is_refused_at_once(setup):
    import time

    with pytest.raises(ReaderFailed, match="time"):
        picture(setup, "image", a_photo(), "late.jpg", deadline=time.monotonic() - 1)


def test_an_overview_composes_pictures_already_drawn(setup):
    processing, runner, tmp_path = setup
    folder = tmp_path / "jobs" / "sheet"
    folder.mkdir(parents=True)
    pages = []
    for n in range(3):
        path = folder / f"page-{n}.jpg"
        path.write_bytes(a_photo())
        pages.append(path)
    readers = Readers(processing, runner)
    data = asyncio.run(readers.sheet("overview", pages, 1, folder, max_bytes=400_000))
    assert data[:3] == b"\xff\xd8\xff"


def test_read_by_the_model_a_scan_has_no_text_and_names_its_scanned_pages(setup):
    processing, runner, tmp_path = setup
    source = tmp_path / "incoming" / "scan.pdf"
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(f"SCAN {POLICY}".encode())
    job = tmp_path / "jobs" / "pdf"
    job.mkdir(parents=True)
    pages = asyncio.run(Readers(processing, runner).read("pdf", source, job))
    assert pages.texts == ["", ""]
    assert pages.scan_pages == (1, 2)


def test_read_by_the_model_a_photo_gets_its_picture_drawn(setup):
    processing, runner, tmp_path = setup
    source = tmp_path / "incoming" / "photo.jpg"
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(a_photo((3000, 4000)))
    job = tmp_path / "jobs" / "image"
    job.mkdir(parents=True)
    pages = asyncio.run(Readers(processing, runner).read("image", source, job))
    assert pages.texts == [""]
    drawn = pages.pictures[1]
    assert drawn.parent == job
    with Image.open(drawn) as image:
        assert max(image.size) == 1568


def test_a_scan_needs_the_program_that_draws_its_pages(setup):
    processing, runner, _ = setup
    missing_ppm = dataclasses.replace(processing, pdftoppm=processing.pdftoppm.with_name("gone"))
    assert Readers(missing_ppm, runner).unavailable()["pdf"] == ["gone"]


def _made_pdf(*more, trailer=""):
    """A PDF of one empty page, with its table of objects."""
    objects = ["<</Type/Catalog/Pages 2 0 R>>", "<</Type/Pages/Kids[3 0 R]/Count 1>>",
               "<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>", *more]  # fmt: skip
    out, places = "%PDF-1.4\n", []
    for number, one in enumerate(objects, 1):
        places.append(len(out))
        out += f"{number} 0 obj\n{one}\nendobj\n"
    table = "".join(f"{place:010} 00000 n \n" for place in places)
    size = len(objects) + 1
    table = f"xref\n0 {size}\n0000000000 65535 f \n{table}trailer\n<</Size {size}/Root 1 0 R{trailer}>>\n"
    return (out + table + f"startxref\n{len(out)}\n%%EOF\n").encode()


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="needs poppler")
@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (
            _made_pdf(
                f"<</Filter/Standard/V 1/R 2/P -4/O<{'41' * 32}>/U<{'42' * 32}>>>",
                trailer=f"/Encrypt 4 0 R/ID[<{'43' * 16}><{'43' * 16}>]",
            ),
            "password",
        ),
        (b"%PDF-1.4\nand nothing that is one", None),
    ],
)
def test_a_pdf_with_a_password_is_told_from_a_damaged_one(tmp_path, content, reason):
    processing = dataclasses.replace(processing_config(tmp_path), pdftotext=Path(shutil.which("pdftotext")))
    with pytest.raises(ReaderFailed) as failed:
        read((processing, PlainRunner(), tmp_path), "pdf", content, "policy.pdf")
    assert (failed.value.code, failed.value.reason) == (1, reason)
