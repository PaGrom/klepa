"""The accounts a paper names (#986): by their form and check digits alone. All numbers here are invented."""

import time

import pytest

from klepa_core.modules.payees import accounts


def iban(country, rest):
    digits = "".join(str(int(char, 36)) for char in f"{rest}{country}00")
    return f"{country}{98 - int(digits) % 97:02d}{rest}"


def serbian(bank, middle):
    return f"{bank}{middle:0>13}{98 - int(f'{bank}{middle:0>13}00') % 97:02d}"


def russian(bik, account):
    """The account with its ninth digit set so that the key is right."""
    weights = (7, 1, 3)
    for key in "0123456789":
        one = f"{account[:8]}{key}{account[9:]}"
        if sum(int(digit) * weights[at % 3] % 10 for at, digit in enumerate(bik[-3:] + one)) % 10 == 0:
            return one
    raise AssertionError


GERMAN = iban("DE", "100100100000123456"[:18])
SERBIAN = serbian("160", "123456")
RUSSIAN = russian("044525111", "40702810000000012345")


def by_fours(number):
    return " ".join(number[at : at + 4] for at in range(0, len(number), 4))


@pytest.mark.parametrize(
    "text", [GERMAN, by_fours(GERMAN), GERMAN.lower(), f"IBAN:{GERMAN}.", by_fours(GERMAN).replace(" ", "\u00a0")]
)
def test_an_iban(text):
    assert accounts(f"Pay 42,00 EUR to {text} until 28.12.2026") == {GERMAN}


def test_words_beside_an_iban_do_not_hide_it():
    assert accounts(f"IBAN {by_fours(GERMAN)} BIC DEUTDEFF, amount 42") == {GERMAN}


@pytest.mark.parametrize(
    "text",
    [
        f"{SERBIAN[:3]}-123456-{SERBIAN[-2:]}",
        SERBIAN,
        f"{SERBIAN[:3]} - {SERBIAN[3:16]} - {SERBIAN[-2:]}",
        by_fours(f"RS35{SERBIAN}"),
    ],
)
def test_a_serbian_account_is_one_however_it_is_written(text):
    assert accounts(f"Racun: {text}\nIznos: 4.200,00") == {f"RS35{SERBIAN}"}


@pytest.mark.parametrize(
    "text", [RUSSIAN, " ".join((RUSSIAN[:5], RUSSIAN[5:8], RUSSIAN[8], RUSSIAN[9:13], RUSSIAN[13:]))]
)
def test_a_russian_account_needs_its_bank(text):
    assert accounts(f"BIK 044525111, account {text}") == {RUSSIAN}
    assert accounts(f"account {text}") == set()
    assert accounts(f"BIK 044525112, account {text}") == set()


@pytest.mark.parametrize("number", [GERMAN, SERBIAN])
def test_one_wrong_digit(number):
    wrong = number[:-3] + str((int(number[-3]) + 1) % 10) + number[-2:]
    assert accounts(f"Pay to {wrong} now") == set()


@pytest.mark.parametrize(
    "text", ["", "Customer 1234567890, phone +49 30 1234567", "Card 4111 1111 1111 1111", "28.12.2026 10:20", "AB12"]
)
def test_what_is_no_account(text):
    assert accounts(text) == set()


def test_all_that_are_there():
    other = iban("DE", "200200200000654321"[:18])
    assert accounts(f"{by_fours(GERMAN)}\n{SERBIAN[:3]}-123456-{SERBIAN[-2:]}\nnew: {other}") == {
        GERMAN, other, f"RS35{SERBIAN}",
    }  # fmt: skip


@pytest.mark.parametrize("one", ["1", "DE12 ", "160-", "1 ", "A1"])
def test_a_long_text_takes_no_time(one):
    began = time.thread_time()  # a busy machine is no fault of it; one that goes back over the text takes minutes
    accounts("BIK 044525111 " + one * (200_000 // len(one)))
    assert time.thread_time() - began < 5


def test_one_right_behind_another_is_not_swallowed():
    other = iban("DE", "200200200000654321"[:18])
    assert accounts(f"{GERMAN} {other}") == accounts(f"{by_fours(other)} {by_fours(GERMAN)}") == {GERMAN, other}
    second = russian("044525111", "40702810000000099999")
    assert (
        accounts(f"BIK 044525111 {RUSSIAN} {second}")
        == accounts(f"BIK 044525111: 7 {second} {RUSSIAN}")
        == {RUSSIAN, second}
    )
    wide = "".join(chr(ord(char) + 0xFEE0) for char in GERMAN)
    assert accounts(f"to {wide}") == {GERMAN}
