"""Due periods (bills and summaries, design of 2026-12-21, R4.1, R5.1-R5.4): one row per rule cycle of a repeating
`due` item. A row stands for one occurrence of the item's rule (its `cycle`, the key) and keeps its own due day
(`due_on`, which a bill may move) and the period a record names (`label`, shown only). A second bill of one month
(`extra`, #750) stands for no occurrence: its cycle is a free day beside the rule's. Rows are kept for the next
`HORIZON_DAYS` by `ensure_rows`; for an item not nudged a row only mirrors `item_done` (matters.close and reopen)."""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from calendar import monthrange
from collections import Counter
from collections.abc import Callable, Collection, Sequence
from datetime import date, datetime, timedelta, tzinfo
from datetime import time as time_of_day
from zoneinfo import ZoneInfo

from .db import transaction
from .host.served import clean
from .knowledge import of_its_record
from .locale import repeat_words
from .matters import came_at, close_past, done_row, item_visible
from .recurrence import Rule, date_parts, next_occurrence, occurrences, place
from .still_says import of_another_paper

_log = logging.getLogger(__name__)
Settled = dict[str, list[dict[str, str]]]  # what is paid and what is done, each named with its day (#729)
HORIZON_DAYS = 35  # a month's summary on the 1st sees the whole month; a bill at a month's edge its two days before
ENSURE_AT = time_of_day(8, 50)  # local: before the 09:00 jobs
_NOON = time_of_day(12)  # a cycle is a day: noon keeps it clear of clock changes
_LOOK_BACK = 800  # days: enough for any rule's previous cycle (yearly every 2 at most in practice)


def _cycles(rule: Rule, anchor: date, first: date, last: date, zone: ZoneInfo) -> list[date]:
    """The rule's days in [first, last]."""
    after = place(first - timedelta(days=1), _NOON, zone)
    return [moment.date() for moment in occurrences(rule, anchor, _NOON, zone, after, place(last, _NOON, zone))]


def _around(rule: Rule, anchor: date, day: date, zone: ZoneInfo) -> tuple[date | None, date | None]:
    """The rule's last day on or before `day`, and its first day after it."""
    before = _cycles(rule, anchor, day - timedelta(days=_LOOK_BACK), day, zone)
    following = next_occurrence(rule, anchor, _NOON, zone, place(day, _NOON, zone))
    return (before[-1] if before else None), (None if following is None else following.date())


def cycle_for(rule: Rule, anchor: date, day: date, zone: ZoneInfo) -> date:
    """The rule's day nearest to `day` (the earlier on a tie); `day` itself when the rule has none."""
    before, after = _around(rule, anchor, day, zone)
    if before is None:
        return after or day
    if after is None or (day - before) <= (after - day):
        return before
    return after


def half_gap(rule: Rule, anchor: date, cycle: date, zone: ZoneInfo) -> int:
    """Half the days between `cycle` and its neighbouring cycles (the smaller gap), rounded down."""
    if rule.kind == "once":
        return _LOOK_BACK
    before = _around(rule, anchor, cycle - timedelta(days=1), zone)[0]
    following = _around(rule, anchor, cycle, zone)[1]
    gaps = [(cycle - before).days] if before is not None else []
    gaps += [(following - cycle).days] if following is not None else []
    return max(0, min(gaps) // 2) if gaps else _LOOK_BACK


def _item_rule(row: sqlite3.Row) -> tuple[Rule, date] | None:
    if row["rule"] is None or row["on_date"] is None:
        return None
    return Rule.from_json(str(row["rule"])), date.fromisoformat(str(row["on_date"]))


def nearest_row(conn: sqlite3.Connection, item: int, day: date, zone: ZoneInfo) -> sqlite3.Row | None:
    """The item's row (not dropped) whose due day or cycle is within half a rule gap of `day`, the nearest first. A
    second bill of a month is found by its own due day, or by a day of that same month's (#750)."""
    row = conn.execute("SELECT rule, on_date FROM item WHERE id = ?", (item,)).fetchone()
    found = None if row is None else _item_rule(row)
    if found is None:
        return None
    rule, anchor = found
    of_day = cycle_for(rule, anchor, day, zone)
    half = half_gap(rule, anchor, of_day, zone)
    best: tuple[int, sqlite3.Row] | None = None
    for period in conn.execute("SELECT * FROM due_period WHERE item_id = ? AND state != 'dropped'", (item,)):
        due, cycle = date.fromisoformat(str(period["due_on"])), date.fromisoformat(str(period["cycle"]))
        distance = min(abs((due - day).days), abs((cycle - day).days))
        if distance > half or (best is not None and distance >= best[0]):
            continue
        if not period["extra"] or due == day or cycle_for(rule, anchor, cycle, zone) == of_day:
            best = (distance, period)
    return None if best is None else best[1]


def add_row(
    conn: sqlite3.Connection,
    item: int,
    cycle: date,
    due_on: date,
    label: str | None,
    made_by: str,
    now: float,
    *,
    extra: bool = False,
) -> int:
    """The item's row for `cycle`, made once: its id."""
    state = "done" if done_row(conn, item, cycle.isoformat()) is not None else "open"
    conn.execute(  # a row dropped when its item stopped being due comes back with it
        "INSERT INTO due_period(item_id, cycle, due_on, label, state, made_by, created_at, updated_at, extra) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(item_id, cycle) DO UPDATE SET state = excluded.state, "
        "updated_at = excluded.updated_at WHERE due_period.state = 'dropped'",
        (item, cycle.isoformat(), due_on.isoformat(), label, state, made_by, now, now, int(extra)),
    )
    found = conn.execute(
        "SELECT id FROM due_period WHERE item_id = ? AND cycle = ?", (item, cycle.isoformat())
    ).fetchone()
    return int(found[0])


def ensure_rows(conn: sqlite3.Connection, today: date, zone: ZoneInfo, now: float, horizon: int = HORIZON_DAYS) -> int:
    """`ensure_rows_in`, in a transaction of its own."""
    with transaction(conn):
        return ensure_rows_in(conn, today, zone, now, horizon)


def ensure_rows_in(conn: sqlite3.Connection, today: date, zone: ZoneInfo, now: float, horizon: int) -> int:
    """Rows for every cycle due within `horizon` days, up to its last day, of every open repeating `due` item that is
    not over (not in a closed thing, nor past its end but for a bill's last paper, #760), each cycle's row made once
    (R5.3; a filing's row stands for its cycle wherever its due day moved, #593.6); an open row ahead of an item no
    longer so goes (`dropped`, and comes back with it); for an item not nudged, an open row older than its latest cycle
    by today lapses (#255, R5.1). How many rows were made. In the caller's transaction (#593.3)."""
    made = 0
    _judge_all(conn, today, zone)
    _settle(conn, today, now)
    items = conn.execute(
        f"SELECT i.* FROM item i LEFT JOIN matter m ON m.id = i.matter_id WHERE {_DUE}", (today.isoformat(),)
    ).fetchall()
    for item in items:
        try:
            made += _ensure_item(conn, item, today, zone, now, horizon)
        except Exception:  # one item's broken rule stops no other, nor Core's start (final review M3)
            _log.exception("due periods of item %s", item["id"])
    return made


def _cycle_kept(conn: sqlite3.Connection, item: int, rule: Rule, anchor: date, cycle: date, zone: ZoneInfo) -> bool:
    """A row (not dropped, no second bill) stands for this cycle: its own cycle within half a gap of it and nearer to
    no other, wherever its due day moved (#593.6: a December bill due 01-14 is no January row; R5.3: a rule moved by
    days adds none beside the old row)."""
    half = half_gap(rule, anchor, cycle, zone)
    rows = conn.execute("SELECT cycle FROM due_period WHERE item_id = ? AND state != 'dropped' AND NOT extra", (item,))
    days = [date.fromisoformat(str(row[0])) for row in rows]
    return any(abs((day - cycle).days) <= half and cycle_for(rule, anchor, day, zone) == cycle for day in days)


def _beside(rule: Rule, anchor: date, cycle: date, due_on: date, taken: Collection[str], zone: ZoneInfo) -> date | None:
    """A free day for a second bill of `cycle`'s month: the nearest to `due_on` of those nearer to no other day of the
    rule. None where there is none (a rule of every day)."""
    before = _around(rule, anchor, cycle - timedelta(days=1), zone)[0]
    after = _around(rule, anchor, cycle, zone)[1]
    back = 0 if before is None else ((cycle - before).days - 1) // 2
    ahead = 0 if after is None else (after - cycle).days // 2
    days = (cycle + timedelta(days=n) for n in range(-back, ahead + 1) if n)
    free = [day for day in days if day.isoformat() not in taken]
    return min(free, key=lambda day: (abs((day - due_on).days), day), default=None)


def _move(conn: sqlite3.Connection, row: sqlite3.Row, cycle: date, extra: bool) -> None:
    """The row at another cycle, its done mark with it."""
    conn.execute("UPDATE due_period SET cycle = ?, extra = ? WHERE id = ?", (cycle.isoformat(), int(extra), row["id"]))
    conn.execute(
        "UPDATE item_done SET occurrence = ? WHERE item_id = ? AND occurrence = ?",
        (cycle.isoformat(), row["item_id"], row["cycle"]),
    )


def _set_aside(conn: sqlite3.Connection, row: sqlite3.Row, rule: Rule, anchor: date, zone: ZoneInfo) -> bool:
    """A second bill goes beside the month its due day is of, when there is a free day."""
    due_on, item = date.fromisoformat(str(row["due_on"])), int(row["item_id"])
    taken = _row_days(conn, item) | _done_days(conn, item)
    free = _beside(rule, anchor, cycle_for(rule, anchor, due_on, zone), due_on, taken, zone)
    if free is not None:
        _move(conn, row, free, extra=True)
    return free is not None


def _judge_all(conn: sqlite3.Connection, today: date, zone: ZoneInfo) -> None:
    """Every item's, one not kept now too: before a paper or its end takes the row for what it is not."""
    for item in conn.execute(
        "SELECT id, rule, on_date FROM item WHERE id IN (SELECT item_id FROM due_period WHERE extra IS NULL)"
    ).fetchall():
        try:
            found = _item_rule(item)
            if found is not None and found[0].kind != "once":
                _judge_old(conn, int(item["id"]), *found, today, zone)
        except Exception:  # as below: one broken rule stops no other item
            _log.exception("old due periods of item %s", item["id"])


def _judge_old(conn: sqlite3.Connection, item: int, rule: Rule, anchor: date, today: date, zone: ZoneInfo) -> None:
    """Once for the rows of a Klepa before the mark (`extra` empty): it put a second bill in the next month's place, so
    that month's own bill had no row and no reminder (#750). Such a row is due before its cycle, nearer to an earlier
    one that has a row; ahead of today it goes beside that one. A later month's own bill that had to go one further
    for it takes the place it leaves. Only once: a new row says what it is, however its due day is corrected."""
    left: set[str] = set()
    for row in conn.execute(
        "SELECT * FROM due_period WHERE item_id = ? AND extra IS NULL AND cycle >= ? ORDER BY cycle",
        (item, today.isoformat()),
    ).fetchall():
        month = cycle_for(rule, anchor, date.fromisoformat(str(row["due_on"])), zone)
        if month >= date.fromisoformat(str(row["cycle"])):
            continue
        if month.isoformat() in _row_days(conn, item):
            if _set_aside(conn, row, rule, anchor, zone):
                left.add(str(row["cycle"]))
        elif month.isoformat() in left:
            _move(conn, row, month, extra=False)
            left.add(str(row["cycle"]))
    conn.execute("UPDATE due_period SET extra = 0 WHERE item_id = ? AND extra IS NULL", (item,))


def _row_days(conn: sqlite3.Connection, item: int) -> set[str]:
    return {str(row[0]) for row in conn.execute("SELECT cycle FROM due_period WHERE item_id = ?", (item,))}


def _done_days(conn: sqlite3.Connection, item: int) -> set[str]:
    return {str(row[0]) for row in conn.execute("SELECT occurrence FROM item_done WHERE item_id = ?", (item,))}


# an item whose rows are kept: open, due, repeating, in no closed thing, not past its end; a bill past it too, whose
# last paper may still be owed (#760; no new day of the rule comes after the end)
_DUE = (
    "i.state = 'open' AND i.kind = 'due' AND i.rule IS NOT NULL AND i.on_date IS NOT NULL "
    "AND (i.end_date IS NULL OR i.end_date >= ? OR i.nudge) AND (i.matter_id IS NULL OR m.state = 'open')"
)


# the day a row waits for: a second bill's cycle is only a free day near its due day
_DAY = "CASE WHEN extra THEN due_on ELSE cycle END"


def end_day(row: str, nudge: str) -> str:
    """SQL: the day of a period that its item's end is held against. A bill's is the earlier of its due day and the
    rule's own: what a paper moved past the end, or back before it, is still owed (#760)."""
    return (
        f"CASE WHEN {row}.extra THEN {row}.due_on WHEN {nudge} THEN MIN({row}.cycle, {row}.due_on) ELSE {row}.cycle END"
    )


_END_DAY = end_day("due_period", "(SELECT nudge FROM item WHERE id = item_id)")


def _settle(conn: sqlite3.Connection, today: date, now: float) -> None:
    """Rows of items no longer kept (final review I2): one ahead, or past the item's end, is dropped; for an item not
    nudged, one already passed lapses. A bill's past row stays open: it reminds until paid."""
    gone = f"SELECT i.id FROM item i LEFT JOIN matter m ON m.id = i.matter_id WHERE i.state = 'open' AND NOT ({_DUE})"
    conn.execute(
        f"UPDATE due_period SET state = 'dropped', updated_at = ? WHERE state = 'open' AND ("
        f"({_END_DAY} > ? AND item_id IN ({gone})) "
        f"OR {_END_DAY} > (SELECT end_date FROM item WHERE id = item_id))",
        (now, today.isoformat(), today.isoformat()),
    )
    conn.execute(
        f"UPDATE due_period SET state = 'lapsed', updated_at = ? WHERE state = 'open' AND {_DAY} <= ? "
        f"AND item_id IN ({gone} AND i.nudge = 0)",
        (now, today.isoformat(), today.isoformat()),
    )


def _ensure_item(
    conn: sqlite3.Connection, item: sqlite3.Row, today: date, zone: ZoneInfo, now: float, horizon: int
) -> int:
    rule, anchor = Rule.from_json(str(item["rule"])), date.fromisoformat(str(item["on_date"]))
    if rule.kind == "once":
        return 0
    created = datetime.fromtimestamp(float(item["created_at"]), zone).date()
    last = today + timedelta(days=horizon)
    if item["end_date"] is not None:
        last = min(last, date.fromisoformat(str(item["end_date"])))
    for row in conn.execute(  # before the rule's days, so a paper's day wins: a second bill, a month's own by its paper
        "SELECT * FROM due_period WHERE item_id = ? AND state = 'dropped' AND due_on >= ? "
        f"AND (extra OR (? AND made_by = 'filing')) AND {_END_DAY} <= COALESCE(?, '9999')",
        (item["id"], today.isoformat(), item["nudge"], item["end_date"]),
    ).fetchall():
        month = cycle_for(rule, anchor, date.fromisoformat(str(row["cycle"])), zone)
        if row["extra"] or not _cycle_kept(conn, int(item["id"]), rule, anchor, month, zone):
            paid = done_row(conn, int(item["id"]), str(row["cycle"])) is not None
            conn.execute(
                "UPDATE due_period SET state = ?, updated_at = ? WHERE id = ?",
                ("done" if paid else "open", now, row["id"]),
            )
    made = 0
    for cycle in _cycles(rule, anchor, max(today, created, anchor), last, zone):
        second = conn.execute(
            "SELECT * FROM due_period WHERE item_id = ? AND cycle = ? AND extra", (item["id"], cycle.isoformat())
        ).fetchone()
        if second is not None:  # the rule moved onto its day, which is this month's own bill's
            _set_aside(conn, second, rule, anchor, zone)
        if _cycle_kept(conn, int(item["id"]), rule, anchor, cycle, zone):
            continue
        add_row(conn, int(item["id"]), cycle, cycle, None, "rule", now)
        made += 1
    if not item["nudge"]:
        latest = conn.execute(
            "SELECT MAX(cycle) FROM due_period WHERE item_id = ? AND cycle <= ? AND NOT extra",
            (item["id"], today.isoformat()),
        ).fetchone()[0]
        if latest is not None:
            conn.execute(
                "UPDATE due_period SET state = 'lapsed', updated_at = ? WHERE item_id = ? AND state = 'open' "
                f"AND {_DAY} < ?",
                (now, item["id"], latest),
            )
    return made


def reanchored(conn: sqlite3.Connection, item: int, today: date, zone: ZoneInfo, now: float) -> int:
    """`reanchored_in`, in a transaction of its own."""
    with transaction(conn):
        return reanchored_in(conn, item, today, zone, now)


def reanchored_in(conn: sqlite3.Connection, item: int, today: date, zone: ZoneInfo, now: float) -> int:
    """After the item's day or rule moved: for an item not nudged, its open rows still ahead that its rule made and the
    new rule lacks go (they mirrored the old days only); a past row, one a bill set, and every row of a nudged bill
    stay (R3.1, R5.3); then the new days' rows come. In the caller's transaction (#593.3)."""
    row = conn.execute("SELECT rule, on_date, nudge FROM item WHERE id = ?", (item,)).fetchone()
    found = None if row is None else _item_rule(row)
    for period in conn.execute(
        "SELECT id, cycle FROM due_period WHERE item_id = ? AND state = 'open' AND made_by = 'rule' AND cycle > ? "
        "AND ?",  # a bill's rows keep their days and survive (R3.1, R5.3; final review I1): its mirror only
        (item, today.isoformat(), row is not None and not row["nudge"]),
    ).fetchall():
        cycle = date.fromisoformat(str(period["cycle"]))
        if found is None or cycle not in _cycles(found[0], found[1], cycle, cycle, zone):
            named = conn.execute(  # a row a filing or its question names is dropped, never deleted (final review M5)
                "SELECT 1 FROM filing_effect WHERE row_id = ? "
                "UNION ALL SELECT 1 FROM payment_question WHERE row_id = ?",
                (period["id"], period["id"]),
            ).fetchone()
            if named is None:
                conn.execute("DELETE FROM due_period WHERE id = ?", (period["id"],))
            else:
                conn.execute("UPDATE due_period SET state = 'dropped' WHERE id = ?", (period["id"],))
    return ensure_rows_in(conn, today, zone, now, HORIZON_DAYS)


def place_period(
    conn: sqlite3.Connection, item: int, due_on: date, label: str | None, zone: ZoneInfo, now: float, *, new: bool,
    came: float | None = None, filing: int | None = None,
) -> tuple[str, int]:  # fmt: skip
    """A bill's period, as a document gives it (bills PR 2a): the item's row within half a gap of `due_on` takes its
    day and label ("adopted"), unless it is paid already ("paid", nothing changes) and `new` is not given; otherwise a
    row of its own comes at the rule's cycle nearest `due_on`, or beside it when that is taken ("added"). `came`: when
    the document came, for one filed by itself: a due day a person or a newer document gave since stays ("kept",
    #1010), and `new` makes no second row beside the one that another `filing` of the same record gave."""
    row = conn.execute("SELECT rule, on_date FROM item WHERE id = ?", (item,)).fetchone()
    found = None if row is None else _item_rule(row)
    if found is None:
        raise ValueError("no repeating item")
    rule, anchor = found
    with transaction(conn):
        near = nearest_row(conn, item, due_on, zone)
        if near is None and not new:  # its month's own row, dropped with its thing or just out of reach: no second bill
            near = conn.execute(
                "SELECT * FROM due_period WHERE item_id = ? AND cycle = ?",
                (item, cycle_for(rule, anchor, due_on, zone).isoformat()),
            ).fetchone()
        if near is not None and not new:
            if near["state"] == "done" or done_row(conn, item, str(near["cycle"])) is not None:
                conn.execute("UPDATE due_period SET state = 'done' WHERE id = ?", (near["id"],))
                return "paid", int(near["id"])
            other = near["due_on"] != due_on.isoformat() or near["state"] == "dropped"
            if came is not None and other and said_since(conn, near, came) is not None:
                return "kept", int(near["id"])
            conn.execute(
                "UPDATE due_period SET due_on = ?, label = COALESCE(?, label), made_by = 'filing', "
                "state = 'open', updated_at = ? WHERE id = ?",
                (due_on.isoformat(), label, now, near["id"]),
            )
            return "adopted", int(near["id"])
        if came is not None and near is not None and _gave_before(conn, near, filing) and said_since(conn, near, came):
            return "kept", int(near["id"])
        taken = _row_days(conn, item)
        if new:  # another bill than one done with no row: on its day it would be born paid
            taken |= _done_days(conn, item)
        cycle, extra = _place(rule, anchor, due_on, taken, new, zone)
        return "added", add_row(conn, item, cycle, due_on, label, "filing", now, extra=extra)


def _gave_before(conn: sqlite3.Connection, period: sqlite3.Row, filing: int | None) -> bool:
    """The record of this filing gave the period when it was filed before: two bills of one paper come in one filing,
    which may run again."""
    gave = conn.execute(
        "SELECT 1 FROM filing_effect x JOIN filing f ON f.extraction_id = x.filing_id "
        "WHERE x.row_id = ? AND x.kind IN ('added', 'period') "
        "AND (f.extraction_id <> ? OR x.created_at < f.started_at) "
        "AND f.evidence_id = (SELECT evidence_id FROM filing WHERE extraction_id = ?)",
        (period["id"], filing, filing),
    )
    return gave.fetchone() is not None


def said_since(conn: sqlite3.Connection, period: sqlite3.Row, came: float) -> str | None:
    """Who gave the period after a document that came then: a person, who changed its thing since, or a paper that
    came later; None when nobody did (#1010)."""
    person_at = conn.execute("SELECT person_at FROM item WHERE id = ?", (period["item_id"],)).fetchone()[0]
    if person_at is not None and came < person_at:
        return "person"
    gave = conn.execute(
        "SELECT DISTINCT f.evidence_id FROM filing_effect x JOIN filing f ON f.extraction_id = x.filing_id "
        "WHERE x.row_id = ? AND x.kind IN ('added', 'period')",
        (period["id"],),
    ).fetchall()
    return "paper" if any(came < came_at(conn, str(record)) for (record,) in gave) else None


def expected(conn: sqlite3.Connection, period: sqlite3.Row) -> bool:
    """#1046: whether the day of this period of a bill is Core's own guess from the repeat."""
    item = conn.execute("SELECT * FROM item WHERE id = ?", (period["item_id"],)).fetchone()
    return item is not None and guessed(conn, item, date.fromisoformat(str(period["due_on"])))


def guessed(conn: sqlite3.Connection, item: sqlite3.Row, day: date) -> bool:
    """#1046: whether only the repeat gives this day of a thing from a document: it is not the day the thing was made
    with, no paper of it names it or gave a period on it, none says that its day comes back, and no person set or
    changed when the thing is. That it comes back a fact's value says ("---05"), or its quote ("by the same day of
    every month"); that the fact is marked as repeating tells nothing, for a reading marks any bill's day so. In doubt
    it is a guess, which is never untrue."""
    if item["source"] != "document" or item["person_at"] is not None or item["kind"] != "due":
        return False
    if item["rule"] is None or Rule.from_json(str(item["rule"])).kind == "once" or item["on_date"] == day.isoformat():
        return False
    given = conn.execute(
        "SELECT 1 FROM due_period r WHERE r.item_id = ? AND r.due_on = ? AND (r.made_by = 'filing' OR EXISTS (SELECT 1 "
        "FROM filing_effect e WHERE e.row_id = r.id AND e.kind IN ('added', 'period'))) LIMIT 1",
        (item["id"], day.isoformat()),
    ).fetchone()
    facts = conn.execute(
        "SELECT field_value, quote FROM fact WHERE source_evidence_id IN (SELECT f.evidence_id FROM filing_effect e "
        "JOIN filing f ON f.extraction_id = e.filing_id WHERE e.item_id = ?) AND field_kind LIKE 'date%' "
        "AND field_value IS NOT NULL AND superseded_by IS NULL",
        (item["id"],),
    ).fetchall()
    return given is None and not any(_gives(str(fact["field_value"]), str(fact["quote"]), day) for fact in facts)


_GIVEN = (  # a period r that a paper gave
    "(r.made_by = 'filing' OR EXISTS (SELECT 1 FROM filing_effect e WHERE e.row_id = r.id "
    "AND e.kind IN ('added', 'period')))"
)
_NEAR_ITS_DAY = 3  # days between a bill's own day and what its paper says: a weekend


def awaited(conn: sqlite3.Connection, period: sqlite3.Row, zone: ZoneInfo) -> bool:
    """#1285: whether the paper of this period of a bill is still to come: a paper gave the period before it, none gave
    this one, and none says that its day comes back (a contract's). Where the one before came without a paper too, none
    is waited for: rent, a fee. Where no period before is known at all (the catch-up keeps none of an old paper), a
    paper with one of the bill's own days of the last four repeats will do. In doubt it is not, and the bill is told
    with its day: what is wrongly waited for would be a debt that nobody hears of as one."""
    item = conn.execute("SELECT * FROM item WHERE id = ?", (period["item_id"],)).fetchone()
    found = None if item is None or not item["nudge"] or item["kind"] != "due" else _item_rule(item)
    if found is None or found[0].kind == "once":
        return False
    given = f"SELECT {_GIVEN} FROM due_period r WHERE "
    if conn.execute(f"{given} r.id = ?", (period["id"],)).fetchone()[0]:
        return False
    day, facts = date.fromisoformat(str(period["due_on"])), _dates_of(conn, item)
    if any(_gives(str(fact["field_value"]), str(fact["quote"]), day) for fact in facts):
        return False
    before = conn.execute(
        f"{given} r.item_id = ? AND r.cycle < ? AND NOT r.extra ORDER BY r.cycle DESC LIMIT 1",
        (item["id"], period["cycle"]),
    ).fetchone()
    if before is not None:
        return bool(before[0])
    rule, first = found
    cycle = date.fromisoformat(str(period["cycle"]))
    own = _cycles(rule, first, max(first, cycle - timedelta(days=_LOOK_BACK)), cycle - timedelta(days=1), zone)[-4:]
    return any(
        fact["gave"] and abs((said - one).days) <= _NEAR_ITS_DAY
        for fact in facts if (said := _full_day(str(fact["field_value"]))) is not None
        for one in own
    )  # fmt: skip


def _dates_of(conn: sqlite3.Connection, item: sqlite3.Row) -> list[sqlite3.Row]:
    """The dates in the papers of a bill and in those of its matter; `gave`: of one that gave the bill or a period of
    it, no receipt and nothing that only lies beside it."""
    return conn.execute(
        "SELECT field_value, quote, source_evidence_id IN (SELECT f.evidence_id FROM filing_effect e JOIN filing f "
        "ON f.extraction_id = e.filing_id WHERE e.item_id = ?1 AND e.kind IN ('added', 'period')) AS gave FROM fact "
        "WHERE (source_evidence_id IN (SELECT f.evidence_id FROM filing_effect e JOIN filing f "
        "ON f.extraction_id = e.filing_id WHERE e.item_id = ?1) "
        "OR source_evidence_id IN (SELECT evidence_id FROM matter_record WHERE matter_id = ?2)) "
        "AND field_kind LIKE 'date%' AND field_value IS NOT NULL AND superseded_by IS NULL",
        (item["id"], item["matter_id"]),
    ).fetchall()


def _full_day(value: str) -> date | None:
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def _gives(value: str, quote: str, day: date) -> bool:
    """A date of a paper is this day, or says that it comes back on it."""
    parts = date_parts(value.strip())
    if parts is None:
        return False
    year, month, number = parts
    last = monthrange(day.year, day.month)[1]
    same = min(number, last) == day.day  # the 31st, in a month of 30 days
    if year is None:
        return same and month in (None, day.month)
    if (year, month, number) == (day.year, day.month, day.day):
        return True
    said = " ".join(quote.casefold().split())
    return same and any(re.search(rf"(?<!\w){re.escape(words)}(?!\w)", said) for words in repeat_words())


def _place(
    rule: Rule, anchor: date, due_on: date, taken: Collection[str], new: bool, zone: ZoneInfo
) -> tuple[date, bool]:
    """The cycle of a new row due on `due_on`: the rule's nearest day while it is free. Else a day beside it, as a
    second bill of that month: in the next month's place it lost that month's own bill (#750). One said to be new,
    more than a quarter of the gap from a free day and with the other side taken, is a second bill of that other side:
    a reminder too many is better than none. A rule with no day between takes its next free one."""
    cycle = cycle_for(rule, anchor, due_on, zone)
    if new and cycle.isoformat() not in taken:
        other = next((day for day in _around(rule, anchor, due_on, zone) if day not in (None, cycle)), None)
        far = abs((due_on - cycle).days) > half_gap(rule, anchor, cycle, zone) // 2
        if far and other is not None and other.isoformat() in taken:
            cycle = other
    if cycle.isoformat() not in taken:
        return cycle, False
    free = _beside(rule, anchor, cycle, due_on, taken, zone)
    if free is not None:
        return free, True
    later = _cycles(rule, anchor, cycle + timedelta(days=1), cycle + timedelta(days=4 * 366), zone)
    return next((day for day in later if day.isoformat() not in taken), cycle), False


class Keeper:
    """Keeps the rows, and closes the events that are over: once when Core starts, then daily at ENSURE_AT."""

    def __init__(self, conn: sqlite3.Connection, zone: ZoneInfo, *, clock: Callable[[], float] = time.time) -> None:
        self.conn, self.zone, self.clock = conn, zone, clock

    def run_now(self) -> int:
        now = self.clock()
        today = datetime.fromtimestamp(now, self.zone).date()
        with transaction(self.conn):
            close_past(self.conn, today, now)
        return ensure_rows(self.conn, today, self.zone, now)

    async def daily(self, day: str) -> None:
        del day  # the clock's own day: the same one, read where the rows are made
        self.run_now()


# ---- what is paid or done (#729) ------------------------------------------------------------------------------------

# every deadline kept as an item, one row for each day it stands for: a repeating one's periods, a one-off's own day.
# A one-off is done only with a mark of its own day: its state alone says so too when its last reminder has come
# (matters.came_last), or when it was done before it moved, and then it is unsure
_DEADLINES = (
    "SELECT * FROM (SELECT r.id AS period, r.cycle AS occurrence, r.due_on, r.label, r.state AS settled, i.* "
    "FROM due_period r JOIN item i ON i.id = r.item_id WHERE i.kind = 'due' AND r.state IN ('open', 'done') "
    "UNION ALL SELECT NULL, i.on_date, COALESCE(i.end_date, i.on_date), NULL, CASE WHEN i.state = 'open' THEN 'open' "
    "WHEN EXISTS (SELECT 1 FROM item_done n WHERE n.item_id = i.id AND n.occurrence IN (i.on_date, i.end_date)) "
    "THEN 'done' ELSE 'unsure' END, i.* FROM item i "
    "WHERE i.kind = 'due' AND i.on_date IS NOT NULL AND i.state != 'cancelled' "
    "AND (i.rule IS NULL OR CASE WHEN json_valid(i.rule) THEN json_extract(i.rule, '$.kind') END = 'once') "
    "AND NOT EXISTS (SELECT 1 FROM due_period r WHERE r.item_id = i.id)) d "
)
_FILED = "FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id WHERE f.evidence_id = :record"
_OF_RECORD = (  # the items its filing touched, and those of the things it is linked to (it adds none that is there)
    f"(d.id IN (SELECT e.item_id {_FILED}) OR d.matter_id IN "
    "(SELECT matter_id FROM matter_record WHERE evidence_id = :record))"
)


def _named(row: sqlite3.Row, *, guess: bool = False) -> dict[str, str]:
    text = clean(str(row["text"]))
    named = f"{text} ({clean(str(row['label']))})" if row["label"] else text
    return {"text": named, "expected" if guess else "due_on": str(row["due_on"])}


def _row_guessed(conn: sqlite3.Connection, period: int) -> bool:
    return expected(conn, conn.execute("SELECT * FROM due_period WHERE id = ?", (period,)).fetchone())


def _settled(conn: sqlite3.Connection, person: str, rows: Sequence[sqlite3.Row], zone: tzinfo) -> Settled:
    """What of these the person may see and is paid (a bill) or done (any other deadline, for Core guesses no payment
    from a text): what it is, its day, and when that was."""
    found: Settled = {}
    for row in rows:
        if row["settled"] != "done" or not item_visible(conn, person, row):
            continue
        word, one = "paid" if row["nudge"] else "done", _named(row)
        done = conn.execute(
            "SELECT MAX(done_at) FROM item_done WHERE item_id = ? AND occurrence IN (?, ?)",
            (row["id"], row["occurrence"], row["occurrence"] if row["period"] else row["due_on"]),
        ).fetchone()[0]
        if done is not None:
            one[f"{word}_on"] = datetime.fromtimestamp(float(done), zone).date().isoformat()
        found.setdefault(word, []).append(one)
    return found


def _all_settled(
    conn: sqlite3.Connection, person: str, rows: Sequence[sqlite3.Row], today: date, zone: tzinfo
) -> Settled:
    """Nothing unless each is met, whoever's it is: one of a paper's two bills paid is not the paper paid. Beside them,
    what else of the same things is due by today and open: the paper of a repeating payment whose later period is
    late must not sound paid."""
    if any(row["settled"] != "done" for row in rows):
        return {}
    found = _settled(conn, person, rows, zone)
    if found:
        items = sorted({int(row["id"]) for row in rows})
        late = [
            _named(row, guess=row["period"] is not None and _row_guessed(conn, int(row["period"])))
            for row in conn.execute(
                _DEADLINES + f"WHERE d.id IN ({', '.join('?' * len(items))}) AND d.settled = 'open' AND d.due_on <= ? "
                "ORDER BY d.due_on, d.id",
                (*items, today.isoformat()),
            )
            if item_visible(conn, person, row)
        ]
        if late:
            found["open"] = late
    return found


def settled_between(conn: sqlite3.Connection, person: str, start: date, end: date, zone: tzinfo) -> Settled:
    """The deadlines from `start` to `end` that are met, of what the summaries tell; not a thing that comes several
    times in them, nor a long span outside the week it was done or ends in."""
    rows = conn.execute(
        _DEADLINES + "WHERE d.in_summary = 1 AND d.due_on >= :start "
        "AND CASE WHEN d.period IS NULL THEN d.on_date ELSE d.due_on END <= :end ORDER BY d.due_on, d.id",
        {"start": start.isoformat(), "end": end.isoformat()},
    ).fetchall()
    often = Counter(int(row["id"]) for row in rows if not row["nudge"])
    found = _settled(conn, person, [row for row in rows if often[int(row["id"])] < 2], zone)
    first, last = start.isoformat(), end.isoformat()
    here = {
        word: [one for one in told if one["due_on"] <= last or first <= one.get(f"{word}_on", "") <= last]
        for word, told in found.items()
    }
    return {word: told for word, told in here.items() if told}


def _its_own(conn: sqlite3.Connection, record: str, rows: Sequence[sqlite3.Row], key: str = "") -> list[sqlite3.Row]:
    """Two bills of one day may lie in one thing with both their papers (#983): once one is surely this paper's, those
    that are surely another's say nothing of it. With none that is, all count: nothing tells which it is about."""
    sure = {row[0] for row in conn.execute(f"SELECT e.item_id {_FILED}", {"record": record})}
    if not any(row["id"] in sure or (key and row["fact_key"] == key) for row in rows):
        return list(rows)
    said = conn.execute(
        "SELECT statement || ' ' || quote FROM fact WHERE source_evidence_id = :record AND superseded_by IS NULL "
        f"AND {of_its_record()} UNION ALL SELECT text FROM evidence_text WHERE evidence_id = :record",
        {"record": record},
    )
    others = of_another_paper(conn, record, [str(row[0]) for row in said])
    return [row for row in rows if row["id"] not in others]


def settled_of_record(conn: sqlite3.Connection, person: str, record: str, today: date, zone: tzinfo) -> Settled:
    """What a document asks for, once all of it is met: the periods and one-offs its filing touched, and, for an
    item it named no period of, what is due on a day the document itself gives."""
    rows = conn.execute(
        _DEADLINES + f"WHERE d.period IN (SELECT e.row_id {_FILED}) "
        f"OR (d.period IS NULL AND d.id IN (SELECT e.item_id {_FILED})) "
        f"OR ({_OF_RECORD} AND d.id NOT IN (SELECT e.item_id {_FILED} AND e.row_id IS NOT NULL) AND d.due_on IN "
        "(SELECT field_value FROM fact WHERE source_evidence_id = :record "
        f"AND superseded_by IS NULL AND status != 'hidden' AND field_kind LIKE 'date%' AND {of_its_record()})) "
        "ORDER BY d.due_on, d.id",
        {"record": record},
    ).fetchall()
    return _all_settled(conn, person, _its_own(conn, record, rows), today, zone)


def settled_of_fact(conn: sqlite3.Connection, person: str, key: str, today: date, zone: tzinfo) -> Settled:
    """The same for a fact. A date is about the deadlines of that very day, of the item it is linked to or of its
    document's, so the next period's date is not called paid; or about the period of that day its document's filing
    named, moved since (another document's extra bill may stand in a later month's place). Any other fact is as its
    document."""
    fact = conn.execute(
        "SELECT source_evidence_id, field_kind, field_value FROM fact WHERE key = ? AND superseded_by IS NULL", (key,)
    ).fetchone()
    if fact is None:
        return {}
    record = fact["source_evidence_id"]
    if not str(fact["field_kind"] or "").startswith("date"):
        return {} if record is None else settled_of_record(conn, person, str(record), today, zone)
    rows = conn.execute(
        _DEADLINES + f"WHERE (d.due_on = :day AND (d.fact_key = :key OR {_OF_RECORD})) "
        f"OR (d.occurrence = :day AND d.period IN (SELECT e.row_id {_FILED})) "
        "ORDER BY d.due_on, d.id",
        {"day": fact["field_value"], "key": key, "record": record},
    ).fetchall()
    return _all_settled(conn, person, _its_own(conn, str(record), rows, key), today, zone)
