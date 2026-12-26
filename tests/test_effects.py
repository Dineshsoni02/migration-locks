"""The conclusions, checked with made-up observations. No database is needed here."""

import pytest

from migration_locks.catalog import Relation, Table
from migration_locks.effects import (
    CHANGED_ROWS,
    Window,
    find_effects,
    find_lock_times,
    find_locks,
    find_new_files,
)
from migration_locks.observer import Seen
from migration_locks.report import Effect, Growth, Outcome
from migration_locks.timing import Run, compare
from migration_locks.traffic import Attempt, Probe

GAVE_UP = "55P03"
ORDERS, USERS = 1, 2
MIGRATION, READER, WRITER = 10, 11, 12


def table(oid: int, label: str) -> Table:
    return Table(oid, label, label, "table", None, None, None, (), (), (), (), (), ())


def relation(oid: int, label: str, file: int, size: int = 8192, kind: str = "table") -> Relation:
    return Relation(oid, label, kind, oid, file, size, valid=True)


TABLES = {ORDERS: table(ORDERS, "orders"), USERS: table(USERS, "users")}
RELATIONS = {ORDERS: relation(ORDERS, "orders", 100), USERS: relation(USERS, "users", 200)}


def attempt(action: str, oid: int, began: float, ended: float, error: str | None = None) -> Attempt:
    pid = READER if action == "SELECT" else WRITER
    return Attempt(Probe(action, oid, ""), pid, began, ended, error, "")


def wait(pid: int, relation: int | None, at: float) -> Seen:
    return Seen(pid, relation, "ACCESS SHARE", False, at, at + 0.05)


def effect(effects: tuple[Effect, ...], action: str, label: str) -> Effect:
    return next(e for e in effects if (e.action, e.table) == (action, label))


def test_a_query_that_still_waits_at_the_end_is_blocked_by_the_transaction() -> None:
    effects = find_effects(
        TABLES,
        RELATIONS,
        [
            attempt("SELECT", ORDERS, 0.9, 1.1, GAVE_UP),
            attempt("SELECT", ORDERS, 2.1, 2.2, GAVE_UP),
            attempt("SELECT", USERS, 2.2, 2.201),
        ],
        [wait(READER, ORDERS, 1.0), wait(READER, ORDERS, 2.1)],
        Window(1.0, 2.0, is_held=True),
    )
    assert effect(effects, "SELECT", "orders") == Effect(
        "orders", "SELECT", Outcome.WAITS, 1000, ""
    )
    assert effect(effects, "SELECT", "users").outcome == Outcome.PASSES
    assert effect(effects, "INSERT", "orders").outcome == Outcome.UNKNOWN


def test_a_short_wait_within_a_transaction_does_not_count() -> None:
    effects = find_effects(
        TABLES,
        RELATIONS,
        [attempt("UPDATE", ORDERS, 1.0, 1.1, GAVE_UP), attempt("UPDATE", ORDERS, 2.1, 2.101)],
        [wait(WRITER, ORDERS, 1.0)],
        Window(1.0, 2.0, is_held=True),
    )
    assert effect(effects, "UPDATE", "orders").outcome == Outcome.PASSES


def test_a_statement_that_runs_alone_blocks_if_queries_wait_most_of_the_time() -> None:
    attempts = [attempt("SELECT", ORDERS, 1.0 + n / 10, 1.1 + n / 10, GAVE_UP) for n in range(9)]
    waits = [wait(READER, ORDERS, a.began) for a in attempts]
    window = Window(1.0, 2.0, is_held=False)
    effects = find_effects(TABLES, RELATIONS, attempts, waits, window)
    found = effect(effects, "SELECT", "orders")
    assert found.outcome == Outcome.WAITS
    assert found.longest_ms == pytest.approx(900)


def test_a_wait_at_the_end_of_a_statement_that_runs_alone_is_brief() -> None:
    attempts = [attempt("SELECT", ORDERS, 1.0 + n / 100, 1.001 + n / 100) for n in range(95)]
    attempts.append(attempt("SELECT", ORDERS, 1.994, 2.01))
    effects = find_effects(
        TABLES,
        RELATIONS,
        attempts,
        [wait(READER, ORDERS, 1.995)],
        Window(1.0, 2.0, is_held=False),
    )
    found = effect(effects, "SELECT", "orders")
    assert found.outcome == Outcome.BRIEFLY
    assert found.longest_ms == pytest.approx(6)


def test_time_spent_waiting_for_another_table_is_left_out() -> None:
    """Both tables are locked all the time, but one session can only wait for one of them."""
    attempts = [
        attempt("SELECT", oid, 1.0 + n / 10, 1.1 + n / 10, GAVE_UP)
        for n, oid in enumerate([ORDERS, USERS] * 5)
    ]
    waits = [wait(READER, a.probe.table, a.began) for a in attempts]
    window = Window(1.0, 2.0, is_held=False)
    effects = find_effects(TABLES, RELATIONS, attempts, waits, window)
    assert effect(effects, "SELECT", "orders").outcome == Outcome.WAITS
    assert effect(effects, "SELECT", "users").outcome == Outcome.WAITS


@pytest.mark.parametrize(
    ("waits_for", "expected"), [(ORDERS, ""), (USERS, "users"), (None, CHANGED_ROWS)]
)
def test_says_what_a_query_waited_for(waits_for: int | None, expected: str) -> None:
    effects = find_effects(
        TABLES,
        RELATIONS,
        [attempt("INSERT", ORDERS, 2.0, 2.1, GAVE_UP)],
        [wait(WRITER, waits_for, 2.0)],
        Window(1.0, 2.0, is_held=True),
    )
    assert effect(effects, "INSERT", "orders").waits_for == expected


def held(relation: int, mode: str, first: float, last: float) -> Seen:
    return Seen(MIGRATION, relation, mode, True, first, last)


def test_a_conflicting_lock_counts_even_if_no_query_came_along() -> None:
    """Otherwise the result for a very short lock would depend on luck."""
    effects = find_effects(
        TABLES,
        RELATIONS,
        [attempt("SELECT", oid, 1.0, 1.001) for oid in TABLES],
        [held(ORDERS, "ACCESS EXCLUSIVE", 1.002, 1.003), held(USERS, "SHARE", 1.002, 1.003)],
        Window(1.0, 1.005, is_held=False),
    )
    found = {(e.table, e.action): (e.outcome, round(e.longest_ms)) for e in effects}
    assert found == {
        ("orders", "SELECT"): (Outcome.WOULD_WAIT, 1),
        ("orders", "INSERT"): (Outcome.WOULD_WAIT, 1),
        ("orders", "UPDATE"): (Outcome.WOULD_WAIT, 1),
        ("users", "SELECT"): (Outcome.PASSES, 0),  # reading goes on under a SHARE lock
        ("users", "INSERT"): (Outcome.WOULD_WAIT, 1),
        ("users", "UPDATE"): (Outcome.WOULD_WAIT, 1),
    }


def test_keeps_the_strongest_lock_and_a_weaker_one_that_was_held_longer() -> None:
    seen = [
        held(ORDERS, "SHARE UPDATE EXCLUSIVE", 1.0, 2.0),
        held(ORDERS, "ACCESS EXCLUSIVE", 1.99, 2.0),
        held(ORDERS, "ROW EXCLUSIVE", 1.5, 1.6),
        held(USERS, "ACCESS SHARE", 1.0, 2.0),
        held(USERS, "SHARE ROW EXCLUSIVE", 1.0, 2.0),
        held(99, "ACCESS EXCLUSIVE", 1.0, 2.0),  # created by the statement itself
    ]
    taken_by = {(lock.relation, lock.mode): 3 for lock in seen}
    locks = find_locks(seen, RELATIONS, taken_by, Window(1.0, 2.0, is_held=True))
    assert [(lock.relation, lock.mode, round(lock.held_ms)) for lock in locks] == [
        ("orders", "ACCESS EXCLUSIVE", 10),
        ("users", "SHARE ROW EXCLUSIVE", 1000),
        ("orders", "SHARE UPDATE EXCLUSIVE", 1000),
    ]


def test_tells_a_rewrite_from_a_new_name_and_from_truncate() -> None:
    before = {
        1: relation(1, "orders", 100),
        2: relation(2, "orders_pkey", 101, kind="index"),
        3: relation(3, "renamed_soon", 102),
        4: relation(4, "emptied", 103),
    }
    after = {
        1: relation(1, "orders", 200),
        5: relation(5, "orders_pkey", 201, kind="index"),  # replaced by one of the same name
        3: relation(3, "renamed", 102),
        4: relation(4, "emptied", 203, size=0),
        6: relation(6, "new_table", 204),
    }
    assert find_new_files(before, after) == (("orders", "orders_pkey"), ("emptied",))


SMALL_ROWS, LARGE_ROWS, REAL_ROWS = {ORDERS: 10_000}, {ORDERS: 100_000}, {ORDERS: 10_000_000}


def runs(times: list[float], rows: int) -> list[Run]:
    return [Run(ms, {ORDERS: rows}) for ms in times]


def test_counted_rows_decide_even_if_the_time_says_nothing() -> None:
    timing = compare(
        runs([5, 4, 90, 5, 4], 10_000),
        runs([6, 5, 5, 60, 5], 100_000),
        SMALL_ROWS,
        LARGE_ROWS,
        REAL_ROWS,
    )
    assert timing.growth == Growth.GROWS


def test_estimates_the_time_for_the_real_table_from_the_time_per_row() -> None:
    timing = compare(
        runs([10] * 5, 10_000), runs([55] * 5, 100_000), SMALL_ROWS, LARGE_ROWS, REAL_ROWS
    )
    assert timing.expected_ms == pytest.approx(5 + 10_000_000 * 0.0005)


@pytest.mark.parametrize(
    ("small", "large", "growth"),
    [
        ([1.0, 1.1, 40.0, 1.0, 1.2], [1.1, 1.0, 1.3, 1.2, 1.1], Growth.CONSTANT),
        ([5, 5, 6, 5, 5], [50, 48, 51, 90, 49], Growth.GROWS),
        ([5, 5, 60, 5, 5], [50, 48, 51, 4, 49], Growth.UNCLEAR),
    ],
)
def test_time_decides_only_if_no_rows_were_counted(
    small: list[float], large: list[float], growth: Growth
) -> None:
    timing = compare(runs(small, 0), runs(large, 0), SMALL_ROWS, LARGE_ROWS, REAL_ROWS)
    assert timing.growth == growth
    assert timing.expected_ms is None


def test_measures_only_locks_that_block_reading_or_writing() -> None:
    times = find_lock_times(
        [
            Seen(MIGRATION, ORDERS, "SHARE UPDATE EXCLUSIVE", True, 1.0, 2.0),
            Seen(MIGRATION, ORDERS, "SHARE", True, 1.0, 1.25),
            Seen(MIGRATION, ORDERS, "ACCESS EXCLUSIVE", True, 1.5, 3.0),  # half of it afterwards
            Seen(MIGRATION, USERS, "ACCESS EXCLUSIVE", False, 1.0, 2.0),  # only waits for it
            Seen(MIGRATION, 99, "ACCESS EXCLUSIVE", True, 1.0, 2.0),  # created by the statement
            Seen(MIGRATION, None, "EXCLUSIVE", True, 1.0, 2.0),
        ],
        RELATIONS,
        Window(1.0, 2.0, is_held=False),
    )
    assert times == {"orders": pytest.approx(500)}


def test_a_lock_grows_if_the_runs_on_the_larger_tables_held_it_longer() -> None:
    small = [Run(50, {}, {"orders": ms, "users": 2.0}) for ms in (4, 5, 6, 5, 4)]
    large = [Run(90, {}, {"orders": ms, "users": 2.1}) for ms in (40, 50, 60, 50, 40)]
    timing = compare(small, large, {ORDERS: 10}, {ORDERS: 100}, {ORDERS: 1000})
    assert timing.lock_growth == {"orders": Growth.GROWS, "users": Growth.CONSTANT}
