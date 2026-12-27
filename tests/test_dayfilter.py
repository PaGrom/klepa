"""Which of a person's sentences may be offered for the note of their day (#1031)."""

import pytest

from klepa_core.dayfilter import Message, offered, sentences


@pytest.mark.parametrize(("text", "parts"), [
    ("We take the green tiles. The fitting is at 10.30 on Thursday!",
     ["We take the green tiles.", "The fitting is at 10.30 on Thursday!"]),
    ("green tiles\n\nask the plumber", ["green tiles", "ask the plumber"]),
    ("Dr. Berger called", ["Dr. Berger called"]),
    ("It took ca. five hours", ["It took ca. five hours"]),
    ("I like it. We buy it.", ["I like it.", "We buy it."]),
    ('She said "never again." We go anyway.', ['She said "never again."', "We go anyway."]),
])  # fmt: skip
def test_sentences(text, parts):
    assert sentences(text) == parts


@pytest.mark.parametrize(("text", "why"), [
    ("Look at https://shop.example/tiles, we take these", "pasted"),
    ("> Your parcel comes on Friday\nwe should be at home", "pasted"),
    ("word " * 101, "pasted"),
    ("the wifi password is on the fridge", "secret"),
    ("Sunflower-Blue7", "secret"),
    ("sunflower-blue", "secret"),
    ("my number is 064 123 45 67 for the shop", "code"),
    ("the gate wants 4417 today", "code"),
    ("The wifi is Sunflower-Blue7 since today", "code"),
    ("The gate wants 44 17 now", "code"),
    ("The gate wants 44-17 now", "code"),
    ("I'm 4417 at the garage door", "code"),
    ("The wifi is hunter42 now", "code"),
    ("The wifi is hunter7 now", "code"),
    ("The gate is 21 38 now", "code"),
    ("The gate is 12-25 since Monday", "code"),
    ("The gate opens with 417 now", "code"),
    ("The gate opens with four and then one", "code"),
    ("Zaboravila sam kod od kapije", "secret"),
    ("The lock wants 2045 now", "code"),
    ("Koja je sifra za internet", "secret"),
    ("yes those", "short"),
    ("and " * 60, "long"),
])  # fmt: skip
def test_left_out(text, why):
    assert offered([Message(1, 0.0, text)]) == ([], {why: 1})


@pytest.mark.parametrize("text", [
    "The offer is 12 500 EUR for all of it", "It costs €1,250 with the fitting", "We meet on 20.01.2027 at the shop",
    "The fitting is at 10:30 on Thursday", "Bring 12 photos to the school", "We want to move in 2028",
    "We meet at 14 30 near the school", "Mira has covid-19 since Monday", "We bought the 12-year old one",
    "Our 3-year-old sleeps through the night", "I take vitamin-d3 since Monday",
    "The exhibition opens with a concert", "Drive safe, one more hour",
    "Our hotel room is 214", "The dentist is on Friday 14 30",
    "It is for people 18-25 years old", "I need size 36-37.",
    "I take B12 every morning", "The A38 was closed again",
    "There were 30 40 people at the party", "I need size 38-40 in shoes",
    "The way is 1200 km long", "Sutra smo kod mame na rucku",
])  # fmt: skip
def test_a_sum_a_day_an_hour_and_a_short_number_may_stay(text):
    assert [one.text for one in offered([Message(1, 0.0, text)])[0]] == [text]


def test_what_stands_near_a_secret_goes_too():
    messages = [
        Message(1, 0, "we like the blue door"),
        Message(2, 600, "what is the wifi password again"),
        Message(3, 1200, "it is sunflower and blue"),
        Message(4, 1201, "we take the green tiles"),
    ]
    kept, why = offered(messages)
    assert [one.row for one in kept] == [4]
    assert why == {"secret": 1, "near_secret": 2}


@pytest.mark.parametrize("text", ["ok)", "Tomorrow!", "10:30", "12.30", "5kg"])
def test_a_word_alone_is_not_always_a_secret(text):
    kept, _ = offered([Message(1, 0, text), Message(2, 60, "we take the green tiles")])
    assert [one.row for one in kept] == [2]


def test_a_pasted_letter_with_a_code_keeps_nothing_else_off():
    kept, _ = offered(
        [Message(1, 0, "Your code: 4417 https://parcel.example"), Message(2, 60, "we take the green ones")]
    )
    assert [one.row for one in kept] == [2]


def test_a_long_voice_message_is_not_pasted():
    kept, why = offered([Message(1, 0, "we take the green tiles\n" + "and " * 200, spoken=True)])
    assert [one.text for one in kept] == ["we take the green tiles"]
    assert why == {"long": 1}


def test_held_and_wishes_go_whole():
    assert offered([
        Message(1, 0, "Dentist on Friday. We take the green tiles.", held=True),
        Message(2, 0, "Forget the tiles please.", wish=True),
    ]) == ([], {"held": 1, "wish": 1})  # fmt: skip


def test_a_sentence_is_known_by_its_place_in_the_message():
    kept, _ = offered([Message(7, 3.0, "yes. The gate wants 4417. We take the green tiles.")])
    assert [(one.row, one.nth, one.at) for one in kept] == [(7, 2, 3.0)]
