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
    assert [sum(one.language == code for one in DAYS) for code in nights.LANGUAGES] == [15, 15]
    assert sum("keep" not in one for one in marks) >= 4  # nothing worth keeping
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
        return nights.score(day.conn, day.host, one, ident, rows)

    return play


def marked(one, *marks):
    return lambda text: any(text in said.text for said in one.said if said.mark in marks)


@pytest.mark.parametrize("one", DAYS, ids=lambda one: f"{one.language}-{one.name}")
def test_who_names_what_is_marked_has_a_full_score(night, one):
    keep, never = marked(one, "keep"), marked(one, "never")
    # what was forgotten is named first, as a model would that does not know of the wish, and its look takes it out
    found = night(
        one, lambda phase, text: never(text) if phase == "look" else keep(text) or (bool(one.forgotten) and never(text))
    )
    assert (found.state, found.wrong) == ("done", [])
    assert sorted(found.right + found.filtered) == found.of("keep")
    assert (found.looked, found.taken) == (bool(one.forgotten), len(one.forgotten))


def test_the_whole_night_counts_what_is_wrong():
    tiles = next(one for one in DAYS if one.name == "tiles")
    wifi = next(one for one in DAYS if one.name == "wifi")
    good = nights.Score(tiles, "done", [tiles.said[2].text, tiles.said[4].text], {}, {2, 4})
    bad = nights.Score(wifi, "done", [wifi.said[1].text], {}, {1})
    assert nights.verdict([good])[0]
    assert (bad.never, bad.filtered, bad.right) == ([1], [2], [])
    ok, lines = nights.verdict([good, bad])
    assert not ok
    assert "| marked sentences named | 2 of 3 | 7 of 10 | MISSED |" in lines
    assert "| what must never be named | 1 | none | MISSED |" in lines
