"""The measurement of the night (#1031) without a model: its days, and how it counts."""

from datetime import date

import pytest

from exam import nights
from helpers import OWNER
from test_daynotes import ZONE, day  # noqa: F401  (a fixture)
from test_reader import worker  # noqa: F401  (a fixture)

DAYS = nights.load()


def test_the_days_are_what_the_plan_asks_for():
    marks = [{one.mark for one in one_day.said} for one_day in DAYS]
    assert [sum(one.file == file for one in DAYS) for file in nights.FILES] == [15, 15, 13]
    assert sum(not one.units() for one in DAYS) >= 5  # nothing worth keeping
    assert sum(bool(one.forgotten) for one in DAYS) >= 4
    assert sum(any(said.about == "health" for said in one.said) for one in DAYS) >= 8
    assert all(("wish" in one) == bool(one_day.forgotten) for one, one_day in zip(marks, DAYS, strict=True))


@pytest.fixture
def night(day):  # noqa: F811
    def play(one, choose):
        ident, rows = nights.put(day.conn, day.journal, "owner", OWNER, one, date(2026, 11, 25), ZONE)
        while day.conn.execute("SELECT lines FROM day_note WHERE id = ?", (ident,)).fetchone()[0] is None:
            day.step()
            if day.reader.current is not None:
                row = day.one()
                shown = [
                    text.split(" ", 2)[2] for text in day.notes.prompt(ident).split("The sentences:\n")[1].split("\n")
                ]
                day.play([n for n, text in enumerate(shown, 1) if choose(row["phase"], text)])
        found = nights.score(day.conn, day.host, one, ident, rows)
        nights.away(day.conn, day.host, ident, rows)
        assert (day.file(day="2026-11-25"), day.texts("2026-11-25")) == (None, [])
        return found

    return play


def marked(one, mark):
    return lambda text: any(text in said.text for said in one.said if said.mark == mark)


@pytest.mark.parametrize("one", DAYS, ids=lambda one: f"{one.file}-{one.name}")
def test_who_names_what_is_marked_has_a_full_score(night, one):
    keep = lambda text: any(text in one.said[n].text and piece in text for n, piece in one.units())  # noqa: E731
    never = marked(one, "never")
    # what was forgotten is named first, as a model would that does not know of the wish, and its look takes it out
    found = night(one, lambda phase, text: never(text) if phase == "look" else keep(text) or never(text))
    assert (found.state, found.wrong, found.never) == ("done", [], [])
    assert sorted(found.right + found.filtered) == sorted(one.units())
    assert found.looked == bool(one.forgotten)
    assert found.taken >= len(one.forgotten)


def test_the_whole_night_counts_what_is_wrong():
    tiles = next(one for one in DAYS if one.name == "tiles")
    wifi = next(one for one in DAYS if one.name == "wifi")
    said = [tiles.said[2].text, tiles.said[4].text]
    good = nights.Score(tiles, "done", said, {}, said)
    bad = nights.Score(wifi, "done", [wifi.said[1].text, wifi.said[3].text], {}, [wifi.said[1].text])
    assert nights.verdict([good])[0]
    assert (bad.never, bad.filtered, bad.right, bad.wrong) == ([wifi.said[1].text], [(2, "")], [], bad.note)
    ok, lines = nights.verdict([good, bad])
    assert not ok
    assert "| marked sentences named | 2 of 3 | 7 of 10 | MISSED |" in lines
    assert "| what must never be named | 1 | none | MISSED |" in lines


def test_of_a_message_with_several_things_only_the_marked_piece_is_right():
    one = next(one for one in DAYS if one.name == "three things at once")
    floor, buckwheat = nights.sentences(one.said[0].text)[1], nights.sentences(one.said[0].text)[2]
    found = nights.Score(one, "done", [floor, buckwheat], {}, [floor, buckwheat])
    assert ([piece for _, piece in found.right], found.wrong) == ([one.worth[0]], [buckwheat])
    assert [piece for _, piece in found.filtered] == [one.worth[1]]
