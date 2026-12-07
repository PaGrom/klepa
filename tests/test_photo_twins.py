"""One picture sent twice as a photo (the owner, 2026-12-07): Telegram compresses a photo anew at each sending, so the
second has other bytes; Core still keeps one record."""

import io
from datetime import UTC, datetime

import pytest

pytest.importorskip("PIL")
from PIL import Image, ImageDraw, ImageFont

from klepa_core import db, merge
from klepa_core.events import EventLog
from klepa_core.evidence import EvidenceStore, IncomingFile
from klepa_core.looks import same_picture

KEY = b"k" * 32
DAY = 86400
DEC5 = int(datetime(2026, 12, 5, 18, 59, tzinfo=UTC).timestamp())


def bill(amount="10 588,18", *, size=(960, 1280)) -> Image.Image:
    picture = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(picture)
    font = ImageFont.load_default(size=36)
    for row, line in enumerate(["Invoice 724/2026", "Maintenance, November", f"Total: {amount}", "Due 10.12.2026"]):
        draw.text((80, 120 + row * 90), line, fill="black", font=font)
    draw.rectangle((60, 100, 900, 520), outline="gray", width=3)
    return picture


def jpeg(picture: Image.Image, quality: int) -> bytes:
    out = io.BytesIO()
    picture.save(out, "JPEG", quality=quality)
    return out.getvalue()


def recompressed(data: bytes, quality: int = 72) -> bytes:
    """What Telegram does to a photo sent again: the same picture, compressed anew."""
    return jpeg(Image.open(io.BytesIO(data)).convert("RGB"), quality)


# ---- the comparison --------------------------------------------------------------------------------------------------
def test_a_picture_compressed_anew_is_the_same():
    first = jpeg(bill(), 87)
    assert first != recompressed(first)
    assert same_picture(first, recompressed(first))


def test_another_amount_on_the_same_bill_is_another_picture():
    assert not same_picture(jpeg(bill("10 588,18"), 87), jpeg(bill("10 588,19"), 87))


def test_another_size_is_another_picture():
    assert not same_picture(jpeg(bill(), 87), jpeg(bill(size=(1280, 960)), 87))


def test_what_is_no_picture_is_never_the_same(tmp_path):
    first = jpeg(bill(), 87)
    assert not same_picture(b"not a picture", first)
    assert not same_picture(first, tmp_path / "gone.jpg")


def test_a_path_and_bytes_compare_alike(tmp_path):
    first = jpeg(bill(), 87)
    (tmp_path / "first.jpg").write_bytes(first)
    assert same_picture(recompressed(first), tmp_path / "first.jpg")


# ---- the store -------------------------------------------------------------------------------------------------------
@pytest.fixture
def store(make_config):
    cfg = make_config()
    cfg.incoming_dir.mkdir(mode=0o700)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    return EvidenceStore(conn, cfg.incoming_dir, cfg.documents_dir, KEY, cfg.timezone, EventLog(conn))


def photo(message_id, data, *, date=DEC5, person="owner", chat=111111, album=None):
    return IncomingFile(
        update_id=1000 + message_id,
        chat_id=chat,
        message_id=message_id,
        message_date=date,
        person_id=person,
        space_id="shared",
        kind="photo",
        original_name=None,
        mime="image/jpeg",
        data=data,
        file_id=f"F{message_id}",
        file_unique_id=f"U{message_id}",
        media_group_id=album,
        caption=None,
    )


def settled(row):
    return True


def records(store):
    return store.conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]


async def test_the_same_photo_sent_again_next_day_is_one_record(store):
    first_bytes = jpeg(bill(), 87)
    first = await store.ingest(photo(481, first_bytes), settled)
    again = await store.ingest(photo(497, recompressed(first_bytes), date=DEC5 + DAY), settled)
    assert again["id"] == first["id"]
    assert records(store) == 1
    assert store.conn.execute("SELECT COUNT(*) FROM arrival").fetchone()[0] == 2


async def test_another_bill_of_the_same_look_is_its_own_record(store):
    first = await store.ingest(photo(1, jpeg(bill("10 588,18"), 87)), settled)
    other = await store.ingest(photo(2, jpeg(bill("9 120,00"), 87)), settled)
    assert other["id"] != first["id"]


async def test_a_photo_from_another_person_is_their_own_record(store):
    first_bytes = jpeg(bill(), 87)
    first = await store.ingest(photo(1, first_bytes), settled)
    other = await store.ingest(photo(2, recompressed(first_bytes), person="member", chat=222222), settled)
    assert other["id"] != first["id"]


async def test_a_photo_older_than_thirty_days_is_not_looked_at(store):
    first_bytes = jpeg(bill(), 87)
    first = await store.ingest(photo(1, first_bytes), settled)
    later = await store.ingest(photo(2, recompressed(first_bytes), date=DEC5 + 31 * DAY), settled)
    assert later["id"] != first["id"]


async def test_an_albums_photo_joins_nothing(store):
    first_bytes = jpeg(bill(), 87)
    first = await store.ingest(photo(1, first_bytes), settled)
    item = await store.ingest(photo(2, recompressed(first_bytes), album="A1"), settled)
    assert item["id"] != first["id"]


async def test_an_unsettled_photo_takes_no_arrival(store):
    first_bytes = jpeg(bill(), 87)
    first = await store.ingest(photo(1, first_bytes), lambda row: False)
    again = await store.ingest(photo(2, recompressed(first_bytes)), lambda row: False)
    assert again["id"] != first["id"]


# ---- twins already kept ----------------------------------------------------------------------------------------------
async def test_twins_kept_before_merge_into_the_first(store):
    first_bytes = jpeg(bill(), 87)
    first = await store.ingest(photo(1, first_bytes), lambda row: False)
    second = await store.ingest(photo(2, recompressed(first_bytes), date=DEC5 + DAY), lambda row: False)
    with pytest.raises(ValueError, match="twins of one space"):
        merge.merge_records(store.conn, [first["id"], second["id"]])
    assert merge.merge_records(store.conn, [first["id"], second["id"]], same_picture=True) == first["id"]
    assert records(store) == 1
    assert merge.resolve(store.conn, second["id"]) == first["id"]


def test_merging_by_picture_still_keeps_spaces_apart(store):
    store.conn.execute(
        "INSERT INTO evidence(id, space_id, kind, disk_name, incoming_path, size, sha256, received_at, message_date, "
        "channel, chat_id, message_id, update_id, authenticated_subject, ingest_key, state, copy_state) "
        "VALUES ('a', 'shared', 'photo', 'a.jpg', 'a.jpg', 1, 'x', '2026-12-05', 1, 'telegram', 1, 1, 1, 'owner', "
        "'k1', 'stored', 'pending'), ('b', 'personal:owner', 'photo', 'b.jpg', 'b.jpg', 1, 'y', '2026-12-06', 1, "
        "'telegram', 1, 2, 2, 'owner', 'k2', 'stored', 'pending')"
    )
    with pytest.raises(ValueError, match="twins of one space"):
        merge.merge_records(store.conn, ["a", "b"], same_picture=True)


def test_another_colour_of_the_same_lightness_is_another_picture():
    red, green = Image.new("RGB", (400, 300), (200, 60, 60)), Image.new("RGB", (400, 300), (77, 140, 60))
    assert not same_picture(jpeg(red, 90), jpeg(green, 90))


async def test_a_photo_sent_after_an_album_joins_none_of_its_pages(store):
    first_bytes = jpeg(bill(), 87)
    page = await store.ingest(photo(1, first_bytes, album="A1"), settled)
    alone = await store.ingest(photo(2, recompressed(first_bytes)), settled)
    assert alone["id"] != page["id"]


async def test_a_merged_photos_files_are_cleaned_though_its_bytes_differ(store):
    """The kept photo holds other bytes than its twin by nature: the cleanup checks the kept one's own bytes."""
    first_bytes = jpeg(bill(), 87)
    first = await store.ingest(photo(1, first_bytes), lambda row: False)
    second = await store.ingest(photo(2, recompressed(first_bytes), date=DEC5 + DAY), lambda row: False)
    twin = store.incoming_dir / second["incoming_path"]
    assert twin.exists()
    with db.transaction(store.conn):
        merge.merge_records(store.conn, [first["id"], second["id"]], same_picture=True)
    assert await store.clean_merged() == 1
    assert not twin.exists()
    assert (store.incoming_dir / first["incoming_path"]).exists()


async def test_a_kept_photo_changed_since_keeps_its_twins_files(store):
    first_bytes = jpeg(bill(), 87)
    first = await store.ingest(photo(1, first_bytes), lambda row: False)
    second = await store.ingest(photo(2, recompressed(first_bytes), date=DEC5 + DAY), lambda row: False)
    with db.transaction(store.conn):
        merge.merge_records(store.conn, [first["id"], second["id"]], same_picture=True)
    store.conn.execute("UPDATE evidence SET sha256 = 'other' WHERE id = ?", (first["id"],))
    assert await store.clean_merged() == 0
    assert (store.incoming_dir / second["incoming_path"]).exists()
