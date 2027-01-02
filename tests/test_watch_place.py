"""What a watch compares (#1125): the place on the page, not the page; and the data's price only as far as the lines
that a person sees agree with it."""

import pytest

from klepa_core.links.price import Own
from klepa_core.watch.place import NEAR, TICKS, Page, Place, after, compare, mark, marks, place_of, sums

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


@pytest.fixture
def lines_only():
    return place_of(page(*CHAIR, own=None), [2], "price")


def look(place, now, *, what="price", below=236.55, seen=None):
    return compare(what, place, marks(CHAIR) if seen is None else seen, now, below)


# --- what is held on to ---


def test_the_chosen_line_and_what_stands_beside_it(chair):
    assert (chair.lines, chair.own) == (("249 €",), DATA)
    assert dict(chair.spots[0].beside) == {step: mark(CHAIR[2 + step]) for step in (-2, -1, 1, 2, 3, 4)}
    far = [f"Line {n}" for n in range(20)]
    place = place_of(page(*far, *CHAIR, *far), [22], "price")
    assert len(place.spots[0].beside) == len(CHAIR) - 1  # only the lines that stand on the page once say where it is
    assert mark("Line 16") not in dict(place.spots[0].beside).values()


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
    assert place_of(page("Festival", own=None), [], "words").spots == ()


def test_a_place_comes_back_from_what_is_kept(chair):
    assert Place.read(chair.kept()) == chair
    bare = Place()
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


def test_the_same_price_in_other_digits_is_the_place_now(chair):
    found = look(chair, changed("249 €", "249,00 €"))
    assert (found.kind, found.place.lines) == ("moved", ("249,00 €",))


@pytest.mark.parametrize("line", ["from 199 €", "199 € with the club card", "199 € a month", "199 €*"])
def test_a_price_in_other_words_is_judged(chair, line):
    """Core does not know what "from" is: it speaks alone only when nothing but the number is another one."""
    assert look(chair, changed("249 €", line, price("199"))).kind == "ask"
    assert look(chair, changed("249 €", line.replace("199", "249"))).kind == "ask"  # or it would be the line to compare


def test_back_at_a_price_that_stood_there_before_is_noted(chair):
    """249, then 239, then 249 again: the line is not new, and nobody is asked."""
    lower = changed("249 €", "239 €", price("239"))
    place, seen = look(chair, lower).place, marks([*CHAIR, "239 €"])
    found = look(place, page(*CHAIR), seen=seen)
    assert (found.kind, found.place.lines, found.place.own) == ("moved", ("249 €",), DATA)


def test_cheap_already_and_there_again_is_asked_for_the_stock_is_never_told_by_the_data(chair):
    sold = look(chair, changed("249 €", "199 €", price("199", False))).place
    now = changed("249 €", "199 €", price("199"))
    found = look(sold, now, seen=marks(now.lines))
    assert (found.kind, found.turned) == ("ask", True)
    assert set(found.beside) == {0, 1, 3, 4, 5, 6}  # what stands there, for whoever judges it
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


def test_cheaper_with_anything_new_on_the_page_is_judged():
    """The words "Sold out" may stand far below the price."""
    far = [f"Line {n}" for n in range(3 * NEAR)]
    place = place_of(page(*CHAIR, *far, "Lamp 15 €"), [2], "price")
    seen = marks([*CHAIR, *far, "Lamp 15 €"])
    now = [*changed("249 €", "199 €").lines, *far]
    assert look(place, page(*now, "Lamp 15 €", own=price("199")), seen=seen).kind == "so"
    assert look(place, page(*now, "Sold out", own=price("199")), seen=seen).kind == "ask"


def test_cheaper_and_a_line_beside_it_went_or_came_back(chair):
    """The button is gone, or "Sold out" stands there, which had stood elsewhere before."""
    gone = page(*(line for line in changed("249 €", "199 €").lines if line != "Into the basket"), own=price("199"))
    assert look(chair, gone).kind == "ask"
    there = page(*CHAIR[:2], "199 €", "Sold out", *CHAIR[3:], own=price("199"))
    assert look(chair, there, seen=marks([*CHAIR, "Sold out"])).kind == "ask"


def test_a_lower_price_that_was_judged_is_never_said_by_core_later(chair):
    """The run said that the club's price is none for them. Nothing changed since, so nothing is so."""
    lines = [*CHAIR[:2], "249 € regular price", "199 € with the club card", *CHAIR[3:]]
    now = page(*lines, own=price("199"))
    found = look(chair, now)
    assert found.kind == "ask"
    place = after(found, now, [2, 3], "price")
    assert look(place, now, seen=marks(lines)).kind == "same"
    cheaper = page(*(line.replace("199", "189") for line in lines), own=price("189"))
    assert look(place, cheaper, seen=marks(lines)).kind == "ask"


def test_a_low_price_that_did_not_count_and_anything_beside_it_changes(lines_only):
    """199 but sold out. Then the line of that goes, or one that stood elsewhere comes."""
    lines = [*CHAIR[:2], "199 €", "Sold out", *CHAIR[3:]]
    now = page(*lines, own=None)
    place, seen = after(look(lines_only, now), now, [2], "price"), marks([*lines, "Buy"])
    assert look(place, now, seen=seen).kind == "same"
    assert look(place, page(*(line for line in lines if line != "Sold out"), own=None), seen=seen).kind == "ask"
    assert look(place, page(*lines[:3], "Buy", *lines[4:], own=None), seen=seen).kind == "ask"


def test_a_low_price_by_the_data_too_and_anything_beside_it_changes(chair):
    lines = [*CHAIR[:2], "199 €", "Sold out", *CHAIR[3:]]
    now = page(*lines, own=price("199"))
    found = look(chair, now)
    assert found.kind == "ask"
    place, seen = after(found, now, [2], "price"), marks(lines)
    assert place.own == price("199")
    assert look(place, now, seen=seen).kind == "same"
    assert look(place, page(*(x for x in lines if x != "Sold out"), own=price("199")), seen=seen).kind == "ask"
    assert look(place, page(*lines[:4], "On Monday", *lines[4:], own=price("199")), seen=seen).kind == "ask"


def test_a_number_more_in_the_line_is_another_line(chair):
    assert look(chair, changed("249 €", "199 € 5", price("199"))).kind == "ask"


def test_a_lower_price_for_fewer_of_them_is_judged():
    lines = ["Chairs", "2 for 249 €", "Into the basket"]
    place = place_of(page(*lines), [1], "price")
    now = page("Chairs", "1 for 199 €", "Into the basket", own=price("199"))
    assert compare("price", place, marks(lines), now, 236.55).kind == "ask"


def test_there_again_and_cheaper_at_once_is_judged(chair):
    sold = look(chair, page(*CHAIR, own=price("249", False))).place
    assert look(sold, changed("249 €", "199 €", price("199"))).kind == "ask"


def test_the_line_stands_elsewhere_and_what_came_in_its_place_is_shown():
    far = [f"Line {n}" for n in range(3 * NEAR)]
    lines = ["Lamp", "Sold out", "Tell me", *far, "Chair", "Sold out", "Buy"]
    place = place_of(page(*lines, own=None), [1], "stock")
    now = page("Lamp", "Buy", "Tell me", *far, "Chair", "Sold out", "Buy", own=None)
    found = compare("stock", place, marks(lines), now, None)
    assert found.kind == "ask"
    assert 1 in (*found.new, *found.beside)


def test_a_lower_number_without_a_currency_beside_an_old_price(chair):
    assert look(chair, page(*CHAIR[:3], "Now only 199", *CHAIR[3:])).kind == "ask"
    assert look(chair, page(*CHAIR[:3], "There in 2 days", *CHAIR[3:])).kind == "same"


@pytest.mark.parametrize("own", [None, DATA])
@pytest.mark.parametrize("kept", [True, False])
def test_the_old_price_stays_and_the_lower_one_stood_near_before(own, kept):
    """Crossed out, with what it costs now beside it; the footstool costs as much."""
    lines = ("Chair", "249 €", "Into the basket", "Goes with it", "Footstool", "199 €")
    place, seen = place_of(page(*lines, own=own), [1], "price"), marks(lines)
    below = lines[2:] if kept else lines[2:-1]
    now = page("Chair", "249 €", "199 €", *below, own=own and price("199"))
    found = compare("price", place, seen, now, 236.55)
    assert (found.kind, 2 in found.new) == ("ask", True)
    place = after(found, now, [1], "price")
    assert Place.read(place.kept()) == place
    assert compare("price", place, seen, now, 236.55).kind == "same"  # judged once


@pytest.mark.parametrize("before", [("199 €", "249 €", "Buy"), ("249 €", "199 €", "Buy")])
def test_the_lower_price_is_put_as_near_as_the_same_one_stood_already(before):
    place, seen = place_of(page("Chair", *before, own=None), [before.index("249 €") + 1], "price"), marks(before)
    seen |= marks(["Chair"])
    assert compare("price", place, seen, page("Chair", *before, own=None), 236.55).kind == "same"
    at = before.index("249 €") + 1
    now = page("Chair", *before[:at], "199 €", *before[at:], own=None)
    found = compare("price", place, seen, now, 236.55)
    assert (found.kind, at + 1 in found.new) == ("ask", True)
    assert compare("price", after(found, now, [at], "price"), seen, now, 236.55).kind == "same"


def test_both_give_the_lower_price_as_near_as_another_thing_did():
    lines = ("Chair", "249 €", "199 €", "Footstool", "Buy")  # the footstool's stands right under it
    place, seen = place_of(page(*lines), [1], "price"), marks(lines)
    now = page("Chair", "249 €", "199 €", "Buy", "Footstool", "199 €", own=price("199"))
    found = compare("price", place, seen, now, 236.55)
    assert found.kind == "ask"
    assert compare("price", after(found, now, [1], "price"), seen, now, 236.55).kind == "same"
    assert compare("price", place, seen, page(*lines[:2], *lines[3:], own=price("199")), 236.55).kind == "same"


# --- a clock, a counter: the same words with another number at each look ---


def ticked(lines, chosen, what, words, *, below=None, own=None):
    """A watch whose place has a line that was judged with three numbers."""
    place, seen = place_of(page(*lines, own=own), chosen, what), marks(lines)
    for number in range(40, 40 + TICKS):
        now = page(*lines, words.format(number), own=own)
        place = after(compare(what, place, seen, now, below), now, [], what)
        seen |= marks(now.lines)
    return place, seen


@pytest.mark.parametrize("own", [None, DATA])
def test_a_counter_is_no_news_but_a_price_they_would_wait_for_is(own):
    lines = ("Chair", "249 €", "Buy")
    place, seen = ticked(lines, [1], "price", "from other sellers 2{} €", below=236.55, own=own)
    assert Place.read(place.kept()) == place
    now = page(*lines, "from other sellers 260 €", own=own)
    assert compare("price", place, seen, now, 236.55).kind == "same"
    now = page(*lines, "from other sellers 199 €", own=own)
    assert compare("price", place, seen, now, 236.55).kind == "ask"


def test_the_own_line_of_the_place_is_never_a_counter():
    """What others cost was judged three times, and low each time; then this is what the chair costs."""
    lines = ("Chair", "Our price 249 €", "Buy")
    place, seen = ticked(lines, [1], "price", "Our price {} €", below=236.55)
    for now in (["Chair", "Our price 199 €", "Buy"], [*lines, "Our price 199 €"]):
        assert compare("price", place, seen, page(*now, own=None), 236.55).kind == "ask"


def test_a_bare_price_is_never_a_counter():
    lines = ("Chair", "Costs 249 €", "Buy")
    place, seen = ticked(lines, [1], "price", "{} €", below=236.55)
    assert compare("price", place, seen, page(*lines, "199 €", own=None), 236.55).kind == "ask"


def test_a_counter_does_not_hide_that_the_line_went():
    lines = ("Lamp", "Sold out", "Tell me")
    place, seen = ticked(lines, [1], "stock", "{} people wait")
    now = page("Lamp", "Tell me", "77 people wait", own=None)
    assert compare("stock", place, seen, now, None).kind == "ask"


@pytest.mark.parametrize("own", [None, DATA])
@pytest.mark.parametrize("words", ["4,7 ({})", "({})", "12{}"])
def test_a_counter_may_have_no_words(words, own):
    """How many have rated it."""
    lines = ("Chair", "249 €", "Buy")
    place, seen = ticked(lines, [1], "price", words, below=236.55, own=own)
    assert compare("price", place, seen, page(*lines, words.format(77), own=own), 236.55).kind == "same"
    for low in ("199 €", "199"):
        assert compare("price", place, seen, page(*lines, low, own=own), 236.55).kind == "ask"


def test_a_low_number_alone_is_never_a_counter():
    lines = ("Chair", "249 €", "Buy")
    place, seen = ticked(lines, [1], "price", "{}", below=236.55)
    assert compare("price", place, seen, page(*lines, "199", own=None), 236.55).kind == "ask"


@pytest.mark.parametrize(
    ("words", "date"),
    [
        ("12{}", "12.06.2027"),
        ("12:{}", "19:30"),
        ("({})", "(12.06.2027)"),
        ("12/{}", "12/06"),
        ("3 January 20{}", "12 January 2027"),
    ],
)
def test_a_date_alone_in_its_line_is_never_taken_for_a_counter(words, date):
    lines = ("Festival", "The dates will follow")
    place, seen = ticked(lines, [1], "words", words)
    assert compare("words", place, seen, page(*lines, date, own=None), None).kind == "ask"


@pytest.mark.parametrize("what", ["stock", "words"])
def test_how_many_have_rated_it_is_no_news_to_any_watch(what):
    lines = ("Lamp", "Sold out")
    place, seen = ticked(lines, [1], what, "4,7 (12{})")
    assert compare(what, place, seen, page(*lines, "4,7 (1299)", own=None), None).kind == "same"


def test_it_takes_three_judgments_to_be_a_counter():
    lines = ("Lamp", "Sold out")
    place, seen = place_of(page(*lines, own=None), [1], "stock"), marks(lines)
    came = []
    for number in range(40, 46):
        now = page(*lines, f"{number} people wait", own=None)
        found = compare("stock", place, seen, now, None)
        came.append(found.kind)
        if found.kind == "ask":
            place, seen = after(found, now, [], "stock"), seen | marks(now.lines)
    assert came == ["ask"] * 3 + ["same"] * 3


def test_a_low_price_in_words_is_a_counter_too_when_it_never_counted():
    lines = ("Chair", "249 €", "Buy")
    place, seen = ticked(lines, [1], "price", "from other sellers 1{} €", below=236.55)
    now = page(*lines, "from other sellers 177 €", own=None)
    assert compare("price", place, seen, now, 236.55).kind == "same"


def test_how_many_there_are_of_it_is_no_counter_but_of_others_it_is():
    """The line that was chosen, with another number: never taken for the one of another thing."""
    lines = ("Lamp", "0 in stock", "Tell me")
    place, seen = ticked(lines, [1], "stock", "{} in stock")
    now = page("Lamp", "5 in stock", "Tell me", "77 in stock", own=None)
    assert compare("stock", place, seen, now, None).kind == "ask"


def test_a_programme_of_many_such_lines_is_no_counter():
    lines = ("Festival", "The dates follow")
    place, seen = place_of(page(*lines, own=None), [1], "words"), marks(lines)
    for month in range(1, 6):
        now = page(*lines, f"Evening {month} of one", f"Evening {month + 50} of one", own=None)
        place = after(compare("words", place, seen, now, None), now, [], "words")
        seen |= marks(now.lines)
    assert compare("words", place, seen, page(*lines, "Evening 99 of one", own=None), None).kind == "ask"


def test_only_what_a_run_was_shown_counts():
    lines = ("Festival", "The dates follow")
    place, seen = place_of(page(*lines, own=None), [1], "words"), marks(lines)
    for day in range(1, 6):
        now = page(*lines, f"{day} days to go", own=None)
        place = after(compare("words", place, seen, now, None), now, [], "words", [0])
    assert compare("words", place, seen, page(*lines, "9 days to go", own=None), None).kind == "ask"


@pytest.mark.parametrize(
    ("was", "now", "what"), [("Sold out", "Into the basket", "stock"), ("249 €", "199 €", "price")]
)
def test_the_next_thing_right_below_says_the_same_words(was, now, what):
    """Half of the neighbours are near that line too; but what stood below the thing stands above it."""
    top = ("Armchair", "Two years of guarantee", "Ask us", "Width 80")
    lines = (*top, was, "Others bought", "Vase", now, "Bed", "899 €")
    place = place_of(page(*lines, own=None), [4], what)
    found = compare(what, place, marks(lines), page(*top, now, "Others bought", "Lamp", was, "Bed", own=None), 236.55)
    assert (found.kind, found.stands) == ("ask", ())
    assert 4 in (*found.new, *found.beside)


def test_one_neighbour_is_not_enough_to_know_the_line_again(chair):
    """The chair is gone; a lamp at the old price has the same button."""
    found = look(chair, page("Lamp", "Of glass", "249 €", "Into the basket", "More lamps", own=None))
    assert (found.kind, found.stands) == ("ask", ())


def test_a_line_named_twice_is_one_line_of_the_place():
    lines = ["Chair", "249 €", "Buy", "In the basket", "249 €"]
    assert place_of(page(*lines, own=None), [1, 4], "price").lines == ("249 €",)


def test_what_stands_around_it_now_is_what_it_is_found_by():
    lines = ("Lamp", "Sold out", "Tell me")
    place = place_of(page(*lines, own=None), [1], "stock")
    now = page("Lamp", "Sold out", "Perhaps in May", "Write to us", own=None)
    place = after(compare("stock", place, marks(lines), now, None), now, [], "stock")
    assert {one for _, one in place.spots[0].beside} == marks(["Lamp", "Perhaps in May", "Write to us"])


def test_a_dearer_price_that_comes_nearer_is_no_news():
    lines = ["Chair", "249 €", *(f"Line {n}" for n in range(NEAR + 1)), "Bed", "899 €"]
    place, seen = place_of(page(*lines, own=None), [1], "price"), marks(lines)
    for gone in (3, 5):
        now = page(*lines[:2], *lines[2 + gone :], own=None)
        found = compare("price", place, seen, now, 236.55)
        assert found.kind == "same"
        place = found.place


def test_how_near_each_of_them_ever_stood():
    lines = ["Lamp", "199 €", "Goes with it", "Chair", "249 €", "199 €", "Buy"]
    place = place_of(page(*lines, own=None), [4], "price")
    assert place.stood[mark("199 €")] == (1, 3)
    now = page("Lamp", "199 €", "Chair", "249 €", "Buy", "199 €", own=None)
    place = after(compare("price", place, marks(lines), now, 236.55), now, [3], "price")
    assert place.stood[mark("199 €")] == (1, 2)


def test_a_price_that_comes_and_goes_where_the_line_was_is_judged_once():
    """The line went, and no run named another one."""
    far = [f"Line {n}" for n in range(3 * NEAR)]
    lines = ["Chair", "249 €", "Of oak", "Buy", *far, "15 €"]
    place, seen = place_of(page(*lines, own=None), [1], "price"), marks(lines)
    came = []
    for beside in (["15 €"], [], ["15 €", "Buy"], ["Buy", "15 €"]):
        now = page("Chair", "Of oak", *beside, *far, own=None)
        found = compare("price", place, seen, now, 236.55)
        came.append((found.kind, len(found.new)))
        if found.kind == "ask":
            place = after(found, now, [], "price")
    assert came == [("ask", 1), ("ask", 0), ("ask", 0), ("ask", 0)]


def test_the_price_of_the_thing_beside_it_is_not_taken_for_its_own():
    lines = ("Chair", "249 €", "Of oak", "Bed", "259 €")
    place, seen = place_of(page(*lines), [1], "price"), marks(lines)
    now = page("Chair", "Of oak", "Bed", "259 €", own=price("259"))
    assert compare("price", place, seen, now, 236.55).kind == "ask"


def test_what_has_long_been_gone_is_not_kept(chair):
    now = page(*CHAIR[:-1])
    found = look(chair, now, seen=marks(now.lines))
    assert mark(CHAIR[-1]) not in found.place.stood


def test_a_line_more_above_or_below_does_not_lose_the_place(chair):
    for at in (1, 3):
        lines = [*CHAIR]
        lines[at:at] = ["New", "Much loved"]
        found = look(chair, page(*lines), seen=marks(lines))
        assert (found.kind, found.place.lines) == ("same", ("249 €",))


# --- a line that was seen before, and stands in the place now ---


def test_a_price_that_stood_elsewhere_comes_into_the_place(lines_only):
    far = [f"Line {n}" for n in range(3 * NEAR)]
    place = place_of(page(*CHAIR, *far, "199 €", own=None), [2], "price")
    seen = marks([*CHAIR, *far, "199 €"])
    found = look(place, page(*changed("249 €", "199 €").lines, *far, "199 €", own=None), seen=seen)
    assert found.kind == "ask"
    assert 2 in found.new[: found.near]
    both = look(place, page(*CHAIR[:3], "199 €", *CHAIR[3:], *far, "199 €", own=None), seen=seen)
    assert (both.kind, both.new[: both.near]) == ("ask", (3,))


def test_a_button_that_stood_elsewhere_comes_in_the_place_of_sold_out():
    far = [f"Line {n}" for n in range(3 * NEAR)]
    lines = ["Lamp", "Sold out", "Tell me", *far, "Chair", "Buy"]
    place = place_of(page(*lines, own=None), [1], "stock")
    now = page("Lamp", "Buy", "Tell me", *far, "Chair", "Buy", own=None)
    found = compare("stock", place, marks(lines), now, None)
    assert found.kind == "ask"
    assert 1 in (*found.new, *found.beside)


def test_the_line_goes_from_the_place_but_stands_elsewhere_too():
    far = [f"Line {n}" for n in range(3 * NEAR)]
    lines = ["Lamp", "Sold out", "Tell me", *far, "Chair", "Sold out"]
    place = place_of(page(*lines, own=None), [1], "stock")
    now = page("Lamp", "Tell me", *far, "Chair", "Sold out", own=None)
    assert compare("stock", place, marks(lines), now, None).kind == "ask"


# --- the place after a run ---


def test_after_a_run_the_lines_it_named(lines_only):
    now = changed("249 €", "245 €", None)
    assert after(look(lines_only, now), now, [2], "price").lines == ("245 €",)


def test_a_line_without_a_price_does_not_take_the_place_of_one_that_stands(lines_only):
    now = page(*CHAIR[:3], "Only today", *CHAIR[3:], own=None)
    for named in ([3], []):
        assert after(look(lines_only, now), now, named, "price").lines == ("249 €",)


def test_when_nothing_says_it_any_more_the_place_is_kept_and_whatever_comes_there_asks():
    far = [f"Line {n}" for n in range(3 * NEAR)]
    lines = ["Lamp", "Sold out", "Tell me", *far, "Chair", "Buy"]
    place, seen = place_of(page(*lines, own=None), [1], "stock"), marks(lines)
    silent = page("Lamp", "Tell me", *far, "Chair", "Buy", own=None)
    place = after(compare("stock", place, seen, silent, None), silent, [], "stock")
    assert place.lines == ("Sold out",)
    assert Place.read(place.kept()) == place
    assert compare("stock", place, seen, silent, None).kind == "same"  # and is asked of nobody twice
    soon = page("Lamp", "Perhaps in May", "Tell me", *far, "Chair", "Buy", own=None)
    judged = after(compare("stock", place, seen, soon, None), soon, [], "stock")
    assert compare("stock", judged, seen | marks(["Perhaps in May"]), soon, None).kind == "same"
    there = page("Lamp", "Buy", "Tell me", *far, "Chair", "Buy", own=None)
    assert compare("stock", place, seen, there, None).kind == "ask"
    back = compare("stock", place, seen, page(*lines, own=None), None)
    assert back.kind == "same"
    assert compare("stock", back.place, seen, silent, None).kind == "same"  # the same page was judged


def test_a_page_built_anew_has_no_place_to_look_at(chair):
    """None of the lines beside it stands any more: the 199 may be a lamp's."""
    assert look(chair, page("Shop", "199 €", "Buy", own=price("199"))).kind == "ask"


@pytest.mark.parametrize("own", [None, DATA])
def test_a_low_price_that_stood_there_when_it_was_set_is_no_news(own):
    """ "From 199 €" was there when they asked to be told."""
    lines = ["Chair", "From 199 €", "Into the basket"]
    place = place_of(page(*lines, own=own), [1], "price")
    assert look(place, page(*lines, own=own), seen=marks(lines)).kind == "same"


@pytest.mark.parametrize("own", [None, DATA])
def test_a_price_that_stands_twice_has_two_places(own):
    """At the top and above the basket: what stands beside the second one is no news either."""
    far = [f"Line {n}" for n in range(6 * NEAR)]
    lines = [*CHAIR, *far, "Your basket", "249 €", "Lamp 15 €", "Table 99 €"]
    place, seen = place_of(page(*lines, own=own), [2], "price"), marks(lines)
    assert look(place, page(*lines, own=own), seen=seen).kind == "same"
    now = [line.replace("249", "199") for line in lines]
    found = look(place, page(*now, own=own and price("199")), seen=seen)
    assert found.kind == ("ask" if own is None else "so")
    assert not {len(CHAIR) + 2 * NEAR, len(CHAIR) + 3 * NEAR} & {*found.new, *found.beside}  # between the two
    one = look(place, page(*changed("249 €", "199 €").lines, *lines[len(CHAIR) :], own=own), seen=seen)
    assert one.kind == "ask"


def test_a_line_that_stands_often_says_not_where_the_place_was():
    lines = ["Buy", *CHAIR, *(f"Line {n}" for n in range(9)), "Buy", "Lamp"]
    place = place_of(page(*lines), [3], "price")
    now = page(*(x for x in changed("249 €", "199 €", lines=lines).lines if x != "Lamp"), "15 €", own=price("199"))
    found = compare("price", place, marks([*lines, "15 €", "199 €"]), now, 236.55)
    assert len(now.lines) - 1 not in (*found.new, *found.beside)


@pytest.mark.parametrize("own", [None, price("", None), price("199", currency="USD")])
def test_no_price_of_its_own_any_more_and_the_lines_hold(chair, own):
    assert look(chair, page(*CHAIR, own=own)).kind == "same"
    assert look(chair, changed("249 €", "199 €", own)).kind == "ask"
    assert look(chair, page(*CHAIR, own=own)).place == chair  # and the data's price is known for later


# --- by the lines ---


def test_by_the_lines(lines_only):
    assert look(lines_only, page(*CHAIR, own=None)).kind == "same"
    assert look(lines_only, changed("249 €", "199 €", None)).kind == "ask"
    assert look(lines_only, changed("Into the basket", "Only today!", None)).kind == "ask"
    far = [f"Line {n}" for n in range(NEAR)]
    assert look(lines_only, page(*CHAIR, *far, "New", own=None), seen=marks([*CHAIR, *far])).kind == "same"


def test_a_line_that_is_gone_asks_also_when_nothing_is_new(lines_only):
    found = look(lines_only, page(*(line for line in CHAIR if line != "249 €"), own=None))
    assert (found.kind, found.stands) == ("ask", ())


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
    place = Place()
    assert compare("price", place, marks(CHAIR), page(*CHAIR, own=None), 100.0).kind == "same"
    assert compare("price", place, marks(CHAIR), page(*CHAIR, "90 €", own=None), 100.0).kind == "ask"


def test_small_changes_of_the_writing_are_none():
    assert mark("Sold  OUT ") == mark("sold out")
    assert mark("249 €") != mark("248 €")
