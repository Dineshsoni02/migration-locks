"""Times on the clock of a server whose clock can't be trusted."""

from collections.abc import Iterator

import pytest

from migration_locks.catalog import read_tables
from migration_locks.migration import rehearse
from migration_locks.observer import Observer
from migration_locks.report import Growth, Timing
from migration_locks.rows import Demands
from migration_locks.samples import prepare
from migration_locks.sandbox import Sandbox
from migration_locks.sqltext import split
from migration_locks.timing import compare, run_once

pytestmark = pytest.mark.docker


@pytest.fixture(scope="module")
def observer(sandbox: Sandbox) -> Iterator[Observer]:
    with Observer(sandbox) as observer:
        yield observer


def test_the_way_into_the_container_is_not_part_of_the_time(
    sandbox: Sandbox, observer: Observer
) -> None:
    """Messages that follow each other closely can be held back for 40 ms on their way."""
    times = []
    with sandbox.copy("template1") as database, sandbox.connect(database) as connection:
        connection.execute("CREATE TABLE a (b int)")
        for number in range(100):
            connection.execute(f"ALTER TABLE a ADD COLUMN c{number} int")
            began, ended = observer.last_statement(connection.info.backend_pid)
            times.append((ended - began) * 1000)
    assert sum(ms > 30 for ms in times) <= 2


def test_the_time_is_that_of_the_statement_and_not_of_what_the_driver_sends_after_it(
    sandbox: Sandbox, observer: Observer
) -> None:
    """psycopg can prepare a repeated BEGIN, and drops it again after the next ALTER TABLE."""
    with sandbox.copy("template1") as database, sandbox.connect(database) as connection:
        connection.execute("CREATE TABLE a AS SELECT n FROM generate_series(1, 50000) n")
        for number in range(8):
            connection.execute("BEGIN")
            connection.execute(f"ALTER TABLE a ALTER n TYPE {('bigint', 'int')[number % 2]}")
            began, ended = observer.last_statement(connection.info.backend_pid)
            connection.execute("COMMIT")
            assert ended - began > 0.002


def test_repeats_a_run_in_which_the_clock_was_set(
    observer: Observer, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = iter([10.0, 9.2, 20.0, 20.0])  # it goes back by 0.8 s during the first run
    monkeypatch.setattr(observer, "_now", lambda: next(clock))
    runs = []

    def run() -> int:
        with observer.watching_clock():
            runs.append("once more")
        return len(runs)

    assert observer.repeat_if_doubtful(run) == 2


@pytest.fixture(scope="module")
def measured(sandbox: Sandbox, observer: Observer) -> dict[str, Timing]:
    """Time different kinds of statements on tables of two sizes, without repetition."""
    sandbox.create("timing_empty")
    with sandbox.connect("timing_empty") as connection:
        connection.execute("CREATE TABLE a (id bigserial PRIMARY KEY, b int NOT NULL, c text)")
        [oid] = read_tables(connection)
    sizes = {"small": 2_000, "large": 20_000}
    script = split(
        """
        ALTER TABLE a ADD COLUMN d text NOT NULL DEFAULT 'x';
        ALTER TABLE a ADD CHECK (b IS NOT NULL);
        CREATE INDEX CONCURRENTLY ON a (b);
        UPDATE a SET c = 'y' WHERE id <= 10;
        UPDATE a SET c = 'y';
        TRUNCATE a;
        """
    )
    runs = {}
    for name, rows in sizes.items():
        prepare(sandbox, "timing_empty", f"timing_{name}", {oid: rows}, Demands())
        with sandbox.copy(f"timing_{name}") as copy, sandbox.connect(copy) as connection:
            migration, failure = rehearse(connection, script, False)
        assert failure is None
        runs[name] = run_once(observer, f"timing_{name}", migration)
    return {
        statement.text: compare(
            [runs["small"][n]], [runs["large"][n]], {oid: 2_000}, {oid: 20_000}, {oid: 10**9}
        )
        for n, statement in enumerate(script)
    }


def test_counts_the_rows_that_a_statement_reads_and_writes(measured: dict[str, Timing]) -> None:
    growing = {sql for sql, timing in measured.items() if timing.small_rows < timing.large_rows}
    assert growing == {
        "ALTER TABLE a ADD CHECK (b IS NOT NULL)",
        "CREATE INDEX CONCURRENTLY ON a (b)",
        "UPDATE a SET c = 'y'",
    }
    assert all(measured[sql].growth == Growth.GROWS for sql in growing)


def test_a_statement_for_a_few_rows_does_not_count_as_growing(measured: dict[str, Timing]) -> None:
    few = measured["UPDATE a SET c = 'y' WHERE id <= 10"]
    # 10 are read and 10 are written. The planner can read one more to find the smallest id.
    assert {few.small_rows, few.large_rows} <= {20, 21}
    assert few.expected_ms is None


def test_a_lock_that_lets_all_queries_through_is_not_measured(measured: dict[str, Timing]) -> None:
    assert measured["CREATE INDEX CONCURRENTLY ON a (b)"].lock_growth == {}
