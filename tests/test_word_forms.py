"""#1260: two forms of a word are found the same way as before, only sooner."""

import itertools

from klepa_core import still_says
from klepa_core.locale import common_words
from klepa_core.still_says import _one_word, _telling, _with_a_vowel


def _slowly(one, other):
    """As it was written first: every pair to its end."""
    if one == other:
        return True
    short, long = sorted((one, other), key=len)
    if len(short) < 3 or not (one + other).isalpha():
        return False
    alike = next((at for at, (a, b) in enumerate(zip(one, other, strict=False)) if a != b), len(short))
    if alike >= 3 and alike >= 0.7 * len(short) and len(long) - alike <= (2 if len(short) < 5 else 3):
        return True
    return _with_a_vowel(one, other) or _with_a_vowel(other, one)


def test_every_pair_is_judged_as_before():
    listed = sorted(common_words())  # of all the languages, in both scripts
    words = [*listed[:: max(1, len(listed) // 700)], "ring", "rings", "rink", "car", "carpet", "ps5", "a", "tv"]
    made = [word[:-2] + "e" + word[-2:-1] for word in words if len(word) > 4]  # with a vowel let in
    pairs = list(itertools.product([*words, *made], repeat=2))
    assert [pair for pair in pairs if _one_word(*pair) != _slowly(*pair)] == []
    assert sum(_one_word(one, other) for one, other in pairs if one != other) > 100


def test_the_telling_words_of_a_text_are_found_once(monkeypatch):
    seen, whole = [], still_says.called
    monkeypatch.setattr(still_says, "called", lambda word, name: seen.append(word) or whole(word, name))
    first = _telling("The unheardof zebra eats", {"owner": "Tom"}.values())
    assert seen
    seen.clear()
    first.append(("x", "x"))  # a caller's list is its own
    assert _telling("The unheardof zebra eats", ("Tom",)) == first[:-1]
    assert seen == []
