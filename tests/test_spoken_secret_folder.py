"""#1032: where the recording lies in the documents folder, once it is its speaker's alone."""

from __future__ import annotations

from klepa_core.cards import read_card
from klepa_core.db import transaction
from klepa_core.events import EventLog
from klepa_core.evidence import EvidenceStore
from klepa_core.own_voice import make_theirs
from klepa_core.privacy import PrivacyJournal
from test_retention import KEY, place, row, run, voice  # noqa: F401  (place is a fixture)


def store(place):  # noqa: F811
    conn, root = place
    return EvidenceStore(conn, root / "incoming", root / "documents", KEY, "Europe/Belgrade", EventLog(conn))


def move(place, record="v1"):  # noqa: F811
    conn, _ = place
    with transaction(conn):
        assert make_theirs(conn, record, "owner", EventLog(conn), PrivacyJournal(conn, KEY)) is not None


def files(place):  # noqa: F811
    root = place[1] / "documents"
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())


def theirs(place):  # noqa: F811
    return place[0].execute("SELECT folder FROM space WHERE space_id = 'personal:owner'").fetchone()[0]


async def test_the_audio_and_its_card_go_to_their_folder(place):  # noqa: F811
    voice(place, "v1", days_old=1)
    move(place)
    assert await store(place).copy_pending() == 1
    folder = f"{theirs(place)}/2026/01"
    assert files(place) == [f"{folder}/v1-voice.ogg", f"{folder}/v1.card.json"]
    assert read_card(place[1] / "documents" / folder / "v1.card.json", KEY)["space_id"] == "personal:owner"


async def test_the_card_alone_goes_when_the_audio_has_been_removed(place):  # noqa: F811
    """After 30 days the card holds the transcript, and it is all there is."""
    voice(place, "v1")
    await run(place)
    assert files(place) == ["Shared/2026/01/v1.card.json"]
    move(place)
    assert await store(place).copy_pending() == 1
    folder = f"{theirs(place)}/2026/01"
    assert files(place) == [f"{folder}/v1.card.json"]
    card = read_card(place[1] / "documents" / folder / "v1.card.json", KEY)
    assert (card["space_id"], card["texts"][0]["text"]) == ("personal:owner", "buy milk")
    assert (row(place, "v1")["copy_state"], row(place, "v1")["documents_path"]) == (
        "copied",
        f"{folder}/v1-voice.ogg",
    )


async def test_the_only_card_is_never_away(place, monkeypatch):  # noqa: F811
    """A stop between the two leaves both, and the next pass ends it."""
    from klepa_core import merge

    voice(place, "v1")
    await run(place)
    move(place)
    real = merge.remove_copy
    monkeypatch.setattr(merge, "remove_copy", lambda *a: (_ for _ in ()).throw(OSError(5, "stopped")))
    assert await store(place).copy_pending() == 0
    assert len(files(place)) == 2
    assert row(place, "v1")["copy_state"] == "pending"
    monkeypatch.setattr(merge, "remove_copy", real)
    assert await store(place).copy_pending() == 1
    assert files(place) == [f"{theirs(place)}/2026/01/v1.card.json"]


async def test_the_folder_away_leaves_it_for_the_next_pass(place):  # noqa: F811
    voice(place, "v1")
    await run(place)
    move(place)
    folder = place[1] / "documents"
    folder.rename(place[1] / "away")
    assert await store(place).copy_pending() == 0
    assert not folder.exists()
    (place[1] / "away").rename(folder)
    assert await store(place).copy_pending() == 1


async def test_an_audio_that_is_moved_while_the_old_ones_go_leaves_no_card_with_the_family(place, monkeypatch):  # noqa: F811
    """Retention has read its list; the record moves while an older one is dealt with."""
    from klepa_core import retention

    voice(place, "v0", days_old=40)
    voice(place, "v1", days_old=35)
    real, done = retention._expire_copy, []

    def slow(*args):
        real(*args)
        done.append(args[1])

    monkeypatch.setattr(retention, "_expire_copy", slow)
    log = EventLog.log

    def moved(self, kind, *args, **kwargs):
        log(self, kind, *args, **kwargs)
        if kind == "voice_removed" and len(done) == 1:
            move(place)

    monkeypatch.setattr(EventLog, "log", moved)
    await run(place)
    assert [path for path in done if "v1" in path] == []
    assert row(place, "v1")["state"] == "processed"


def test_a_record_that_was_copied_once_is_let_through(place):  # noqa: F811
    """After a restore its update may be unknown to the journal: it would never leave the family's folder."""
    from types import SimpleNamespace

    from klepa_core.gatekeeper.service import Gatekeeper

    voice(place, "v1")
    pass_ = SimpleNamespace(journal=SimpleNamespace(state=lambda _: None))
    assert Gatekeeper._ready_to_copy(pass_, row(place, "v1"))
    voice(place, "v2", copied=False)
    assert not Gatekeeper._ready_to_copy(pass_, row(place, "v2"))


def sent(message, *, person="owner", kind="voice", data=b"OggS ring"):
    from klepa_core.evidence import IncomingFile

    return IncomingFile(
        update_id=message, chat_id=1, message_id=message, message_date=1_800_000_000, person_id=person,
        space_id="shared", kind=kind, original_name=None, mime="audio/ogg", data=data, file_id="f",
        file_unique_id="u", media_group_id=None, caption=None,
    )  # fmt: skip


async def test_the_same_recording_sent_again_makes_no_open_copy(place):  # noqa: F811
    first = await store(place).ingest(sent(1), lambda _: True)
    move(place, first["id"])
    again = await store(place).ingest(sent(2), lambda _: True)
    assert (again["id"], again["space_id"]) == (first["id"], "personal:owner")


async def test_what_another_sends_and_what_is_no_recording_is_stored_as_ever(place):  # noqa: F811
    first = await store(place).ingest(sent(1), lambda _: True)
    move(place, first["id"])
    assert (await store(place).ingest(sent(2, person="member"), lambda _: True))["space_id"] == "shared"
    letter = await store(place).ingest(sent(3, kind="file", data=b"%PDF"), lambda _: True)
    place[0].execute("UPDATE evidence SET space_id = 'personal:owner' WHERE id = ?", (letter["id"],))
    assert (await store(place).ingest(sent(4, kind="file", data=b"%PDF"), lambda _: True))["space_id"] == "shared"


async def test_its_own_one_is_taken_before_the_familys(place):  # noqa: F811
    """Two sendings from before they asked: the next one goes to the one that is theirs."""
    held = await store(place).ingest(sent(1), lambda _: False)
    open_one = await store(place).ingest(sent(2), lambda _: False)
    move(place, open_one["id"])
    assert (await store(place).ingest(sent(3), lambda _: True))["id"] == open_one["id"] != held["id"]
