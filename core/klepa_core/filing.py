"""Bills PR 2a: a record's filing. A record whose extraction ended with a current date in it is filed by a background
turn on its space's reader, which makes its items, bill periods and closed payments (the turn's text and tools come in
the host). It is fresh when a person sent the record in their chat less than a day before; else (a re-extraction, the
old Klepa's files, the catch-up) it is silent. The daily catch-up files the documents Klepa already holds, from the
current month on: what is still ahead first, then the rest, the oldest record first within each (R2.2)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta, tzinfo

from . import held, papers, payments
from .db import transaction
from .knowledge import of_its_record
from .recurrence import next_date

CATCHUP_AT = time(10, 0)
FRESH_SECONDS = 86400
AGAIN_SECONDS = 7 * 86400 - 3600  # a failed filing is taken again a week later, not every day (#602)
_BACK_DAYS = 62  # before the current month's first day (R3.0.1, the owner's "from the current month")
_AHEAD_DAYS = 365
DOCUMENTS = frozenset({"pdf", "image", "document", "sheet", "text"})  # readers whose record a filing takes
_NAME_CHARS = 200
_WORDS_CHARS, _WORDS_SHOWN = 500, 5  # of what was written with a record: of each sending, and of how many
_KEPT = ("stored", "processing", "processed", "failed")  # a record in another state is never filed (as reader.READABLE)
_AGAIN = (
    "UPDATE filing SET state = 'queued', fresh = ?, attempts = 0, uncounted = 0, not_before = 0, "
    "host_message_id = NULL, error = NULL, said = NULL, queued_at = ?, started_at = NULL, ended_at = NULL "
    "WHERE extraction_id = ?"
)
_DATES = (
    "SELECT field_value, repeat FROM fact WHERE source_evidence_id = ? AND superseded_by IS NULL "
    f"AND status != 'hidden' AND field_kind LIKE 'date%' AND {of_its_record()}"
)


def _dates(conn: sqlite3.Connection, evidence_id: str) -> list[sqlite3.Row]:
    return list(conn.execute(_DATES, (evidence_id,)))


def _age(received_at: object, now: float) -> float | None:
    try:
        moment = datetime.fromisoformat(str(received_at))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return now - moment.timestamp()


def queue_for(conn: sqlite3.Connection, extraction_id: int, now: float) -> bool:
    """The record's filing, once per extraction, when the record holds a current date: fresh or silent. False when
    the extraction is filed already or its record has no current date fact."""
    row = conn.execute(
        "SELECT x.evidence_id, e.channel, e.received_at, e.state FROM extraction x JOIN evidence e "
        "ON e.id = x.evidence_id WHERE x.id = ?",
        (extraction_id,),
    ).fetchone()
    if row is None or row["state"] not in _KEPT:
        return False
    if conn.execute("SELECT 1 FROM filing WHERE extraction_id = ?", (extraction_id,)).fetchone() is not None:
        return False
    if (
        not _dates(conn, str(row["evidence_id"]))
        or conn.execute(f"SELECT {papers.held('?')}", (row["evidence_id"],)).fetchone()[0]
    ):
        return False
    age = _age(row["received_at"], now)
    fresh = row["channel"] in ("telegram", "mail") and age is not None and age < FRESH_SECONDS
    conn.execute(
        "INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at) VALUES (?, ?, ?, 'queued', ?)",
        (extraction_id, row["evidence_id"], int(fresh), now),
    )
    return True


def _days(value: str, repeat: str | None, first: date, today: date) -> set[date]:
    """A date fact's days that matter to the catch-up: a one-off's own; a repeat's next from the window's start and
    from today."""
    if repeat is None:
        day = next_date(value, None, first)
        return set() if day is None else {day}
    return {day for after in (first, today) if (day := next_date(value, repeat, after - timedelta(days=1)))}


def again(conn: sqlite3.Connection, evidence_id: str, now: float) -> None:
    """They said yes to what is to be paid in a paper of their mail (#986): it is filed as if it came now. In the
    caller's transaction."""
    row = conn.execute(
        "SELECT MAX(id) FROM extraction WHERE evidence_id = ? AND state = 'done'", (evidence_id,)
    ).fetchone()
    if row[0] is not None and not conn.execute(_AGAIN, (1, now, row[0])).rowcount:
        queue_for(conn, int(row[0]), now)
        conn.execute("UPDATE filing SET fresh = 1 WHERE extraction_id = ?", (row[0],))


def catch_up(conn: sqlite3.Connection, today: date, now: float) -> int:
    """Silent filings for the records Klepa holds: a current date in [the month's first day - 62 days, today + a
    year], in no thing, and its latest done extraction not filed (or its filing failed). In R2.2's order, kept by
    `queued_at`; how many were queued."""
    first = date(today.year, today.month, 1) - timedelta(days=_BACK_DAYS)
    last = today + timedelta(days=_AHEAD_DAYS)
    rows = conn.execute(
        "SELECT e.id, e.received_at, (SELECT MAX(x.id) FROM extraction x WHERE x.evidence_id = e.id "
        "AND x.state = 'done') AS extraction_id FROM evidence e "
        f"WHERE e.state IN ({', '.join('?' * len(_KEPT))}) "
        "AND NOT EXISTS (SELECT 1 FROM matter_record m WHERE m.evidence_id = e.id) "
        "AND EXISTS (SELECT 1 FROM fact f WHERE f.source_evidence_id = e.id AND f.superseded_by IS NULL "
        f"AND f.status != 'hidden' AND f.field_kind LIKE 'date%' AND {of_its_record('f')}) "
        f"AND NOT {papers.held('e.id')}",
        _KEPT,
    ).fetchall()
    ahead: list[tuple[str, str, int, bool]] = []
    rest: list[tuple[str, str, int, bool]] = []
    for row in rows:
        if row["extraction_id"] is None:
            continue
        filed = conn.execute(
            "SELECT state, ended_at FROM filing WHERE extraction_id = ?", (row["extraction_id"],)
        ).fetchone()
        if filed is not None and (filed["state"] != "failed" or now - float(filed["ended_at"] or 0) < AGAIN_SECONDS):
            continue
        days = {
            day
            for fact in _dates(conn, str(row["id"]))
            for day in _days(str(fact["field_value"]), fact["repeat"], first, today)
            if first <= day <= last
        }
        if not days:
            continue
        entry = (str(row["received_at"]), str(row["id"]), int(row["extraction_id"]), filed is not None)
        (ahead if max(days) >= today else rest).append(entry)
    order = sorted(ahead) + sorted(rest)
    with transaction(conn):
        for position, (_, evidence_id, extraction_id, again) in enumerate(order):
            at = now + position / 1000  # the order kept: filings are issued by queued_at
            if again:
                conn.execute(_AGAIN, (0, at, extraction_id))
            else:
                conn.execute(
                    "INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at) "
                    "VALUES (?, ?, 0, 'queued', ?)",
                    (extraction_id, evidence_id, at),
                )
    return len(order)


# ---- the filing turn's message (bills PR 2a) -------------------------------------------------------------------------
_LINKED_DAYS = 62  # R2.3: the facts of a thing's other records linked lately, so a bill born after its receipt closes
_LINKED_RECORDS = 3
_DONE_SHOWN = 3
_BILL_FACTS = 15  # of a bill whose sum this record has
# open items, and done or cancelled ones of the last 62 days (the final review's I4, M10): a second letter about a paid
# one-off adds it again never, and the turn's text does not grow with history; by the later of an item's day and its
# last change, so a bill declined last week whose anchor is months old stays in sight (re-review N1)
_SHOWN = (
    "(state = 'open' OR (state IN ('done', 'cancelled') "
    "AND MAX(COALESCE(on_date, ''), date(updated_at, 'unixepoch')) >= ?))"
)


def still_closed(conn: sqlite3.Connection, effect: sqlite3.Row) -> bool:
    """Whether what a filing closed is closed yet: its period, or the one-off itself; nobody undid it since."""
    if effect["row_id"] is not None:
        row = conn.execute("SELECT state FROM due_period WHERE id = ?", (effect["row_id"],)).fetchone()
    else:
        row = conn.execute(  # a repeat's day with no period is taken as it was told
            "SELECT CASE WHEN rule IS NULL OR rule LIKE '%\"once\"%' THEN state ELSE 'done' END AS state FROM item "
            "WHERE id = ?",
            (effect["item_id"],),
        ).fetchone()
    return row is not None and row["state"] == "done"


def paid_since(conn: sqlite3.Connection, effect: sqlite3.Row) -> str | None:
    """Who paid the period a filing gave a bill, when not the filing itself (#784): None while it is open, "" when
    nobody is known. A new bill told with no period is its first one's; one with no periods, any of its days since."""
    item, row = effect["item_id"], effect["row_id"]
    if row is None:
        first = conn.execute(
            "SELECT id FROM due_period WHERE item_id = ? AND state != 'dropped' ORDER BY id LIMIT 1", (item,)
        ).fetchone()
        row = None if first is None else first["id"]
    if conn.execute(
        "SELECT 1 FROM filing_effect WHERE filing_id = ? AND item_id = ? AND kind = 'closed' AND row_id IS ?",
        (effect["filing_id"], item, row),
    ).fetchone():
        return None
    if row is None:
        done = conn.execute(
            "SELECT done_by FROM item_done WHERE item_id = ? AND done_at >= ? ORDER BY done_at LIMIT 1",
            (item, effect["created_at"]),
        ).fetchone()
        return None if done is None else str(done["done_by"]).removeprefix("klepa:")
    period = conn.execute(
        "SELECT r.state, n.done_by FROM due_period r LEFT JOIN item_done n ON n.item_id = r.item_id "
        "AND n.occurrence = r.cycle WHERE r.id = ?",
        (row,),
    ).fetchone()
    if period is None or period["state"] != "done":
        return None
    return str(period["done_by"] or "").removeprefix("klepa:")


def _visible(conn: sqlite3.Connection, person: str, item: sqlite3.Row) -> bool:
    from .matters import item_visible

    return item_visible(conn, person, item)


def _item_lines(
    conn: sqlite3.Connection, item: sqlite3.Row, names: Mapping[str, str], indent: str, zone: tzinfo
) -> list[str]:
    """An item, its periods (open ones and the last three paid, with who and when) and its reminders."""
    when = item["on_date"] or "no date"
    rule = f", repeats {item['rule']}" if item["rule"] and '"once"' not in str(item["rule"]) else ""
    head = f"{indent}i{item['id']} {item['text']} ({item['kind']}, {when}{rule}"
    head += ", nudged)" if item["nudge"] else ")"
    if item["state"] in ("cancelled", "done"):
        head += f" {item['state']}"
    lines = [head]
    rows = conn.execute(
        "SELECT * FROM (SELECT * FROM due_period WHERE item_id = ? AND state = 'open' UNION ALL "
        "SELECT * FROM (SELECT * FROM due_period WHERE item_id = ? AND state = 'done' ORDER BY cycle DESC LIMIT ?)) "
        "ORDER BY cycle",
        (item["id"], item["id"], _DONE_SHOWN),
    ).fetchall()
    for row in rows:
        line = f"{indent}  p{row['id']} due {row['due_on']}" + (f" ({row['label']})" if row["label"] else "")
        if row["state"] == "done":
            done = conn.execute(
                "SELECT done_by, done_at FROM item_done WHERE item_id = ? AND occurrence = ?",
                (item["id"], row["cycle"]),
            ).fetchone()
            who = "" if done is None else f" by {names.get(str(done['done_by']), done['done_by'])}"
            day = "" if done is None else f" on {datetime.fromtimestamp(float(done['done_at']), zone).date()}"
            line += f" paid{who}{day}"
        else:
            line += " open"
        lines.append(line)
    for reminder in conn.execute(
        "SELECT days_before, at_time, recipients FROM reminder WHERE item_id = ? AND state = 'active' ORDER BY id",
        (item["id"],),
    ):
        people = ", ".join(names.get(person, person) for person in json.loads(reminder["recipients"]))
        lines.append(f"{indent}  reminds {reminder['days_before']} days before at {reminder['at_time']} for {people}")
    return lines


def _words_sent(conn: sqlite3.Connection, record: sqlite3.Row, names: Mapping[str, str]) -> list[str]:
    """What people wrote with the record, each once, the newest last (#727: they say what the paper means to the
    family): with every sending of it, and with the other files of an album it came in with no words of its own, for
    Telegram keeps an album's caption with one of them. Only from the record's space. Somebody else's are told so: a
    forward's, and those of another sender by name."""
    from .host.recent import one_line  # it reads DOCUMENTS from here

    words: dict[str, None] = {}
    for sent in conn.execute(
        "WITH sending AS (SELECT id AS record, space_id, chat_id, media_group_id, received_at, authenticated_subject, "
        "caption, tags FROM evidence WHERE id NOT IN (SELECT evidence_id FROM arrival) "
        "UNION ALL SELECT e.id, e.space_id, a.chat_id, a.media_group_id, a.received_at, a.authenticated_subject, "
        "a.caption, a.tags FROM arrival a JOIN evidence e ON e.id = a.evidence_id) "
        "SELECT * FROM sending WHERE space_id = :space AND caption IS NOT NULL AND (record = :record OR EXISTS ("
        "SELECT 1 FROM sending own WHERE own.record = :record AND own.chat_id = sending.chat_id "
        "AND own.media_group_id = sending.media_group_id AND TRIM(COALESCE(own.caption, '')) = '')) "
        "ORDER BY received_at, record",
        {"space": record["space_id"], "record": record["id"]},
    ):
        said = one_line(sent["caption"], _WORDS_CHARS).replace('"', "'")
        if not said:
            continue
        who = str(sent["authenticated_subject"])
        if "forwarded" in json.loads(sent["tags"] or "[]"):
            said = f'"{said}" (forwarded, somebody else\'s)'
        elif who == str(record["authenticated_subject"]):
            said = f'"{said}"'
        else:
            said = f'"{said}" ({names.get(who, who)})'
        words.pop(said, None)  # said again: it is the newest
        words[said] = None
    return list(words)[-_WORDS_SHOWN:]


def filing_text(
    conn: sqlite3.Connection, extraction_id: int, names: Mapping[str, str], today: date, zone: tzinfo,
    now: float | None = None,
) -> str:  # fmt: skip
    """The message of a record's filing turn: the record, the words sent with it (#727) and all its current facts with
    their quotes; the open things its sender sees in the record's space (and the family's, whose bills a personal
    receipt may close), each with its items, their periods and reminders and its cancelled items; the loose items the
    sender sees, theirs and the family's (R2.4); the family's names."""
    row = conn.execute(
        "SELECT f.fresh, e.id, e.space_id, e.authenticated_subject, e.received_at, e.channel, "
        "(SELECT sender FROM mail_paper WHERE evidence_id = e.id) AS mailed_by, "
        "(SELECT accepted_at FROM mail_paper WHERE evidence_id = e.id) AS accepted, "
        "COALESCE(e.label, e.original_name, e.kind) AS name, e.kind FROM filing f "
        "JOIN evidence e ON e.id = f.evidence_id WHERE f.extraction_id = ?",
        (extraction_id,),
    ).fetchone()
    if row is None:
        return ""
    from .host.recent import one_line  # it reads DOCUMENTS from here

    sender, space = str(row["authenticated_subject"]), str(row["space_id"])
    since = (today - timedelta(days=_LINKED_DAYS)).isoformat()
    now = datetime.now(UTC).timestamp() if now is None else now
    away = held.hidden_from(conn, now, ())  # #1039: a filing writes for everybody
    name = one_line(row["name"], _NAME_CHARS) or row["kind"]
    who = names.get(sender, sender)
    came = f"sent by {who}"
    if row["channel"] == "mail":  # #986: a stranger's paper; only a sender the mail service vouches for is named
        came = f"came by mail from {row['mailed_by'] or 'a sender nobody vouches for'}, kept by {who}"
        came += ", who said that what is to be paid in it is theirs" if row["accepted"] is not None else ""
    lines = [
        f"Filing record {row['id']} ({name}), {came}, in the "
        f"{'family' if space == 'shared' else 'personal'} space; {'fresh' if row['fresh'] else 'silent'} filing. "
        f"Today is {today.isoformat()}.",
        "Sent with the words: " + ("; ".join(_words_sent(conn, row, names)) or "none"),
        "",
        "Its facts:",
    ]
    for fact in conn.execute(
        "SELECT key, field_kind, field_value, repeat, statement, quote FROM fact WHERE source_evidence_id = ? "
        f"AND superseded_by IS NULL AND status != 'hidden' AND {of_its_record()} "
        "AND key NOT IN (SELECT value FROM json_each(?)) ORDER BY id",
        (row["id"], away),
    ):
        repeat = f" every {fact['repeat']}" if fact["repeat"] else ""
        value = "" if fact["field_value"] is None else f" [{fact['field_kind']} {fact['field_value']}{repeat}]"
        lines.append(f"- fact:{fact['key']}{value} {fact['statement']} (quote: {fact['quote']})")
    spaces = (space,) if space == "shared" else (space, "shared")
    lines += ["", "Open things:"]
    shown = 0
    for matter in conn.execute(
        f"SELECT * FROM matter WHERE state = 'open' AND space_id IN ({', '.join('?' * len(spaces))}) ORDER BY id",
        spaces,
    ):
        shown += 1
        lines.append(f"- m{matter['id']} {matter['title']}" + (" (family)" if matter["space_id"] == "shared" else ""))
        linked_already = "SELECT 1 FROM matter_record WHERE matter_id = ? AND evidence_id = ?"
        if conn.execute(linked_already, (matter["id"], row["id"])).fetchone() is not None:
            lines.append("  this record is in it already")
        for item in conn.execute(
            f"SELECT * FROM item WHERE matter_id = ? AND {_SHOWN} ORDER BY on_date, id",
            (matter["id"], since),
        ):
            lines += _item_lines(conn, item, names, "  ", zone)
        for linked in conn.execute(
            "SELECT evidence_id FROM matter_record WHERE matter_id = ? AND evidence_id != ? AND added_at >= ? "
            "ORDER BY added_at DESC LIMIT ?",
            (matter["id"], row["id"], _now_of(today) - _LINKED_DAYS * 86400, _LINKED_RECORDS),
        ):
            facts = [
                str(fact[0])
                for fact in conn.execute(
                    "SELECT statement FROM fact WHERE source_evidence_id = ? AND superseded_by IS NULL "
                    f"AND status != 'hidden' AND {of_its_record()} "
                    "AND key NOT IN (SELECT value FROM json_each(?)) ORDER BY id LIMIT 5",
                    (linked[0], away),
                )
            ]
            if facts:
                lines.append(f"  record {linked[0]}: " + "; ".join(facts))
    if not shown:
        lines.append("- none")
    lines += ["", f"Loose items {names.get(sender, sender)} sees:"]
    loose = [
        item
        for item in conn.execute(
            f"SELECT * FROM item WHERE matter_id IS NULL AND {_SHOWN} "
            "AND space_id IN ('shared', ?) ORDER BY on_date, id",
            (since, f"personal:{sender}"),
        )
        if _visible(conn, sender, item)
    ]
    for item in loose:
        lines += _item_lines(conn, item, names, "", zone)
    if not loose:
        lines.append("- none")
    lines += _same_sum_lines(conn, str(row["id"]), sender, spaces, today, zone, away)
    lines += ["", "The family: " + ", ".join(names.values()) + "."]
    return "\n".join(lines)


def _same_sum_lines(
    conn: sqlite3.Connection, record: str, sender: str, spaces: tuple[str, ...], today: date, zone: tzinfo,
    away: str,
) -> list[str]:  # fmt: skip
    """The open periods whose bill has a sum of this record (#851), with what is known of that bill: the things above
    show five facts of a linked record, and its total may not be among them. Beside them, those of the same bills
    whose sum is not known, for the receipt may be theirs."""
    found = [
        one
        for one in payments.same_sum(conn, record)
        if one.row["space_id"] in spaces and _visible(conn, sender, one.row)
    ]
    if not found:
        return []
    named = "; ".join(f"p{one.row['period']} ({' and '.join(one.sums)}, by record {one.record})" for one in found)
    lines = ["", f"Open periods whose bill has a sum of this record: {named}"]
    until = max(today.isoformat(), *(str(one.row["due_on"]) for one in found))
    unknown = payments.no_sum(conn, {int(one.row["id"]) for one in found}, until)
    if unknown:
        lines.append(
            "  of the same bills, due by then with no sum known: " + ", ".join(f"p{r['period']}" for r in unknown)
        )
    paid = {
        int(
            row["period"]
        ): f"p{row['period']} ({known or 'no sum known'}) on {datetime.fromtimestamp(marked, zone).date()}"
        for one in found
        for row, known, marked in payments.paid_alike(conn, one)
        if row["space_id"] in spaces and _visible(conn, sender, row)
    }
    if paid:
        lines.append("  it may be the receipt of these too, marked paid already: " + ", ".join(paid.values()))
    for paper in dict.fromkeys(one.record for one in found):
        facts = conn.execute(
            "SELECT statement FROM fact WHERE source_evidence_id = ? AND superseded_by IS NULL AND status != 'hidden' "
            f"AND space_id IN (SELECT value FROM json_each(?)) AND {of_its_record()} "
            "AND key NOT IN (SELECT value FROM json_each(?)) ORDER BY id LIMIT ?",
            (paper, json.dumps(spaces), away, _BILL_FACTS),
        ).fetchall()
        if facts:
            lines.append(f"  record {paper}: " + "; ".join(str(fact[0]) for fact in facts))
    return lines


def _now_of(day: date) -> float:
    return datetime.combine(day, time(12), UTC).timestamp()
