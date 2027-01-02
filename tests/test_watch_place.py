"""What a watch compares (#1125): the place on the page, not the page; and the data's price only as far as the lines
that a person sees agree with it."""

import pytest

from klepa_core.links.price import Own
from klepa_core.watch.place import NEAR, Page, Place, compare, mark, marks, place_of, sums

CHAIR = ["Armchair Oslo", "A chair of oak", "249 €", "Delivery 12 €", "Into the basket", "Reviews", "Nice chair"]
DATA = Own("249", "EUR", True)


def page(*lines, own=DATA):
    return Page(tuple(lines), own)


def changed(old, new, own=DATA, lines=CHAIR):
    return page(*(new if line == old else line for line in lines), own=own)


def price(price, there=True, currency="EUR"):
    return Own(price, currency, there)


@pytest.fixture
def chair():
    return place_of(page(*CHAIR), [2], "price")


def look(place, now, *, what="price", below=236.55, seen=None):
    return compare(what, place, marks(CHAIR) if seen is None else seen, now, below)


# --- what is held on to ---


def test_the_chosen_line_and_what_stands_beside_it(chair):
    assert chair == Place(("249 €",), marks(CHAIR) - {mark("249 €")}, DATA)
    far = [f"Line {n}" for n in range(20)]
    place = place_of(page(*far, *CHAIR, *far), [22], "price")
    assert len(place.around) == 2 * NEAR
    assert mark("Line 16") not in place.around


def test_with_the_data_the_price_alone_is_held_on_to():
    assert place_of(page(*CHAIR), [0, 2, 3], "price").lines == ("249 €",)
    assert place_of(page(*CHAIR, own=None), [0, 2], "price").lines == ("Armchair Oslo", "249 €")


@pytest.mark.parametrize("own", [None, price("199"), price("", None)])
def test_a_price_of_the_data_that_the_line_does_not_give_is_not_held_on_to(own):
    assert place_of(page(*CHAIR, own=own), [2], "price").own is None


def test_nothing_to_hold_on_to_is_a_reason_of_its_own():
    only_data = page("Game", "Buy now")
    assert place_of(only_data, [], "price") == "no price"
    assert place_of(only_data, [1], "price") == "no price"
    assert place_of(page("Game", own=None), [], "stock") == "no stock"
    assert place_of(page("Festival", own=None), [], "words") == Place((), frozenset(), None)


def test_a_place_comes_back_from_what_is_kept(chair):
    assert Place.read(chair.kept()) == chair
    bare = Place((), frozenset(), None)
    assert Place.read(bare.kept()) == bare
    assert "249" not in repr(chair)


@pytest.mark.parametrize(
    ("line", "found"),
    [
        ("249 €", {"249"}),
        ("249", {"249"}),
        ("249,-", {"249"}),
        ("199 € instead of 249 €", {"199", "249"}),
        ("€ 1,299.00", {"1299"}),
        ("4 screws, 80 x 90 cm", set()),
        ("-20%", set()),
        ("Nice", set()),
    ],
)
def test_the_sums_a_line_gives(line, found):
    assert sums(line) == found


# --- the page's own price, and the lines agree with it ---


def test_nothing_new(chair):
    found = look(chair, page(*CHAIR))
    assert (found.kind, found.place, found.new) == ("same", chair, ())


def test_a_new_line_without_a_sum_asks_nobody_while_the_price_stands(chair):
    assert look(chair, changed("Into the basket", "Only today!")).kind == "same"


def test_cheaper_in_the_data_and_in_the_line(chair):
    found = look(chair, changed("249 €", "199 €", price("199")))
    assert (found.kind, found.place.lines, found.place.own) == ("so", ("199 €",), price("199"))


@pytest.mark.parametrize(
    ("now", "there"), [("240", True), ("236.55", True), ("299", True), ("199", False)]
)  # a little cheaper, just not enough, dearer, and sold out
def test_another_price_that_is_not_what_they_wait_for_is_the_place_now(chair, now, there):
    written = f"{now.replace('.', ',')} €"
    found = look(chair, changed("249 €", written, price(now, there)))
    assert (found.kind, found.place.lines, found.place.own) == ("moved", (written,), price(now, there))


def test_the_same_price_written_otherwise_is_the_place_now(chair):
    found = look(chair, changed("249 €", "249,00 EUR"))
    assert (found.kind, found.place.lines) == ("moved", ("249,00 EUR",))


def test_cheap_already_and_there_again_is_asked_for_the_stock_is_never_told_by_the_data(chair):
    sold = look(chair, changed("249 €", "199 €", price("199", False))).place
    now = changed("249 €", "199 €", price("199"))
    assert look(sold, now, seen=marks(now.lines)).kind == "ask"
    gone = changed("249 €", "199 €", price("199", False))
    assert look(sold, gone, seen=marks(gone.lines)).kind == "same"


def test_sold_out_at_the_old_price_is_noted_and_asks_nobody(chair):
    found = look(chair, page(*CHAIR, own=price("249", False)))
    assert (found.kind, found.place.own) == ("moved", price("249", False))


# --- the data against the text, both ways ---


def test_data_that_is_old_and_lower_never_says_cheaper(chair):
    assert look(chair, page(*CHAIR, own=price("199"))).kind == "same"


def test_data_that_is_old_and_higher_hides_no_lower_price(chair):
    found = look(chair, changed("249 €", "199 €"))
    assert (found.kind, found.new) == ("ask", (2,))


def test_data_lower_than_a_line_that_is_new_is_judged(chair):
    found = look(chair, changed("249 €", "239 €", price("199")))
    assert (found.kind, found.new) == ("ask", (2,))


def test_the_old_price_still_stands_somewhere(chair):
    """The line of it is not gone, so nobody can tell which of the two it is."""
    now = page("249 €", *changed("249 €", "199 €").lines, own=price("199"))
    assert look(chair, now).kind == "ask"


@pytest.mark.parametrize("line", ["199 € instead of 249 €", "199 € or 5 x 40", "From 2 on: 199 €"])
def test_another_number_in_the_line_and_core_cannot_tell(chair, line):
    assert look(chair, changed("249 €", line, price("199"))).kind == "ask"


def test_a_percentage_in_the_line_is_no_other_price(chair):
    assert look(chair, changed("249 €", "199 € (-20%)", price("199"))).kind == "so"


def test_another_sum_in_a_new_line_beside_it_and_core_cannot_tell(chair):
    now = page(*CHAIR[:2], "199 €", "With the club card", "179 €", *CHAIR[3:], own=price("199"))
    assert look(chair, now).kind == "ask"
    beside = page(*CHAIR[:3], "189 €", *CHAIR[3:])
    assert look(chair, beside).kind == "ask"


@pytest.mark.parametrize("beside", ["Sold out", "For members only"])
def test_cheaper_with_anything_else_new_beside_it_is_judged(chair, beside):
    """The data may say "in stock" yet."""
    assert look(chair, page(*CHAIR[:2], "199 €", beside, *CHAIR[3:], own=price("199"))).kind == "ask"
    dearer = page(*CHAIR[:2], "299 €", beside, *CHAIR[3:], own=price("299"))
    assert look(chair, dearer).kind == "moved"


def test_a_sum_far_from_it_is_another_things(chair):
    far = [f"Line {n}" for n in range(NEAR)]
    now = page(*changed("249 €", "199 €").lines, *far, "Lamp 15 €", own=price("199"))
    assert look(chair, now, seen=marks([*CHAIR, *far])).kind == "so"


def test_a_page_built_anew_has_no_place_to_look_at(chair):
    """None of the lines beside it stands any more: the 199 may be a lamp's."""
    assert look(chair, page("Shop", "199 €", "Buy", own=price("199"))).kind == "ask"


def test_a_line_that_stands_often_says_not_where_the_place_was():
    lines = ["Buy", *CHAIR, *(f"Line {n}" for n in range(9)), "Buy", "Lamp"]
    place = place_of(page(*lines), [3], "price")
    now = page(*(x for x in changed("249 €", "199 €", lines=lines).lines if x != "Lamp"), "15 €", own=price("199"))
    assert compare("price", place, marks(lines), now, 236.55).kind == "so"


@pytest.mark.parametrize("own", [None, price("", None), price("199", currency="USD")])
def test_no_price_of_its_own_any_more_and_the_lines_hold(chair, own):
    assert look(chair, page(*CHAIR, own=own)).kind == "same"
    assert look(chair, changed("249 €", "199 €", own)).kind == "ask"
    assert look(chair, page(*CHAIR, own=own)).place == chair  # and the data's price is known for later


# --- by the lines ---


@pytest.fixture
def lines_only():
    return place_of(page(*CHAIR, own=None), [2], "price")


def test_by_the_lines(lines_only):
    assert look(lines_only, page(*CHAIR, own=None)).kind == "same"
    assert look(lines_only, changed("249 €", "199 €", None)).kind == "ask"
    assert look(lines_only, changed("Into the basket", "Only today!", None)).kind == "ask"
    far = [f"Line {n}" for n in range(NEAR)]
    assert look(lines_only, page(*CHAIR, *far, "New", own=None), seen=marks([*CHAIR, *far])).kind == "same"


def test_a_line_that_is_gone_asks_also_when_nothing_is_new(lines_only):
    found = look(lines_only, page(*(line for line in CHAIR if line != "249 €"), own=None))
    assert (found.kind, found.new) == ("ask", ())


def test_sold_out_and_there_again():
    lines = ["Lamp", "Sold out", "Tell me"]
    place = place_of(page(*lines, own=price("20", False)), [1], "stock")
    assert place.own == price("", False, "")
    seen = marks(lines)
    assert compare("stock", place, seen, page(*lines, own=price("20", False)), None).kind == "same"
    assert compare("stock", place, seen, page(*lines, own=price("20", True)), None).kind == "ask"  # the data alone
    assert (
        compare("stock", place, seen, page("Lamp", "Buy", own=price("20", False)), None).kind == "ask"
    )  # the text alone


def test_words_may_come_anywhere():
    far = [f"Line {n}" for n in range(30)]
    place = place_of(page("The dates will follow", *far, own=None), [0], "words")
    seen = marks(["The dates will follow", *far])
    assert compare("words", place, seen, page("The dates will follow", *far, own=None), None).kind == "same"
    found = compare("words", place, seen, page("The dates will follow", *far, "12 June", own=None), None)
    assert (found.kind, found.new) == ("ask", (31,))


def test_with_no_line_to_hold_on_to_any_new_one_asks():
    place = Place((), frozenset(), None)
    assert compare("price", place, marks(CHAIR), page(*CHAIR, own=None), 100.0).kind == "same"
    assert compare("price", place, marks(CHAIR), page(*CHAIR, "90 €", own=None), 100.0).kind == "ask"


def test_small_changes_of_the_writing_are_none():
    assert mark("Sold  OUT ") == mark("sold out")
    assert mark("249 €") != mark("248 €")
