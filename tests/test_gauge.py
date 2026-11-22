"""Tests for gauge re-measurement tickets and two-gauge comparisons."""

from __future__ import annotations

import sqlite3

import pytest

from app import gauge_math, service
from tests.conftest import register

# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def put_ticket(
    client,
    ticket_no,
    serial,
    measured_on,
    first_gauge,
    second_gauge,
    reading_diff,
    tolerance,
):
    response = client.put(
        f"/gauge-measurements/{ticket_no}",
        json={
            "ticket_no": ticket_no,
            "serial_number": serial,
            "measured_on": measured_on,
            "first_gauge": first_gauge,
            "second_gauge": second_gauge,
            "reading_diff": reading_diff,
            "tolerance": tolerance,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def check(client, **overrides):
    payload = {
        "batch": "B1",
        "start_date": "2024-01-01",
        "end_date": "2024-12-31",
        "first_gauge": "G1",
        "second_gauge": "G2",
        "max_abs_deviation": 10,
    }
    payload.update(overrides)
    return client.post("/gauge-checks", json=payload)


def ok_check(client, **overrides):
    response = check(client, **overrides)
    assert response.status_code == 201, response.text
    return response.json()


# --------------------------------------------------------------------------
# ticket ledger
# --------------------------------------------------------------------------


def test_ticket_can_be_registered_and_corrected_by_number(client):
    register(client, "S1", "B1", "2024-01-01")

    first = put_ticket(client, "T1", "S1", "2024-05-01", "G1", "G2", 10, 2)
    assert first == {
        "ticket_no": "T1",
        "serial_number": "S1",
        "measured_on": "2024-05-01",
        "first_gauge": "G1",
        "second_gauge": "G2",
        "reading_diff": 10,
        "tolerance": 2,
    }

    corrected = put_ticket(client, "T1", "S1", "2024-05-02", "G2", "G1", -10, 3)
    assert corrected["reading_diff"] == -10
    assert corrected["tolerance"] == 3
    assert corrected["measured_on"] == "2024-05-02"

    listed = client.get("/gauge-measurements").json()
    assert [ticket["ticket_no"] for ticket in listed] == ["T1"]


def test_ticket_post_returns_created_flag(client):
    register(client, "S1", "B1", "2024-01-01")
    body = {
        "ticket_no": "T1",
        "serial_number": "S1",
        "measured_on": "2024-05-01",
        "first_gauge": "G1",
        "second_gauge": "G2",
        "reading_diff": 10,
        "tolerance": 2,
    }
    assert client.post("/gauge-measurements", json=body).status_code == 201
    assert client.post("/gauge-measurements", json=body).status_code == 200


def test_ticket_rejects_same_gauge_negative_tolerance_and_bad_path(client):
    register(client, "S1", "B1", "2024-01-01")
    same = client.put(
        "/gauge-measurements/T1",
        json={
            "ticket_no": "T1",
            "serial_number": "S1",
            "measured_on": "2024-05-01",
            "first_gauge": "G1",
            "second_gauge": "G1",
            "reading_diff": 0,
            "tolerance": 1,
        },
    )
    assert same.status_code == 422

    negative = client.put(
        "/gauge-measurements/T1",
        json={
            "ticket_no": "T1",
            "serial_number": "S1",
            "measured_on": "2024-05-01",
            "first_gauge": "G1",
            "second_gauge": "G2",
            "reading_diff": 0,
            "tolerance": -1,
        },
    )
    assert negative.status_code == 422

    mismatch = client.put(
        "/gauge-measurements/T2",
        json={
            "ticket_no": "T1",
            "serial_number": "S1",
            "measured_on": "2024-05-01",
            "first_gauge": "G1",
            "second_gauge": "G2",
            "reading_diff": 0,
            "tolerance": 1,
        },
    )
    assert mismatch.status_code == 400


def test_ticket_may_precede_bearing_registration(client):
    put_ticket(client, "T1", "S1", "2024-05-01", "G1", "G2", 1, 0)
    assert ok_check(client)["status"] == "insufficient_evidence"

    register(client, "S1", "B1", "2024-01-01")
    result = ok_check(client)
    assert result["status"] == "mergeable"
    assert [ticket["ticket_no"] for ticket in result["tickets"]] == ["T1"]


def test_deleting_ticket_removes_evidence(client):
    register(client, "S1", "B1", "2024-01-01")
    put_ticket(client, "T1", "S1", "2024-05-01", "G1", "G2", 1, 0)
    assert client.delete("/gauge-measurements/T1").status_code == 204
    assert client.get("/gauge-measurements/T1").status_code == 404
    assert ok_check(client)["status"] == "insufficient_evidence"


# --------------------------------------------------------------------------
# eligibility
# --------------------------------------------------------------------------


def test_only_tickets_in_batch_and_closed_date_window_are_used(client):
    register(client, "S1", "B1", "2024-01-01")
    register(client, "S2", "B2", "2024-01-01")
    register(client, "S3", "B1", "2024-01-01")

    put_ticket(client, "IN-START", "S1", "2024-03-01", "G1", "G2", 5, 0)
    put_ticket(client, "IN-END", "S1", "2024-03-31", "G2", "G3", 7, 0)
    put_ticket(client, "BEFORE", "S1", "2024-02-28", "G1", "G2", 100, 0)
    put_ticket(client, "AFTER", "S1", "2024-04-01", "G1", "G2", 100, 0)
    put_ticket(client, "OTHER-BATCH", "S2", "2024-03-15", "G1", "G2", 100, 0)
    put_ticket(client, "SAME-BATCH-OTHER-SERIAL", "S3", "2024-03-15", "G2", "G3", 7, 0)

    result = ok_check(
        client,
        first_gauge="G1",
        second_gauge="G3",
        start_date="2024-03-01",
        end_date="2024-03-31",
        max_abs_deviation=100,
    )
    used = {ticket["ticket_no"] for ticket in result["tickets"]}
    assert used == {"IN-START", "IN-END", "SAME-BATCH-OTHER-SERIAL"}
    # G1..G2 is pinned at 5 and G2..G3 at 7, so G1..G3 is pinned at 12.
    assert (result["lower_bound"], result["upper_bound"]) == (12, 12)


def test_tickets_on_or_after_first_failure_are_excluded(client):
    register(client, "S1", "B1", "2024-01-01")
    register(client, "S2", "B1", "2024-01-01")
    client.put("/bearings/S1/failure", json={"first_failure_date": "2024-06-10"})

    put_ticket(client, "BEFORE", "S1", "2024-06-09", "G1", "G2", 4, 0)
    put_ticket(client, "ON", "S1", "2024-06-10", "G1", "G2", 100, 0)
    put_ticket(client, "AFTER", "S1", "2024-06-11", "G1", "G2", 100, 0)
    put_ticket(client, "NO-FAILURE", "S2", "2024-06-20", "G2", "G3", 6, 0)

    result = ok_check(
        client, first_gauge="G1", second_gauge="G3", max_abs_deviation=100
    )
    used = {ticket["ticket_no"] for ticket in result["tickets"]}
    assert used == {"BEFORE", "NO-FAILURE"}
    assert (result["lower_bound"], result["upper_bound"]) == (10, 10)


# --------------------------------------------------------------------------
# bounds and merge decision
# --------------------------------------------------------------------------


def test_bounds_propagate_through_a_chain(client):
    register(client, "S1", "B1", "2024-01-01")
    register(client, "S2", "B1", "2024-01-01")
    put_ticket(client, "T1", "S1", "2024-05-01", "G1", "G2", 10, 2)
    put_ticket(client, "T2", "S2", "2024-05-02", "G2", "G3", 5, 1)

    result = ok_check(
        client,
        first_gauge="G1",
        second_gauge="G3",
        max_abs_deviation=100,
    )
    assert result["gauges"] == ["G1", "G2", "G3"]
    assert (result["lower_bound"], result["upper_bound"]) == (12, 18)
    assert result["mergeable"] is True
    assert result["evidence_sufficient"] is True


def test_merge_requires_both_ends_within_the_allowance(client):
    register(client, "S1", "B1", "2024-01-01")
    put_ticket(client, "T1", "S1", "2024-05-01", "G1", "G2", 10, 2)

    within = ok_check(client, max_abs_deviation=12)
    assert (within["lower_bound"], within["upper_bound"]) == (8, 12)
    assert within["status"] == "mergeable"

    # Upper bound 12 exceeds +11, so the pair cannot be pooled even though
    # part of the interval is acceptable.
    outside = ok_check(client, max_abs_deviation=11)
    assert (outside["lower_bound"], outside["upper_bound"]) == (8, 12)
    assert outside["status"] == "not_mergeable"
    assert outside["mergeable"] is False

    # The lower end is checked too: -7 is below -6.
    negative = ok_check(
        client,
        first_gauge="G2",
        second_gauge="G1",
        max_abs_deviation=7,
    )
    assert (negative["lower_bound"], negative["upper_bound"]) == (-12, -8)
    assert negative["status"] == "not_mergeable"
    assert (
        ok_check(client, first_gauge="G2", second_gauge="G1", max_abs_deviation=12)[
            "status"
        ]
        == "mergeable"
    )


def test_tighter_ticket_shrinks_the_bound(client):
    register(client, "S1", "B1", "2024-01-01")
    register(client, "S2", "B1", "2024-01-01")
    put_ticket(client, "LOOSE", "S1", "2024-05-01", "G1", "G2", 10, 5)
    assert ok_check(client, max_abs_deviation=100)["upper_bound"] == 15

    # A second, tighter measurement on another bearing narrows the interval.
    put_ticket(client, "TIGHT", "S2", "2024-05-02", "G2", "G3", 0, 0)
    narrow = ok_check(client, first_gauge="G1", second_gauge="G3", max_abs_deviation=100)
    assert (narrow["lower_bound"], narrow["upper_bound"]) == (5, 15)

    put_ticket(client, "TIGHT", "S2", "2024-05-02", "G1", "G2", 10, 1)
    result = ok_check(client, max_abs_deviation=100)
    assert (result["lower_bound"], result["upper_bound"]) == (9, 11)
    # Both tickets belong to the connected group, so both are reported even
    # though only the tight one determines the bound.
    assert {ticket["ticket_no"] for ticket in result["tickets"]} == {
        "LOOSE",
        "TIGHT",
    }
    assert {ticket["reading_diff"] for ticket in result["tickets"]} == {10}


def test_whole_connected_group_is_used_not_only_the_direct_ticket(client):
    register(client, "S1", "B1", "2024-01-01")
    register(client, "S2", "B1", "2024-01-01")
    put_ticket(client, "DIRECT", "S1", "2024-05-01", "G1", "G2", 0, 5)
    put_ticket(client, "VIA", "S2", "2024-05-02", "G2", "G1", 4, 0)

    result = ok_check(
        client,
        first_gauge="G1",
        second_gauge="G2",
        max_abs_deviation=10,
    )
    used = {ticket["ticket_no"] for ticket in result["tickets"]}
    assert used == {"DIRECT", "VIA"}
    # The direct ticket alone leaves [-5, 5]; the reverse ticket pins the
    # difference to exactly -4, so the tightest bound is the single point.
    assert (result["lower_bound"], result["upper_bound"]) == (-4, -4)
    assert result["status"] == "mergeable"

    assert ok_check(client, max_abs_deviation=4)["status"] == "mergeable"
    assert ok_check(client, max_abs_deviation=3)["status"] == "not_mergeable"


def test_chain_bound_uses_the_whole_component(client):
    register(client, "S1", "B1", "2024-01-01")
    register(client, "S2", "B1", "2024-01-01")
    put_ticket(client, "T1", "S1", "2024-05-01", "G1", "G2", 10, 0)
    put_ticket(client, "T2", "S2", "2024-05-02", "G2", "G3", 5, 0)

    result = ok_check(
        client, first_gauge="G1", second_gauge="G3", max_abs_deviation=100
    )
    assert (result["lower_bound"], result["upper_bound"]) == (15, 15)
    assert set(result["gauges"]) == {"G1", "G2", "G3"}


# --------------------------------------------------------------------------
# disconnected evidence
# --------------------------------------------------------------------------


def test_disconnected_gauges_report_insufficient_evidence(client):
    register(client, "S1", "B1", "2024-01-01")
    register(client, "S2", "B1", "2024-01-01")
    put_ticket(client, "T1", "S1", "2024-05-01", "G1", "G2", 1, 0)
    put_ticket(client, "T2", "S2", "2024-05-02", "G3", "G4", 1, 0)

    result = ok_check(client, first_gauge="G1", second_gauge="G4")
    assert result["status"] == "insufficient_evidence"
    assert result["evidence_sufficient"] is False
    assert result["mergeable"] is None
    assert result["lower_bound"] is None
    assert result["upper_bound"] is None
    assert result["tickets"] == []


def test_no_tickets_at_all_is_insufficient_evidence(client):
    result = ok_check(client)
    assert result["status"] == "insufficient_evidence"


def test_tickets_outside_the_window_cannot_connect_the_gauges(client):
    register(client, "S1", "B1", "2024-01-01")
    register(client, "S2", "B1", "2024-01-01")
    put_ticket(client, "T1", "S1", "2023-05-01", "G1", "G2", 1, 0)
    put_ticket(client, "T2", "S2", "2023-05-02", "G2", "G3", 1, 0)

    result = ok_check(client, first_gauge="G1", second_gauge="G3")
    assert result["status"] == "insufficient_evidence"


# --------------------------------------------------------------------------
# conflicts
# --------------------------------------------------------------------------


def test_conflict_lists_the_cycle_gauges_and_tickets(client):
    register(client, "S1", "B1", "2024-01-01")
    register(client, "S2", "B1", "2024-01-01")
    register(client, "S3", "B1", "2024-01-01")
    put_ticket(client, "T1", "S1", "2024-05-01", "G1", "G2", 10, 1)
    put_ticket(client, "T2", "S2", "2024-05-02", "G2", "G3", 10, 1)
    put_ticket(client, "T3", "S3", "2024-05-03", "G3", "G1", 10, 1)

    result = ok_check(
        client, first_gauge="G1", second_gauge="G3", max_abs_deviation=100
    )
    assert result["status"] == "conflict"
    assert result["mergeable"] is None
    conflict = result["conflict"]
    assert conflict is not None
    assert conflict["gauges"][0] == conflict["gauges"][-1]
    assert len(conflict["gauges"]) == len(set(conflict["gauges"][:-1])) + 1
    assert set(conflict["tickets"]) == {"T1", "T2", "T3"}
    assert conflict["total_weight"] < 0
    for constraint in conflict["constraints"]:
        assert constraint["ticket_no"] in conflict["tickets"]
        assert constraint["from_gauge"] in conflict["gauges"]


def test_conflict_is_reported_even_when_bounds_would_have_been_tight(client):
    register(client, "S1", "B1", "2024-01-01")
    register(client, "S2", "B1", "2024-01-01")
    # Two tickets on the same ordered pair that cannot both hold.
    put_ticket(client, "T1", "S1", "2024-05-01", "G1", "G2", 5, 0)
    put_ticket(client, "T2", "S2", "2024-05-02", "G1", "G2", 8, 0)

    result = ok_check(client, max_abs_deviation=100)
    assert result["status"] == "conflict"
    assert set(result["conflict"]["tickets"]) == {"T1", "T2"}


def test_no_conflict_when_constraints_are_consistent(client):
    register(client, "S1", "B1", "2024-01-01")
    register(client, "S2", "B1", "2024-01-01")
    put_ticket(client, "T1", "S1", "2024-05-01", "G1", "G2", 10, 1)
    put_ticket(client, "T2", "S2", "2024-05-02", "G2", "G1", -11, 1)

    result = ok_check(client, max_abs_deviation=100)
    assert result["status"] in {"mergeable", "not_mergeable"}
    assert result["conflict"] is None


def test_conflict_in_another_component_does_not_block_a_clean_pair(client):
    register(client, "S1", "B1", "2024-01-01")
    register(client, "S2", "B1", "2024-01-01")
    register(client, "S3", "B1", "2024-01-01")
    register(client, "S4", "B1", "2024-01-01")
    put_ticket(client, "CLEAN", "S1", "2024-05-01", "G1", "G2", 5, 0)
    put_ticket(client, "BAD1", "S2", "2024-05-02", "G3", "G4", 5, 0)
    put_ticket(client, "BAD2", "S3", "2024-05-03", "G4", "G3", 5, 0)
    put_ticket(client, "BAD3", "S4", "2024-05-04", "G4", "G3", 5, 0)

    result = ok_check(client, max_abs_deviation=10)
    assert result["status"] == "mergeable"
    assert result["conflict"] is None
    assert {ticket["ticket_no"] for ticket in result["tickets"]} == {"CLEAN"}


# --------------------------------------------------------------------------
# snapshot and durability
# --------------------------------------------------------------------------


def test_saved_check_keeps_the_ticket_contents_it_used(client, db_path):
    register(client, "S1", "B1", "2024-01-01")
    put_ticket(client, "T1", "S1", "2024-05-01", "G1", "G2", 10, 2)

    saved = ok_check(client)
    check_id = saved["check_id"]

    # Correct and even delete the source ticket: the saved answer must not move.
    put_ticket(client, "T1", "S1", "2024-05-01", "G1", "G2", 90, 0)
    client.delete("/gauge-measurements/T1")

    replay = client.get(f"/gauge-checks/{check_id}")
    assert replay.status_code == 200
    assert replay.json() == saved
    assert replay.json()["tickets"][0]["reading_diff"] == 10
    assert replay.json()["tickets"][0]["tolerance"] == 2


def test_each_check_reuses_the_starting_snapshot(client, db_path, monkeypatch):
    register(client, "S1", "B1", "2024-01-01")
    put_ticket(client, "T1", "S1", "2024-05-01", "G1", "G2", 10, 0)

    original = service._eligible_tickets
    seen: list[int] = []

    def racing(conn, batch, start_date, end_date):
        tickets = original(conn, batch, start_date, end_date)
        if not seen:
            # Commit a new ticket through another connection while this check
            # is running; a fresh statement would see it, this snapshot must not.
            put_ticket(client, "T2", "S1", "2024-05-02", "G1", "G2", 999, 0)
        seen.append(1)
        return tickets

    monkeypatch.setattr(service, "_eligible_tickets", racing)
    result = ok_check(client, max_abs_deviation=1000)
    monkeypatch.setattr(service, "_eligible_tickets", original)

    assert {ticket["ticket_no"] for ticket in result["tickets"]} == {"T1"}
    assert result["upper_bound"] == 10


def test_failed_save_leaves_no_check_record(client, db_path, monkeypatch):
    from app import db as db_module

    register(client, "S1", "B1", "2024-01-01")
    put_ticket(client, "T1", "S1", "2024-05-01", "G1", "G2", 10, 0)

    class SaveFails(sqlite3.Connection):
        def execute(self, sql, params=(), *args, **kwargs):
            if sql.lstrip().upper().startswith("INSERT INTO GAUGE_CHECKS"):
                raise sqlite3.OperationalError("simulated disk failure")
            return super().execute(sql, params, *args, **kwargs)

    monkeypatch.setattr(db_module, "CONNECTION_FACTORY", SaveFails)
    response = None
    try:
        response = check(client)
    except sqlite3.OperationalError:
        # TestClient re-raises server exceptions by default; that is still a
        # failed save, and no record may be produced.
        pass
    finally:
        monkeypatch.setattr(db_module, "CONNECTION_FACTORY", None)
    if response is not None:
        assert response.status_code == 500

    conn = sqlite3.connect(db_path)
    count = conn.execute("SELECT COUNT(*) FROM gauge_checks").fetchone()[0]
    conn.close()
    assert count == 0


def test_unknown_check_id_is_404(client):
    assert client.get("/gauge-checks/nope").status_code == 404


def test_check_rejects_reversed_window_and_same_gauge(client):
    register(client, "S1", "B1", "2024-01-01")
    assert check(client, start_date="2024-05-01", end_date="2024-04-01").status_code == 422
    assert check(client, second_gauge="G1").status_code == 422


def test_check_id_is_also_available_under_api_prefixes(client):
    result = ok_check(client)
    check_id = result["check_id"]
    assert client.get(f"/api/gauge-checks/{check_id}").json()["check_id"] == check_id
    assert (
        client.get(f"/api/v1/gauge-checks/{check_id}").json()["check_id"] == check_id
    )


def test_writers_proceed_while_a_check_reads_and_do_not_leak_in(
    client, db_path, monkeypatch
):
    import threading
    from datetime import date

    register(client, "S1", "B1", "2024-01-01")
    put_ticket(client, "T1", "S1", "2024-05-01", "G1", "G2", 10, 0)

    original = service._eligible_tickets
    written = threading.Event()
    errors: list[BaseException] = []

    def writer():
        try:
            service.put_measurement(
                db_path,
                "T2",
                "S1",
                date(2024, 5, 2),
                "G1",
                "G2",
                999,
                0,
            )
            written.set()
        except BaseException as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    def observing(conn, batch, start_date, end_date):
        tickets = original(conn, batch, start_date, end_date)
        thread = threading.Thread(target=writer)
        thread.start()
        thread.join(timeout=5)
        # The writer must not be blocked by the check's read transaction.
        assert written.is_set()
        return tickets

    monkeypatch.setattr(service, "_eligible_tickets", observing)
    result = ok_check(client, max_abs_deviation=1000)
    monkeypatch.setattr(service, "_eligible_tickets", original)

    assert not errors
    assert {ticket["ticket_no"] for ticket in result["tickets"]} == {"T1"}
    assert result["upper_bound"] == 10

    # The next check sees the committed ticket.
    later = ok_check(client, max_abs_deviation=1000)
    assert {ticket["ticket_no"] for ticket in later["tickets"]} == {"T1", "T2"}


def test_later_failure_report_narrows_a_later_check_only(client):
    register(client, "S1", "B1", "2024-01-01")
    put_ticket(client, "T1", "S1", "2024-05-01", "G1", "G2", 10, 0)

    before = ok_check(client); assert before["status"] == "mergeable"

    client.put("/bearings/S1/failure", json={"first_failure_date": "2024-05-01"})
    after = ok_check(client)
    assert after["status"] == "insufficient_evidence"
    assert client.get(f"/gauge-checks/{before['check_id']}").json() == before


# --------------------------------------------------------------------------
# pure constraint arithmetic
# --------------------------------------------------------------------------


def _ticket(no, first, second, diff, tol):
    return gauge_math.Ticket(no, "S", "2024-01-01", first, second, diff, tol)


def test_parallel_tickets_keep_the_tightest_constraint():
    tickets = (_ticket("LOOSE", "A", "B", 0, 5), _ticket("TIGHT", "A", "B", 1, 1))
    result = gauge_math.evaluate_pair(tickets, "A", "B", 100)
    assert (result.lower_bound, result.upper_bound) == (0, 2)


def test_zero_tolerance_pins_the_difference():
    result = gauge_math.evaluate_pair((_ticket("T", "A", "B", 7, 0),), "A", "B", 7)
    assert (result.lower_bound, result.upper_bound) == (7, 7)
    assert result.mergeable is True
    assert gauge_math.evaluate_pair(
        (_ticket("T", "A", "B", 7, 0),), "A", "B", 6
    ).mergeable is False


def test_negative_reading_difference_is_supported():
    result = gauge_math.evaluate_pair((_ticket("T", "A", "B", -4, 3),), "A", "B", 7)
    assert (result.lower_bound, result.upper_bound) == (-7, -1)
    assert result.mergeable is True


def test_bound_is_integer_micrometres_without_rounding():
    result = gauge_math.evaluate_pair((_ticket("T", "A", "B", 1, 0),), "A", "B", 0)
    assert result.lower_bound == 1
    assert result.upper_bound == 1
    assert result.mergeable is False


def _naive_interval(tickets, first, second, limit=10):
    """Brute-force all fixed deviations in a small domain."""

    import itertools

    gauges = sorted({g for t in tickets for g in (t.first_gauge, t.second_gauge)})
    if first not in gauges or second not in gauges:
        return "insufficient"

    neighbours = {g: set() for g in gauges}
    for ticket in tickets:
        neighbours[ticket.first_gauge].add(ticket.second_gauge)
        neighbours[ticket.second_gauge].add(ticket.first_gauge)
    seen = {first}
    stack = [first]
    while stack:
        gauge = stack.pop()
        for neighbour in neighbours[gauge]:
            if neighbour not in seen:
                seen.add(neighbour)
                stack.append(neighbour)
    if second not in seen:
        return "insufficient"

    lower = upper = None
    for values in itertools.product(range(-limit, limit + 1), repeat=len(gauges)):
        deviations = dict(zip(gauges, values))
        if any(
            not (
                ticket.reading_diff - ticket.tolerance
                <= deviations[ticket.second_gauge] - deviations[ticket.first_gauge]
                <= ticket.reading_diff + ticket.tolerance
            )
            for ticket in tickets
        ):
            continue
        value = deviations[second] - deviations[first]
        lower = value if lower is None else min(lower, value)
        upper = value if upper is None else max(upper, value)
    return None if lower is None else (lower, upper)


def test_random_constraint_systems_match_brute_force():
    import random

    rng = random.Random(20261122)
    for _ in range(150):
        names = [f"G{i}" for i in range(rng.randint(2, 3))]
        tickets = tuple(
            _ticket(
                f"T{k}",
                *rng.sample(names, 2),
                rng.randint(-2, 2),
                rng.randint(0, 1),
            )
            for k in range(rng.randint(1, 4))
        )
        first, second = rng.sample(names, 2)
        expected = _naive_interval(tickets, first, second)
        result = gauge_math.evaluate_pair(tickets, first, second, 999)

        if expected == "insufficient":
            assert result.connected is False
            continue
        if expected is None:
            assert result.connected and not result.feasible
            assert result.conflict is not None
            assert result.conflict.total_weight < 0
            assert result.conflict.gauges[0] == result.conflict.gauges[-1]
            continue
        assert (result.lower_bound, result.upper_bound) == expected
