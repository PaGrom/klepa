import json

import pytest

from klepa_core.cards import build_card, card_file_name, read_card, write_card

KEY = b"k" * 32
ROW = {
    "id": "ev00",
    "space_id": "shared",
    "kind": "file",
    "original_name": "Contract.pdf",
    "disk_name": "ev00-Contract.pdf",
    "mime": "application/pdf",
    "size": 3,
    "sha256": "ab" * 32,
    "received_at": "2026-09-28T10:00:00.000+00:00",
    "channel": "telegram",
    "chat_id": 111111,
    "message_id": 7,
    "authenticated_subject": "owner",
    "caption": None,
    "tags": "[]",
}


def test_card_roundtrip(tmp_path):
    card = build_card(ROW)
    path = write_card(tmp_path, card, KEY)
    assert path.name == card_file_name("ev00") == "ev00.card.json"
    assert read_card(path, KEY) == card
    assert card["card_version"] == 1
    assert card["evidence_id"] == "ev00"


def test_tampered_card_is_rejected(tmp_path):
    path = write_card(tmp_path, build_card(ROW), KEY)
    data = json.loads(path.read_text())
    data["authenticated_subject"] = "member"
    path.write_text(json.dumps(data))
    assert read_card(path, KEY) is None


def test_card_without_signature_is_rejected(tmp_path):
    path = tmp_path / "ev00.card.json"
    path.write_text(json.dumps(build_card(ROW)))
    assert read_card(path, KEY) is None


def test_card_is_written_once(tmp_path):
    write_card(tmp_path, build_card(ROW), KEY)
    with pytest.raises(FileExistsError):
        write_card(tmp_path, build_card(ROW), KEY)


def test_a_card_of_a_record_core_made_names_its_sources_in_order():
    card = build_card(ROW | {"channel": "core", "tags": '["derived"]', "derived_from": '["ev2", "ev1"]'})
    assert (card["tags"], card["derived_from"]) == (["derived"], ["ev2", "ev1"])
    assert "derived_from" not in build_card(ROW | {"derived_from": None})
    assert "derived_from" not in build_card(ROW)


# ---- #392: an expired voice record -----------------------------------------------------------------------------------
EXPIRED = ROW | {"kind": "voice", "state": "expired", "removed_at": 1_900_000_000.5, "imported_at": 1_800_000_000.0}
TEXTS = [{"page": 1, "text": "buy milk", "extractor": "whisper"}]


def test_an_expired_card_carries_its_marker_transcript_and_import_date_and_verifies(tmp_path):
    from klepa_core.cards import EXPIRED_CARD_VERSION, rewrite_card

    write_card(tmp_path, build_card(ROW), KEY)  # the card the copy wrote, before the audio went
    card = build_card(EXPIRED, TEXTS)
    assert card["card_version"] == EXPIRED_CARD_VERSION == 2
    assert (card["expired"], card["texts"], card["imported_at"]) == ({"removed_at": 1_900_000_000.5}, TEXTS,
                                                                      1_800_000_000.0)  # fmt: skip
    path = rewrite_card(tmp_path, card, KEY)
    assert read_card(path, KEY) == card
    assert sorted(item.name for item in tmp_path.iterdir()) == ["ev00.card.json"]


def test_an_old_card_still_loads(tmp_path):
    """A live record's card stays as it was (version 1, no new fields): a copy retried after the upgrade still
    matches the card an earlier attempt wrote."""
    card = build_card(ROW | {"state": "processed", "removed_at": None, "imported_at": 1.0})
    assert card == build_card(ROW)
    assert card["card_version"] == 1
    assert not {"expired", "texts", "imported_at"} & set(card)
    assert read_card(write_card(tmp_path, card, KEY), KEY) == card


def test_the_copy_check_matches_an_expired_rows_card(core_db, tmp_path):
    """The card the copy pass builds for a row (`card_for`) is the one the removal wrote: never a conflict."""
    from klepa_core.cards import card_for, rewrite_card

    _, conn, _ = core_db
    conn.execute(
        "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size, sha256, "
        "received_at, channel, chat_id, message_id, update_id, authenticated_subject, ingest_key, state, copy_state, "
        "removed_at, imported_at) VALUES ('ev00', 'shared', 'voice', 'v.ogg', 'ev00-v.ogg', '2026/09/ev00-v.ogg', "
        "'audio/ogg', 3, 'x', 't', 'telegram', 1, 1, 1, 'owner', 'k', 'expired', 'copied', 5.0, NULL)"
    )
    conn.execute(
        "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES ('ev00', 1, 'hi', 'w', 1)"
    )
    row = conn.execute("SELECT * FROM evidence WHERE id = 'ev00'").fetchone()
    card = card_for(conn, row)
    assert card["texts"] == [{"page": 1, "text": "hi", "extractor": "w"}]
    assert read_card(rewrite_card(tmp_path, card, KEY), KEY) == card_for(conn, row)
