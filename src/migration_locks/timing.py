"""Measures whether a statement takes longer when the tables have more rows.

Counting comes before timing: Postgres counts the rows that a statement reads and writes,
and that number has no noise. The time only decides when nothing was counted, and only if
the runs are clearly apart.
"""

from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from statistics import median

from migration_locks.catalog import read_relations
from migration_locks.counters import start_counting, touched_rows
from migration_locks.effects import Window, find_lock_times
from migration_locks.migration import LIMITS, Migration, MigrationSession
from migration_locks.observer import Observer, Watch
from migration_locks.report import Growth, Timing

ROUNDS = 5

_NOTICEABLE_SHARE = 0.05  # of the additional rows
_FEW_ROWS = 50
_NOTICEABLE_MS = 1.0
_NOTICEABLE_RATIO = 1.25


@dataclass(frozen=True)
class Run:
    """One run of one statement."""

    ms: float
    touched: Mapping[int, int]  # rows read or written, by table
    # How long it blocked each table or index. A statement in a transaction does that to the
    # end, so this is only filled in for the others, which can release a lock earlier.
    locked_ms: Mapping[str, float] = field(default_factory=dict)


def run_once(observer: Observer, database: str, migration: Migration) -> list[Run]:
    """Run the steps on a fresh copy without other queries."""
    runs = []
    sandbox = observer.sandbox
    with sandbox.copy(database) as copy, sandbox.connect(copy, **LIMITS) as connection:
        pid = connection.info.backend_pid
        session = MigrationSession(connection, migration.in_one_transaction)
        for step in migration.steps:
            if not session.is_open:
                start_counting(connection)
            relations = read_relations(connection) if step.runs_alone else {}
            before = touched_rows(connection, is_finished=step.runs_alone)
            watching = observer.watching_locks([pid]) if step.runs_alone else nullcontext(Watch())
            with observer.watching_clock(), watching as watch:
                session.run(step)
                began, ended = observer.last_statement(pid)
            after = touched_rows(connection, is_finished=step.runs_alone)
            session.settle()
            window = Window(began, ended, is_held=False)
            if window.is_hidden_by(watch.gaps):
                observer.doubt()
            touched = {oid: n - before.get(oid, 0) for oid, n in after.items()}
            locked_ms = find_lock_times(watch.seen, relations, window)
            runs.append(Run((ended - began) * 1000, touched, locked_ms))
        session.finish()
    return runs


def compare(
    small: Sequence[Run],
    large: Sequence[Run],
    small_rows: Mapping[int, int],
    large_rows: Mapping[int, int],
    real_rows: Mapping[int, int],
) -> Timing:
    """Judge the runs of one statement on smaller and larger tables, whose rows are given."""
    small_ms = tuple(run.ms for run in small)
    large_ms = tuple(run.ms for run in large)
    before, after = small[-1].touched, large[-1].touched
    added = {oid: rows - small_rows.get(oid, 0) for oid, rows in large_rows.items()}
    grown = {}
    for oid, rows in after.items():
        # a table that the migration creates has no size of its own to compare with
        added_rows = added.get(oid) or max(added.values(), default=0)
        more = rows - before.get(oid, 0)
        if more > max(added_rows * _NOTICEABLE_SHARE, _FEW_ROWS):
            grown[oid] = more
    added_ms = median(large_ms) - median(small_ms)
    expected_ms = None
    if grown and added_ms > 0:
        missing = sum(
            more * max(real_rows[oid] - large_rows[oid], 0) / added[oid]
            for oid, more in grown.items()
            if added.get(oid)
        )
        expected_ms = median(large_ms) + added_ms / sum(grown.values()) * missing
    return Timing(
        small_ms=small_ms,
        large_ms=large_ms,
        small_rows=sum(before.values()),
        large_rows=sum(after.values()),
        growth=Growth.GROWS if grown else _by_time(small_ms, large_ms),
        expected_ms=expected_ms,
        lock_growth={
            label: _by_time(
                [run.locked_ms.get(label, 0) for run in small],
                [run.locked_ms.get(label, 0) for run in large],
            )
            for label in sorted({label for run in large for label in run.locked_ms})
        },
    )


def _by_time(small_ms: Sequence[float], large_ms: Sequence[float]) -> Growth:
    slow, fast = median(large_ms), median(small_ms)
    if slow - fast < _NOTICEABLE_MS or slow < fast * _NOTICEABLE_RATIO:
        return Growth.CONSTANT
    return Growth.GROWS if min(large_ms) > max(small_ms) else Growth.UNCLEAR
