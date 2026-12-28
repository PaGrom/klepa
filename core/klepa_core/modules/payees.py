"""The accounts a paper names, for a bill of a mail (#986): a known sender with another account than before is what a
fraud looks like. Only what its form and its check digits prove is one, so a customer number is no alarm."""

from __future__ import annotations

import re
import unicodedata

_SPACE = r"[ \t\u00a0\u202f]?"
# the length of an IBAN by its country (ISO 13616): Europe's, and those of its neighbours that use it
_LENGTHS = {
    "AD": 24, "AL": 28, "AT": 20, "AZ": 28, "BA": 20, "BE": 16, "BG": 22, "BY": 28, "CH": 21, "CY": 28, "CZ": 24,
    "DE": 22, "DK": 18, "EE": 20, "ES": 24, "FI": 18, "FO": 18, "FR": 27, "GB": 22, "GE": 22, "GI": 23, "GL": 18,
    "GR": 27, "HR": 21, "HU": 28, "IE": 22, "IL": 23, "IS": 26, "IT": 27, "KZ": 20, "LI": 21, "LT": 20, "LU": 20,
    "LV": 21, "MC": 27, "MD": 24, "ME": 22, "MK": 19, "MT": 31, "NL": 18, "NO": 15, "PL": 28, "PT": 25, "RO": 24,
    "RS": 22, "SE": 24, "SI": 19, "SK": 24, "SM": 27, "TR": 26, "UA": 29, "VA": 22, "XK": 20,
}  # fmt: skip
# looked for at each place: one that stands right behind another must not be swallowed by it
_IBAN = re.compile(rf"(?<![A-Za-z0-9])(?=([A-Za-z]{{2}}\d{{2}}(?:{_SPACE}[A-Za-z0-9]){{11,30}}))")
_SERBIAN = re.compile(r"(?<![\d-])(\d{3})(?: ?- ?(\d{1,13}) ?- ?|(\d{13}))(\d{2})(?![\d-])")
_RUSSIAN = re.compile(rf"(?<!\d)(?=(\d(?:{_SPACE}\d){{19}})(?!\d))")
_BIK = re.compile(r"(?<!\d)0[1-9]\d{7}(?!\d)")
_WEIGHTS = (7, 1, 3)
MOST_BANKS = 8  # of a paper: more is no bill, and each is tried with each account


def accounts(text: str) -> frozenset[str]:
    """Each account in one form: an IBAN (a Serbian domestic one as its IBAN), or a Russian one's 20 digits."""
    found, text = set(), unicodedata.normalize("NFKC", text)
    for match in _IBAN.finditer(text):
        written = re.sub(r"\s", "", match[1]).upper()
        one = written[: _LENGTHS.get(written[:2], 0)]  # a word may stand right behind it
        if len(one) == _LENGTHS.get(written[:2]) and _is_iban(one):
            found.add(one)
    for bank, short, full, check in _SERBIAN.findall(text):
        one = f"{bank}{short or full:0>13}{check}"
        if int(one) % 97 == 1:
            found.add(f"RS35{one}")
    banks = list(dict.fromkeys(_BIK.findall(text)))[:MOST_BANKS]
    for match in _RUSSIAN.finditer(text) if banks else ():
        one = re.sub(r"\s", "", match[1])
        if any(_is_russian(bank, one) for bank in banks):
            found.add(one)
    return frozenset(found)


def _is_iban(one: str) -> bool:
    return int("".join(str(int(char, 36)) for char in one[4:] + one[:4])) % 97 == 1


def _is_russian(bank: str, one: str) -> bool:
    """The bank's last three digits and the account, by the Bank of Russia's weights; for the central bank's own
    accounts the digits stand otherwise, and nobody pays a bill there."""
    digits = bank[-3:] + one
    return sum(int(digit) * _WEIGHTS[at % 3] % 10 for at, digit in enumerate(digits)) % 10 == 0
