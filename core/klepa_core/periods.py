"""Due periods (bills and summaries, design of 2026-12-21, R4.1, R5.1-R5.4): one row per rule cycle of a repeating
`due` item. A row stands for one occurrence of the item's rule (its `cycle`, the key) and keeps its own due day
(`due_on`, which a bill may move) and the period a record names (`label`, shown only). A second bill of one month
(`extra`, #750) stands for no occurrence: its cycle is a free day beside the rule's. Rows are kept for the next
`HORIZON_DAYS` by `ensure_rows`; for an item not nudged a row only mirrors `item_done` (matters.close and reopen)."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable, Collection
from datetime import date, datetime, timedelta
from datetime import time as time_of_day
from zoneinfo import ZoneInfo

from .db import transaction
from .matters import close_past, done_row
from .recurrence import Rule, next_occurrence, occurrences, place

_log = logging.getLogger(__name__)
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
    not over (not past its end, not in a closed thing), each cycle's row made once (R5.3; a filing's row stands for its
    cycle wherever its due day moved, #593.6); an open row ahead of an item no longer so goes (`dropped`, and comes
    back with it); for an item not nudged, an open row older than its latest cycle by today lapses (#255, R5.1). How
    many rows were made. In the caller's transaction (#593.3)."""
    made = 0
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


def _set_aside(conn: sqlite3.Connection, item: int, rule: Rule, anchor: date, cycle: date, zone: ZoneInfo) -> None:
    """A second bill never holds a day of the rule, or that month's own bill has no row and no reminder (#750). It does
    when the rule moved onto its day, and when an older Klepa made it: then a filing's row due before its cycle,
    nearer to an earlier one that has a row. It goes beside the month it is of, its done mark with it."""
    row = conn.execute("SELECT * FROM due_period WHERE item_id = ? AND cycle = ?", (item, cycle.isoformat())).fetchone()
    if row is None or not (row["extra"] or row["made_by"] == "filing"):
        return
    due_on = date.fromisoformat(str(row["due_on"]))
    month = cycle_for(rule, anchor, due_on, zone)
    rows = {str(each[0]) for each in conn.execute("SELECT cycle FROM due_period WHERE item_id = ?", (item,))}
    if not row["extra"] and not (month < cycle and month.isoformat() in rows):
        return
    free = _beside(rule, anchor, month, due_on, rows | _done_days(conn, item), zone)
    if free is None:
        return
    conn.execute("UPDATE due_period SET cycle = ?, extra = 1 WHERE id = ?", (free.isoformat(), row["id"]))
    conn.execute(
        "UPDATE item_done SET occurrence = ? WHERE item_id = ? AND occurrence = ?",
        (free.isoformat(), item, cycle.isoformat()),
    )


def _done_days(conn: sqlite3.Connection, item: int) -> set[str]:
    return {str(row[0]) for row in conn.execute("SELECT occurrence FROM item_done WHERE item_id = ?", (item,))}


# an item whose rows are kept: open, due, repeating, not past its end, in no closed thing
_DUE = (
    "i.state = 'open' AND i.kind = 'due' AND i.rule IS NOT NULL AND i.on_date IS NOT NULL "
    "AND (i.end_date IS NULL OR i.end_date >= ?) AND (i.matter_id IS NULL OR m.state = 'open')"
)


def _settle(conn: sqlite3.Connection, today: date, now: float) -> None:
    """Rows of items no longer kept (final review I2): one ahead, or past the item's end, is dropped; for an item not
    nudged, one already passed lapses. A bill's past row stays open: it reminds until paid."""
    gone = f"SELECT i.id FROM item i LEFT JOIN matter m ON m.id = i.matter_id WHERE i.state = 'open' AND NOT ({_DUE})"
    conn.execute(
        f"UPDATE due_period SET state = 'dropped', updated_at = ? WHERE state = 'open' AND ("
        f"(cycle > ? AND item_id IN ({gone})) "
        "OR CASE WHEN extra THEN due_on ELSE cycle END > (SELECT end_date FROM item WHERE id = item_id))",
        (now, today.isoformat(), today.isoformat()),
    )
    conn.execute(
        f"UPDATE due_period SET state = 'lapsed', updated_at = ? WHERE state = 'open' AND cycle <= ? "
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
    made = 0
    for cycle in _cycles(rule, anchor, max(today, created, anchor), last, zone):
        _set_aside(conn, int(item["id"]), rule, anchor, cycle, zone)
        if _cycle_kept(conn, int(item["id"]), rule, anchor, cycle, zone):
            continue
        add_row(conn, int(item["id"]), cycle, cycle, None, "rule", now)
        made += 1
    conn.execute(  # a second bill is no day of the rule, so it comes back here
        "UPDATE due_period SET state = 'open', updated_at = ? WHERE item_id = ? AND state = 'dropped' AND extra "
        "AND cycle >= ? AND due_on <= COALESCE(?, due_on)",
        (now, item["id"], today.isoformat(), item["end_date"]),
    )
    if not item["nudge"]:
        latest = conn.execute(
            "SELECT MAX(cycle) FROM due_period WHERE item_id = ? AND cycle <= ? AND NOT extra",
            (item["id"], today.isoformat()),
        ).fetchone()[0]
        if latest is not None:
            conn.execute(
                "UPDATE due_period SET state = 'lapsed', updated_at = ? WHERE item_id = ? AND state = 'open' "
                "AND cycle < ?",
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
    conn: sqlite3.Connection, item: int, due_on: date, label: str | None, zone: ZoneInfo, now: float, *, new: bool
) -> tuple[str, int]:
    """A bill's period, as a document gives it (bills PR 2a): the item's row within half a gap of `due_on` takes its
    day and label ("adopted"), unless it is paid already ("paid", nothing changes) and `new` is not given; otherwise a
    row of its own comes at the rule's cycle nearest `due_on`, or beside it when that is taken ("added")."""
    row = conn.execute("SELECT rule, on_date FROM item WHERE id = ?", (item,)).fetchone()
    found = None if row is None else _item_rule(row)
    if found is None:
        raise ValueError("no repeating item")
    rule, anchor = found
    with transaction(conn):
        near = nearest_row(conn, item, due_on, zone)
        if near is not None and not new:
            if near["state"] == "done":
                return "paid", int(near["id"])
            conn.execute(
                "UPDATE due_period SET due_on = ?, label = COALESCE(?, label), made_by = 'filing', "
                "state = CASE WHEN state = 'lapsed' THEN 'open' ELSE state END, updated_at = ? WHERE id = ?",
                (due_on.isoformat(), label, now, near["id"]),
            )
            return "adopted", int(near["id"])
        taken = {str(r[0]) for r in conn.execute("SELECT cycle FROM due_period WHERE item_id = ?", (item,))}
        if new:  # another bill than one done with no row: on its day it would be born paid
            taken |= _done_days(conn, item)
        cycle, extra = _place(rule, anchor, due_on, taken, new, zone)
        return "added", add_row(conn, item, cycle, due_on, label, "filing", now, extra=extra)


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
