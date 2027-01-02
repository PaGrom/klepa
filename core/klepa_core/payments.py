"""#851: which open bill a document may pay. Core only finds the periods whose own paper has a sum of this one, and
keeps a silent filing's doubt; whether it is that supplier's, and paid, the model says from the papers. A sum alone
closes nothing."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Collection, Iterator, Sequence
from datetime import date, timedelta
from typing import NamedTuple

from .knowledge import of_its_record
from .matters import visible_spaces
from .papers import of_a_mail

# an open period of a bill Klepa reminds of (`nudge`), its thing not closed
_OPEN = (
    "SELECT d.id AS period, d.due_on, d.label, i.* FROM due_period d JOIN item i ON i.id = d.item_id "
    "WHERE d.state = 'open' AND i.state = 'open' AND i.nudge = 1 AND i.kind = 'due' "
    "AND (i.matter_id IS NULL OR EXISTS (SELECT 1 FROM matter m WHERE m.id = i.matter_id AND m.state = 'open'))"
)
# a silent filing's doubt: its question goes with the bill's reminder, never as a message of its own (R2.5)
_DOUBT = (
    "SELECT q.*, f.evidence_id AS record, e.space_id AS record_space FROM payment_question q "
    "JOIN filing f ON f.extraction_id = q.filing_id JOIN evidence e ON e.id = f.evidence_id "
    "JOIN due_period d ON d.id = q.row_id WHERE f.fresh = 0 AND d.state = 'open' "
)


# A number written like money: with cents, or beside a currency. `remember` has no field for a sum, so it stands among
# the account, contract and meter numbers that both papers of a supplier share, often several in one value.
_NUMBER = re.compile(
    r"(?:(?<![\w.,])(?<!\w[-/:])|(?<=\b[A-Z]{3}))(?P<whole>\d{1,3}(?:[ \u00a0\u202f'\u2019.,]\d{3})+|\d+)"
    r"(?:[.,](?P<cents>\d{1,2}))?(?!\d|[.,/:\-]\d)"
)
_CURRENCY = (  # three capitals alone may be a tax or terminal number
    r"(?:\b(?:AED|AMD|AUD|AZN|BAM|BGN|BRL|BYN|CAD|CHF|CNY|CZK|DKK|EUR|GBP|GEL|HUF|ILS|INR|ISK|JPY|KGS|KRW|KZT|MDL|"
    r"MKD|MXN|NOK|NZD|PLN|RON|RSD|RUB|SEK|THB|TRY|UAH|USD|UZS)|[\u20ac$\u00a3\u20bd\u20b4])"
)
_BEFORE = re.compile(_CURRENCY + r"\s?[-\u2212]?$")
_AFTER = re.compile(r"\s?" + _CURRENCY.replace(r"\b", "") + r"(?![A-Za-z])")
_PERCENT = re.compile(r"\s?%")
_DAY = 32  # below it, a number with two decimals and no currency may be a day and month or a time


def written_numbers(text: str) -> dict[str, bool]:
    """Each number of the text, however its digits are grouped, and whether it is written like money there."""
    found: dict[str, bool] = {}
    for _, _, number, money in numbers_at(text):
        found[number] = found.get(number, False) or money
    return found


def numbers_at(text: str) -> Iterator[tuple[int, int, str, bool]]:
    """The same, one by one, each with where it stands."""
    for number in _NUMBER.finditer(text):
        whole = "".join(char for char in number["whole"] if char.isdigit()).lstrip("0") or "0"
        cents = (number["cents"] or "").ljust(2, "0")
        one = whole if cents == "00" else f"{whole}.{cents}"
        money = bool(_BEFORE.search(text[: number.start()]) or _AFTER.match(text, number.end())) or (
            len(number["cents"] or "") == 2 and float(one) >= _DAY and not _PERCENT.match(text, number.end())
        )
        if one != "0":
            yield number.start(), number.end(), one, money


def names_money(text: str) -> bool:
    """The text has a number written like money."""
    return any(written_numbers(text).values())


def sum_in(text: str, given: str) -> bool:
    """`given` is one sum of money and nothing else, and the text has its number."""
    [*numbers] = written_numbers(given).items()
    left = re.sub(_CURRENCY, "", _NUMBER.sub("", given))
    return len(numbers) == 1 and numbers[0][1] and not left.strip() and numbers[0][0] in written_numbers(text)


def sums(conn: sqlite3.Connection, records: Collection[str]) -> dict[str, set[str]]:
    """The sums each record gives, by what is known of it: a number of a fact's value that the value or its quote
    writes like money."""
    found: dict[str, set[str]] = {}
    for record, value, quote in conn.execute(
        "SELECT source_evidence_id, COALESCE(field_value, statement), quote FROM fact "
        "WHERE source_evidence_id IN (SELECT value FROM json_each(?)) AND superseded_by IS NULL "
        "AND status != 'hidden' AND (field_kind IS NULL OR field_kind LIKE 'other%' OR field_kind LIKE 'number%') "
        f"AND {of_its_record()}",
        (json.dumps(sorted(records)),),
    ):
        quoted = written_numbers(str(quote or ""))
        here = {one for one, money in written_numbers(str(value)).items() if money or quoted.get(one)}
        if here:
            found.setdefault(str(record), set()).update(here)
    return found


def _papers(conn: sqlite3.Connection, state: str = "open") -> dict[int, list[str]]:
    """The records whose filing gave each period of that state: the bill itself, not what was linked later."""
    found: dict[int, list[str]] = {}
    for period, record in conn.execute(
        "SELECT e.row_id, f.evidence_id FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id "
        "JOIN due_period d ON d.id = e.row_id WHERE d.state = ? AND e.kind IN ('added', 'period') ORDER BY e.id",
        (state,),
    ):
        found.setdefault(int(period), []).append(str(record))
    return found


class Match(NamedTuple):
    """An open period, the record that may show it paid or be its bill, and the sums they share, the largest first."""

    row: sqlite3.Row
    record: str
    sums: tuple[str, ...]


def same_sum(conn: sqlite3.Connection, record: str) -> list[Match]:
    """The open periods whose own paper has a sum of this record, each with that paper; not the record's own."""
    here = sums(conn, [record]).get(record)
    if not here:
        return []
    papers = {period: given for period, given in _papers(conn).items() if record not in given}
    theirs = sums(conn, {paper for given in papers.values() for paper in given})
    found = []
    for row in conn.execute(f"{_OPEN} ORDER BY d.due_on, d.id"):
        for paper in papers.get(int(row["period"]), ()):
            shared = here & theirs.get(paper, set())
            if shared:
                found.append(Match(row, paper, tuple(sorted(shared, key=float, reverse=True))))
                break
    return found


def no_sum(conn: sqlite3.Connection, items: Collection[int], until: str) -> list[sqlite3.Row]:
    """The open periods of these bills due by that day whose sum nobody knows: what a receipt may be for as well."""
    papers = _papers(conn)
    known = sums(conn, {paper for given in papers.values() for paper in given})
    rows = conn.execute(
        f"{_OPEN} AND i.id IN (SELECT value FROM json_each(?)) AND d.due_on <= ? ORDER BY d.due_on, d.id",
        (json.dumps(sorted(items)), until),
    ).fetchall()
    return [row for row in rows if not any(paper in known for paper in papers.get(int(row["period"]), ()))]


PAID_DAYS = 62  # before the open period's day: a copy of an earlier month's receipt seldom comes later


def paid_alike(conn: sqlite3.Connection, match: Match) -> list[tuple[sqlite3.Row, str | None, float]]:
    """The periods marked paid that a paper of this sum may be the receipt of just as well, each with its sum and when
    it was marked: of any bill with that very sum, and of this bill those whose sum nobody knows. Copies of a receipt
    keep coming, and many a bill has the same sum every month."""
    papers = _papers(conn, "done")
    known = sums(conn, {paper for given in papers.values() for paper in given})
    due = date.fromisoformat(str(match.row["due_on"]))
    found = []
    for row in conn.execute(
        "SELECT d.id AS period, d.due_on, d.label, i.*, (SELECT MAX(n.done_at) FROM item_done n "
        "WHERE n.item_id = i.id AND n.occurrence IN (d.cycle, d.due_on)) AS marked "
        "FROM due_period d JOIN item i ON i.id = d.item_id "
        "WHERE d.state = 'done' AND i.nudge = 1 AND d.due_on BETWEEN ? AND ? ORDER BY d.due_on, d.id",
        ((due - timedelta(days=PAID_DAYS)).isoformat(), (due + timedelta(days=PAID_DAYS)).isoformat()),
    ).fetchall():
        theirs = set().union(*(known.get(paper, set()) for paper in papers.get(int(row["period"]), ())))
        if row["marked"] is None or not match.sums:
            continue
        shared = [one for one in match.sums if one in theirs]
        if shared or (not theirs and int(row["id"]) == int(match.row["id"])):
            found.append((row, shared[0] if shared else None, float(row["marked"])))
    return found


def open_period(conn: sqlite3.Connection, period: int) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(f"{_OPEN} AND d.id = ?", (period,)).fetchone()
    return row


def may_hear(person: str, record_space: str) -> bool:
    """A question names the receipt it is about: it is for who may read that paper, and nobody else (#1311)."""
    return record_space in visible_spaces(person)


def doubts(
    conn: sqlite3.Connection, periods: Collection[int], states: Sequence[str] = ("pending", "asked")
) -> list[sqlite3.Row]:
    """The doubts silent filings had about these periods, still open, the oldest first."""
    marks, wanted = ", ".join("?" * len(periods)), ", ".join("?" * len(states))
    return conn.execute(
        f"{_DOUBT} AND q.row_id IN ({marks}) AND q.state IN ({wanted}) ORDER BY q.id", (*periods, *states)
    ).fetchall()


def doubts_of(conn: sqlite3.Connection, record: str) -> list[sqlite3.Row]:
    """The same, of this record's filing."""
    return conn.execute(
        f"{_DOUBT} AND f.evidence_id = ? AND q.state IN ('pending', 'asked') ORDER BY q.id", (record,)
    ).fetchall()


def asked_before(conn: sqlite3.Connection, record: str, period: int) -> bool:
    """Whether a filing of this record had a question about this period already, whatever came of it."""
    found = conn.execute(
        "SELECT 1 FROM payment_question q JOIN filing f ON f.extraction_id = q.filing_id "
        "WHERE f.evidence_id = ? AND q.row_id = ?",
        (record, period),
    ).fetchone()
    return found is not None


def may_pay(conn: sqlite3.Connection, record: str, spaces: Collection[str]) -> list[Match]:
    """The open periods this record may have to do with a payment of, each with the record that may show it: those of
    its sum, those its filing doubted, and, of a bill, those another record's filing did. Only records of these
    spaces are named."""
    own = [period for period, given in _papers(conn).items() if record in given]
    bill = conn.execute(  # a paper that gave a period is a bill: next month's of the same sum pays nothing
        "SELECT 1 FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id "
        "WHERE f.evidence_id = ? AND e.row_id IS NOT NULL AND e.kind IN ('added', 'period')",
        (record,),
    ).fetchone()
    found: dict[int, Match] = {}
    if not bill:
        found = {int(one.row["period"]): Match(one.row, record, one.sums) for one in same_sum(conn, record)}
    for doubt in (*doubts_of(conn, record), *(doubts(conn, own) if own else ())):
        row = open_period(conn, int(doubt["row_id"]))
        if row is not None and doubt["record_space"] in spaces:
            found.setdefault(int(row["period"]), Match(row, str(doubt["record"]), ()))
    found = {period: one for period, one in found.items() if not of_a_mail(conn, one.record)}  # #986: only asked about
    return sorted(found.values(), key=lambda one: (str(one.row["due_on"]), int(one.row["period"])))
