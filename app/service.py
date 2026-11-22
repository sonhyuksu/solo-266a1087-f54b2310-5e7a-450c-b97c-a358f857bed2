"""Domain operations for the bearing exposure ledger."""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Sequence

from . import gauge_math, stats
from .db import snapshot_reader, transaction


class ServiceError(Exception):
    """Base class for errors that map onto HTTP responses."""

    status_code = 400

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class NotFound(ServiceError):
    status_code = 404


class Conflict(ServiceError):
    status_code = 409


class InvalidRequest(ServiceError):
    status_code = 400


@dataclass(frozen=True)
class BearingRecord:
    serial_number: str
    batch: str
    first_install_date: date
    first_failure_date: date | None
    intervals: tuple[tuple[str, date, date], ...]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _as_date(value: str) -> date:
    return date.fromisoformat(value)


def _load_bearing(conn: sqlite3.Connection, serial_number: str) -> sqlite3.Row:
    row = conn.execute(
        """
        SELECT serial_number, batch, first_install_date, first_failure_date
        FROM bearings
        WHERE serial_number = ?
        """,
        (serial_number,),
    ).fetchone()
    if row is None:
        raise NotFound(f"bearing {serial_number!r} not found")
    return row


def get_bearing(conn: sqlite3.Connection, serial_number: str) -> BearingRecord:
    row = _load_bearing(conn, serial_number)
    interval_rows = conn.execute(
        """
        SELECT record_id, start_date, end_date
        FROM operation_intervals
        WHERE serial_number = ?
        ORDER BY start_date, end_date, record_id
        """,
        (serial_number,),
    ).fetchall()
    return BearingRecord(
        serial_number=row["serial_number"],
        batch=row["batch"],
        first_install_date=_as_date(row["first_install_date"]),
        first_failure_date=_as_date(row["first_failure_date"])
        if row["first_failure_date"]
        else None,
        intervals=tuple(
            (interval["record_id"], _as_date(interval["start_date"]), _as_date(interval["end_date"]))
            for interval in interval_rows
        ),
    )


def _contribution(record: BearingRecord) -> stats.Contribution:
    return stats.bearing_contribution(
        record.first_install_date,
        record.first_failure_date,
        [(start, end) for _, start, end in record.intervals],
    )


def list_bearings(conn: sqlite3.Connection) -> list[BearingRecord]:
    serials = [
        row[0]
        for row in conn.execute(
            "SELECT serial_number FROM bearings ORDER BY serial_number"
        ).fetchall()
    ]
    return [get_bearing(conn, serial) for serial in serials]


def register_bearing(
    db_path: str,
    serial_number: str,
    batch: str,
    first_install_date: date,
    first_failure_date: date | None = None,
) -> tuple[BearingRecord, bool]:
    """Register a bearing, or confirm an identical existing registration.

    Batch and first installation date are immutable once registered, because
    changing them would silently reshape every historical age.  A first failure
    date may be supplied up front; on a repeat registration it is applied (or
    corrected) only when it differs.  The returned flag is True when a new
    bearing was created.
    """

    serial_number = serial_number.strip()
    batch = batch.strip()
    if not serial_number:
        raise InvalidRequest("serial_number must not be empty")
    if not batch:
        raise InvalidRequest("batch must not be empty")
    if first_failure_date is not None and first_failure_date < first_install_date:
        raise InvalidRequest("first_failure_date must not precede first_install_date")

    with transaction(db_path) as conn:
        existing = conn.execute(
            """
            SELECT serial_number, batch, first_install_date, first_failure_date
            FROM bearings
            WHERE serial_number = ?
            """,
            (serial_number,),
        ).fetchone()
        if existing is not None:
            if (
                existing["batch"] != batch
                or existing["first_install_date"] != first_install_date.isoformat()
            ):
                raise Conflict(
                    f"bearing {serial_number!r} already registered with a different "
                    "batch or first installation date"
                )
            record = get_bearing(conn, serial_number)
            if (
                first_failure_date is not None
                and first_failure_date != record.first_failure_date
            ):
                record = _apply_failure_date(conn, record, first_failure_date)
            return record, False

        now = _now()
        conn.execute(
            """
            INSERT INTO bearings
                (serial_number, batch, first_install_date, first_failure_date,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                serial_number,
                batch,
                first_install_date.isoformat(),
                first_failure_date.isoformat() if first_failure_date else None,
                now,
                now,
            ),
        )
        record = get_bearing(conn, serial_number)
        if record.first_failure_date is not None:
            stats.apply_contribution_delta(
                conn,
                record.batch,
                added=_contribution(record),
                removed=None,
            )
        return record, True


def _apply_failure_date(
    conn: sqlite3.Connection,
    old_record: BearingRecord,
    first_failure_date: date | None,
) -> BearingRecord:
    """Write a new first failure date and fold the difference into statistics."""

    install_date = old_record.first_install_date
    if first_failure_date is not None and first_failure_date < install_date:
        raise InvalidRequest("first_failure_date must not precede first_install_date")
    if first_failure_date == old_record.first_failure_date:
        return old_record

    conn.execute(
        """
        UPDATE bearings
        SET first_failure_date = ?, updated_at = ?
        WHERE serial_number = ?
        """,
        (
            first_failure_date.isoformat() if first_failure_date else None,
            _now(),
            old_record.serial_number,
        ),
    )

    new_record = BearingRecord(
        serial_number=old_record.serial_number,
        batch=old_record.batch,
        first_install_date=old_record.first_install_date,
        first_failure_date=first_failure_date,
        intervals=old_record.intervals,
    )
    stats.apply_contribution_delta(
        conn,
        old_record.batch,
        added=_contribution(new_record),
        removed=_contribution(old_record),
    )
    return new_record


def set_first_failure_date(
    db_path: str,
    serial_number: str,
    first_failure_date: date | None,
) -> BearingRecord:
    """Report, correct, or clear a bearing's first failure date."""

    with transaction(db_path) as conn:
        old_record = get_bearing(conn, serial_number)
        _apply_failure_date(conn, old_record, first_failure_date)
        return get_bearing(conn, serial_number)


def put_operation_interval(
    db_path: str,
    serial_number: str,
    record_id: str,
    start_date: date,
    end_date: date,
) -> tuple[BearingRecord, bool]:
    """Register or correct one operation record (upsert by record id)."""

    record_id = record_id.strip()
    if not record_id:
        raise InvalidRequest("record_id must not be empty")
    if end_date < start_date:
        raise InvalidRequest("end_date must not precede start_date")

    with transaction(db_path) as conn:
        old_record = get_bearing(conn, serial_number)

        owner = conn.execute(
            """
            SELECT 1 FROM operation_intervals
            WHERE serial_number = ? AND record_id = ?
            """,
            (serial_number, record_id),
        ).fetchone()

        is_new = owner is None
        now = _now()
        if is_new:
            conn.execute(
                """
                INSERT INTO operation_intervals
                    (serial_number, record_id, start_date, end_date,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    serial_number,
                    record_id,
                    start_date.isoformat(),
                    end_date.isoformat(),
                    now,
                    now,
                ),
            )
        else:
            conn.execute(
                """
                UPDATE operation_intervals
                SET start_date = ?, end_date = ?, updated_at = ?
                WHERE serial_number = ? AND record_id = ?
                """,
                (
                    start_date.isoformat(),
                    end_date.isoformat(),
                    now,
                    serial_number,
                    record_id,
                ),
            )

        conn.execute(
            "UPDATE bearings SET updated_at = ? WHERE serial_number = ?",
            (now, serial_number),
        )

        new_intervals = list(old_record.intervals)
        if is_new:
            new_intervals.append((record_id, start_date, end_date))
        else:
            new_intervals = [
                (rid, start_date, end_date) if rid == record_id else (rid, start, end)
                for rid, start, end in old_record.intervals
            ]

        new_record = BearingRecord(
            serial_number=old_record.serial_number,
            batch=old_record.batch,
            first_install_date=old_record.first_install_date,
            first_failure_date=old_record.first_failure_date,
            intervals=tuple(sorted(new_intervals, key=lambda item: (item[1], item[2], item[0]))),
        )
        stats.apply_contribution_delta(
            conn,
            old_record.batch,
            added=_contribution(new_record),
            removed=_contribution(old_record),
        )
        return get_bearing(conn, serial_number), is_new


def delete_operation_interval(
    db_path: str,
    serial_number: str,
    record_id: str,
) -> BearingRecord:
    with transaction(db_path) as conn:
        old_record = get_bearing(conn, serial_number)
        if not any(rid == record_id for rid, _, _ in old_record.intervals):
            raise NotFound(
                f"operation record {record_id!r} not found for bearing {serial_number!r}"
            )

        conn.execute(
            """
            DELETE FROM operation_intervals
            WHERE serial_number = ? AND record_id = ?
            """,
            (serial_number, record_id),
        )
        conn.execute(
            "UPDATE bearings SET updated_at = ? WHERE serial_number = ?",
            (_now(), serial_number),
        )

        new_record = BearingRecord(
            serial_number=old_record.serial_number,
            batch=old_record.batch,
            first_install_date=old_record.first_install_date,
            first_failure_date=old_record.first_failure_date,
            intervals=tuple(item for item in old_record.intervals if item[0] != record_id),
        )
        stats.apply_contribution_delta(
            conn,
            old_record.batch,
            added=_contribution(new_record),
            removed=_contribution(old_record),
        )
        return get_bearing(conn, serial_number)


def query_batch_stats(
    conn: sqlite3.Connection,
    batch: str,
    age_start: int,
    age_end: int,
) -> tuple[int, int]:
    return stats.query_exposure(conn, batch, age_start, age_end)


def query_batch_series(
    conn: sqlite3.Connection,
    batch: str,
    age_start: int,
    age_end: int,
) -> list[tuple[int, int, int]]:
    return stats.query_exposure_series(conn, batch, age_start, age_end)


def rebuild_statistics(db_path: str) -> None:
    with transaction(db_path) as conn:
        stats.rebuild_all(conn)


def list_batches(conn: sqlite3.Connection) -> Sequence[str]:
    return [
        row[0]
        for row in conn.execute("SELECT DISTINCT batch FROM bearings ORDER BY batch").fetchall()
    ]


# --------------------------------------------------------------------------
# Gauge re-measurement tickets
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class MeasurementRecord:
    ticket_no: str
    serial_number: str
    measured_on: date
    first_gauge: str
    second_gauge: str
    reading_diff: int
    tolerance: int


def _measurement_out(row: sqlite3.Row) -> MeasurementRecord:
    return MeasurementRecord(
        ticket_no=row["ticket_no"],
        serial_number=row["serial_number"],
        measured_on=_as_date(row["measured_on"]),
        first_gauge=row["first_gauge"],
        second_gauge=row["second_gauge"],
        reading_diff=int(row["reading_diff"]),
        tolerance=int(row["tolerance"]),
    )


def get_measurement(conn: sqlite3.Connection, ticket_no: str) -> MeasurementRecord:
    row = conn.execute(
        """
        SELECT ticket_no, serial_number, measured_on, first_gauge, second_gauge,
               reading_diff, tolerance
        FROM gauge_measurements
        WHERE ticket_no = ?
        """,
        (ticket_no,),
    ).fetchone()
    if row is None:
        raise NotFound(f"re-measurement ticket {ticket_no!r} not found")
    return _measurement_out(row)


def list_measurements(
    conn: sqlite3.Connection, serial_number: str | None = None
) -> list[MeasurementRecord]:
    if serial_number is None:
        rows = conn.execute(
            """
            SELECT ticket_no, serial_number, measured_on, first_gauge, second_gauge,
                   reading_diff, tolerance
            FROM gauge_measurements
            ORDER BY measured_on, ticket_no
            """
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT ticket_no, serial_number, measured_on, first_gauge, second_gauge,
                   reading_diff, tolerance
            FROM gauge_measurements
            WHERE serial_number = ?
            ORDER BY measured_on, ticket_no
            """,
            (serial_number,),
        ).fetchall()
    return [_measurement_out(row) for row in rows]


def put_measurement(
    db_path: str,
    ticket_no: str,
    serial_number: str,
    measured_on: date,
    first_gauge: str,
    second_gauge: str,
    reading_diff: int,
    tolerance: int,
) -> tuple[MeasurementRecord, bool]:
    """Register or correct one re-measurement ticket (upsert by ticket number).

    ``created`` is True when the ticket number was new.  The serial number does
    not have to be registered yet: the ticket is stored but only becomes usable
    for a comparison when that bearing is later added to the ledger, because
    eligibility depends on its batch and first failure date.
    """

    ticket_no = ticket_no.strip()
    serial_number = serial_number.strip()
    first_gauge = first_gauge.strip()
    second_gauge = second_gauge.strip()
    if not ticket_no:
        raise InvalidRequest("ticket_no must not be empty")
    if not serial_number:
        raise InvalidRequest("serial_number must not be empty")
    if not first_gauge or not second_gauge:
        raise InvalidRequest("both gauge numbers must not be empty")
    if first_gauge == second_gauge:
        raise InvalidRequest("the two gauges must be different")
    if tolerance < 0:
        raise InvalidRequest("tolerance must not be negative")

    with transaction(db_path) as conn:
        existing = conn.execute(
            "SELECT 1 FROM gauge_measurements WHERE ticket_no = ?", (ticket_no,)
        ).fetchone()
        now = _now()
        if existing is None:
            conn.execute(
                """
                INSERT INTO gauge_measurements
                    (ticket_no, serial_number, measured_on, first_gauge,
                     second_gauge, reading_diff, tolerance, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ticket_no,
                    serial_number,
                    measured_on.isoformat(),
                    first_gauge,
                    second_gauge,
                    reading_diff,
                    tolerance,
                    now,
                    now,
                ),
            )
        else:
            conn.execute(
                """
                UPDATE gauge_measurements
                SET serial_number = ?, measured_on = ?, first_gauge = ?,
                    second_gauge = ?, reading_diff = ?, tolerance = ?, updated_at = ?
                WHERE ticket_no = ?
                """,
                (
                    serial_number,
                    measured_on.isoformat(),
                    first_gauge,
                    second_gauge,
                    reading_diff,
                    tolerance,
                    now,
                    ticket_no,
                ),
            )
        return get_measurement(conn, ticket_no), existing is None


def delete_measurement(db_path: str, ticket_no: str) -> None:
    with transaction(db_path) as conn:
        cursor = conn.execute(
            "DELETE FROM gauge_measurements WHERE ticket_no = ?", (ticket_no,)
        )
        if cursor.rowcount == 0:
            raise NotFound(f"re-measurement ticket {ticket_no!r} not found")


# --------------------------------------------------------------------------
# Gauge comparisons
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class GaugeCheckResult:
    check_id: str
    batch: str
    start_date: date
    end_date: date
    first_gauge: str
    second_gauge: str
    max_abs_deviation: int
    status: str
    mergeable: bool | None
    lower_bound: int | None
    upper_bound: int | None
    gauges: tuple[str, ...]
    tickets: tuple[gauge_math.Ticket, ...]
    conflict: gauge_math.Conflict | None


def _eligible_tickets(
    conn: sqlite3.Connection,
    batch: str,
    start_date: date,
    end_date: date,
) -> tuple[gauge_math.Ticket, ...]:
    """Usable tickets: in-batch, in the closed date range, before first failure.

    A bearing with no reported first failure is always eligible on this count.
    The ticket date is compared against the failure date in ISO form, so the
    failure day itself is already excluded (only strictly earlier tickets are
    used).
    """

    rows = conn.execute(
        """
        SELECT m.ticket_no, m.serial_number, m.measured_on, m.first_gauge,
               m.second_gauge, m.reading_diff, m.tolerance
        FROM gauge_measurements AS m
        JOIN bearings AS b ON b.serial_number = m.serial_number
        WHERE b.batch = ?
          AND m.measured_on >= ?
          AND m.measured_on <= ?
          AND (b.first_failure_date IS NULL OR m.measured_on < b.first_failure_date)
        ORDER BY m.measured_on, m.ticket_no
        """,
        (batch, start_date.isoformat(), end_date.isoformat()),
    ).fetchall()
    return tuple(
        gauge_math.Ticket(
            ticket_no=row["ticket_no"],
            serial_number=row["serial_number"],
            measured_on=row["measured_on"],
            first_gauge=row["first_gauge"],
            second_gauge=row["second_gauge"],
            reading_diff=int(row["reading_diff"]),
            tolerance=int(row["tolerance"]),
        )
        for row in rows
    )


def _ticket_payload(ticket: gauge_math.Ticket) -> dict[str, object]:
    return {
        "ticket_no": ticket.ticket_no,
        "serial_number": ticket.serial_number,
        "measured_on": ticket.measured_on,
        "first_gauge": ticket.first_gauge,
        "second_gauge": ticket.second_gauge,
        "reading_diff": ticket.reading_diff,
        "tolerance": ticket.tolerance,
    }


def _result_payload(result: GaugeCheckResult) -> dict[str, object]:
    conflict: dict[str, object] | None = None
    if result.conflict is not None:
        conflict = {
            "gauges": list(result.conflict.gauges),
            "tickets": list(result.conflict.tickets),
            "constraints": [
                {
                    "from_gauge": edge.source,
                    "to_gauge": edge.target,
                    "ticket_no": edge.ticket_no,
                    "weight": edge.weight,
                }
                for edge in result.conflict.edges
            ],
            "total_weight": result.conflict.total_weight,
        }

    messages = {
        "insufficient_evidence": (
            "the two gauges are not linked by any usable re-measurement ticket"
        ),
        "conflict": "the re-measurement tickets are mutually inconsistent",
        "mergeable": (
            "the second-minus-first gauge deviation is bounded within the "
            "allowed absolute deviation"
        ),
        "not_mergeable": (
            "the second-minus-first gauge deviation is not entirely within the "
            "allowed absolute deviation"
        ),
    }

    payload: dict[str, object] = {
        "check_id": result.check_id,
        "batch": result.batch,
        "start_date": result.start_date.isoformat(),
        "end_date": result.end_date.isoformat(),
        "first_gauge": result.first_gauge,
        "second_gauge": result.second_gauge,
        "max_abs_deviation": result.max_abs_deviation,
        "status": result.status,
        "evidence_sufficient": result.status != "insufficient_evidence",
        "message": messages[result.status],
        "mergeable": result.mergeable,
        "can_merge": result.mergeable,
        "lower_bound": result.lower_bound,
        "upper_bound": result.upper_bound,
        "min_diff": result.lower_bound,
        "max_diff": result.upper_bound,
        "gauges": list(result.gauges),
        "tickets": [_ticket_payload(ticket) for ticket in result.tickets],
        "conflict": conflict,
    }
    return payload


def _check_from_row(row: sqlite3.Row) -> GaugeCheckResult:
    details = json.loads(row["result_json"])
    conflict = None
    raw_conflict = details.get("conflict")
    if raw_conflict is not None:
        conflict = gauge_math.Conflict(
            gauges=tuple(raw_conflict["gauges"]),
            tickets=tuple(raw_conflict["tickets"]),
            edges=tuple(
                gauge_math.Edge(
                    source=constraint["from_gauge"],
                    target=constraint["to_gauge"],
                    weight=constraint["weight"],
                    ticket_no=constraint["ticket_no"],
                )
                for constraint in raw_conflict["constraints"]
            ),
            total_weight=int(raw_conflict["total_weight"]),
        )
    return GaugeCheckResult(
        check_id=row["check_id"],
        batch=row["batch"],
        start_date=_as_date(row["start_date"]),
        end_date=_as_date(row["end_date"]),
        first_gauge=row["first_gauge"],
        second_gauge=row["second_gauge"],
        max_abs_deviation=int(row["max_abs_deviation"]),
        status=row["status"],
        mergeable=None if row["mergeable"] is None else bool(row["mergeable"]),
        lower_bound=None if row["lower_bound"] is None else int(row["lower_bound"]),
        upper_bound=None if row["upper_bound"] is None else int(row["upper_bound"]),
        gauges=tuple(details.get("gauges", [])),
        tickets=tuple(
            gauge_math.Ticket(**ticket) for ticket in json.loads(row["tickets_json"])
        ),
        conflict=conflict,
    )


def get_gauge_check(conn: sqlite3.Connection, check_id: str) -> GaugeCheckResult:
    row = conn.execute(
        """
        SELECT check_id, batch, start_date, end_date, first_gauge, second_gauge,
               max_abs_deviation, status, mergeable, lower_bound, upper_bound,
               result_json, tickets_json
        FROM gauge_checks
        WHERE check_id = ?
        """,
        (check_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"gauge check {check_id!r} not found")
    return _check_from_row(row)


def run_gauge_check(
    db_path: str,
    batch: str,
    start_date: date,
    end_date: date,
    first_gauge: str,
    second_gauge: str,
    max_abs_deviation: int,
) -> GaugeCheckResult:
    """Evaluate whether two gauges may be pooled over one batch and window.

    The eligible tickets are read from one consistent committed snapshot, so
    tickets recorded or corrected while the check runs cannot leak into this
    answer.  The complete result (including the contents of every ticket used)
    is then written in the same transaction that creates the check row: if that
    save fails, no check record survives.
    """

    batch = batch.strip()
    first_gauge = first_gauge.strip()
    second_gauge = second_gauge.strip()
    if not batch:
        raise InvalidRequest("batch must not be empty")
    if not first_gauge or not second_gauge:
        raise InvalidRequest("both gauge numbers must not be empty")
    if first_gauge == second_gauge:
        raise InvalidRequest("the two gauges must be different")
    if end_date < start_date:
        raise InvalidRequest("end_date must not precede start_date")
    if max_abs_deviation < 0:
        raise InvalidRequest("max_abs_deviation must not be negative")

    check_id = uuid.uuid4().hex
    with snapshot_reader(db_path) as conn:
        tickets = _eligible_tickets(conn, batch, start_date, end_date)

    evaluation = gauge_math.evaluate_pair(
        tickets, first_gauge, second_gauge, max_abs_deviation
    )
    if not evaluation.connected:
        status = "insufficient_evidence"
    elif not evaluation.feasible:
        status = "conflict"
    else:
        status = "mergeable" if evaluation.mergeable else "not_mergeable"

    used_tickets = tuple(
        ticket for ticket in tickets if ticket.ticket_no in set(evaluation.tickets)
    )
    result = GaugeCheckResult(
        check_id=check_id,
        batch=batch,
        start_date=start_date,
        end_date=end_date,
        first_gauge=first_gauge,
        second_gauge=second_gauge,
        max_abs_deviation=max_abs_deviation,
        status=status,
        mergeable=evaluation.mergeable,
        lower_bound=evaluation.lower_bound,
        upper_bound=evaluation.upper_bound,
        gauges=evaluation.gauges,
        tickets=used_tickets,
        conflict=evaluation.conflict,
    )
    payload = _result_payload(result)

    with transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO gauge_checks
                (check_id, batch, start_date, end_date, first_gauge, second_gauge,
                 max_abs_deviation, status, mergeable, lower_bound, upper_bound,
                 result_json, tickets_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                check_id,
                batch,
                start_date.isoformat(),
                end_date.isoformat(),
                first_gauge,
                second_gauge,
                max_abs_deviation,
                status,
                None if result.mergeable is None else int(result.mergeable),
                result.lower_bound,
                result.upper_bound,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                json.dumps(
                    [_ticket_payload(ticket) for ticket in used_tickets],
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                _now(),
            ),
        )
    return result


def gauge_check_payload(result: GaugeCheckResult) -> dict[str, object]:
    """Public representation of a saved check, reconstructed from its snapshot."""

    return _result_payload(result)

