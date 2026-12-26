"""Runs a complete check: from pasted SQL to a report."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial

import psycopg

from migration_locks.catalog import Table, read_tables
from migration_locks.evidence import Scene, observe, queue_up
from migration_locks.migration import LIMITS, Failure, Migration, Step, rehearse
from migration_locks.needs import Needs, adapt, find_needs
from migration_locks.observer import Observer
from migration_locks.report import Evidence, Queue, Report, StepReport, TableSize, Timing
from migration_locks.samples import LARGE, SMALL, Sample, plan_rows, prepare, real_sizes
from migration_locks.sandbox import Sandbox
from migration_locks.schema import load_schema
from migration_locks.sqltext import Statement, split
from migration_locks.timing import ROUNDS, Run, compare, run_once

_MOST_ADAPTATIONS = 8
_CAUSED_BY_ROWS = ("22", "23")  # classes of SQLSTATE: unsuitable values, broken constraints

Progress = Callable[[str], None]


class CheckError(RuntimeError):
    """The check can't go on, for a reason the user can do something about."""


@dataclass(frozen=True)
class Request:
    schema: str
    migration: str
    version: int
    sizes: Mapping[str, int] = field(default_factory=dict)  # rows of the real tables, by name
    in_one_transaction: bool = False


def run_check(request: Request, sandbox: Sandbox, progress: Progress) -> Report:
    """Check a migration inside a running sandbox."""
    schema, statements = split(request.schema), split(request.migration)
    if not statements:
        raise CheckError("There is no statement in the migration.")
    with Observer(sandbox) as observer:
        check = _Check(sandbox, observer, progress)
        check.load(schema, request.sizes)
        return check.run(statements, request.in_one_transaction)


class _Check:
    def __init__(self, sandbox: Sandbox, observer: Observer, progress: Progress) -> None:
        self._sandbox = sandbox
        self._observer = observer
        self._progress = progress
        self._tables: dict[int, Table] = {}
        self._sizes: dict[int, int] = {}

    def load(self, schema: Sequence[Statement], sizes: Mapping[str, int]) -> None:
        self._progress("Loading the schema")
        self._sandbox.create("empty")
        with self._sandbox.connect("empty") as connection:
            load_schema(connection, schema)
            self._tables = read_tables(connection)
        self._sizes = real_sizes(self._tables, sizes)

    def run(self, statements: Sequence[Statement], in_one_transaction: bool) -> Report:
        self._progress("Running the migration on empty tables")
        with self._sandbox.copy("empty") as database, self._sandbox.connect(database) as session:
            needs = find_needs(session, statements, in_one_transaction)
        needs, small, migration, failure = self._fit_rows(needs, statements, in_one_transaction)
        self._progress(f"Filling the tables with up to {LARGE:,} rows")
        large = self._fill("large", LARGE, needs)
        steps = self._examine(migration, failure, small, large)
        steps += [
            StepReport(number, statement.line, statement.text)
            for number, statement in enumerate(statements, start=1)
            if number > len(steps)
        ]
        with self._sandbox.connect() as connection:
            [version] = connection.execute("SHOW server_version").fetchone() or [""]
        return Report(
            postgres=version,
            in_one_transaction=in_one_transaction,
            sizes=tuple(
                TableSize(table.label, small.rows[oid], large.rows[oid], self._sizes[oid])
                for oid, table in self._tables.items()
                if table.root is None and oid in self._roots(needs.tables)
            ),
            steps=tuple(steps),
            notes=tuple(_notes(needs, large, failure)),
        )

    def _fit_rows(
        self, needs: Needs, statements: Sequence[Statement], in_one_transaction: bool
    ) -> tuple[Needs, Sample, Migration, Failure | None]:
        """Generate rows until the migration accepts them or nothing more can be done."""
        attempt = 0
        while True:
            self._progress(f"Running the migration on up to {SMALL:,} rows")
            small = self._fill(f"small_{attempt}", SMALL, needs)
            with (
                self._sandbox.copy(small.database) as database,
                self._sandbox.connect(database, **LIMITS) as session,
            ):
                migration, failure = rehearse(session, statements, in_one_transaction)
            better = adapt(needs, failure, self._tables.values()) if failure else None
            if better is None or attempt == _MOST_ADAPTATIONS:
                return needs, small, migration, failure
            needs = better
            attempt += 1

    def _fill(self, name: str, most: int, needs: Needs) -> Sample:
        rows = plan_rows(self._tables, needs.tables, self._sizes, most)
        return prepare(self._sandbox, "empty", name, rows, needs.demands)

    def _roots(self, oids: frozenset[int]) -> set[int]:
        return {self._tables[oid].root or oid for oid in oids if oid in self._tables}

    def _examine(
        self, migration: Migration, failure: Failure | None, small: Sample, large: Sample
    ) -> list[StepReport]:
        """Run all statements before the one that fails several times, in different ways."""
        steps = migration.steps if failure is None else migration.steps[: failure.number - 1]
        works = Migration(steps, migration.in_one_transaction)
        total = len(migration.steps)

        def announce(what: str) -> Callable[[Step], None]:
            return lambda step: self._progress(f"Statement {step.number} of {total}: {what}")

        observer = self._observer
        tables = frozenset(self._tables)
        small_runs: list[list[Run]] = []
        large_runs: list[list[Run]] = []
        try:
            seen = observer.repeat_if_clock_was_set(
                lambda: observe(
                    observer,
                    Scene(large.database, tables, large.spares),
                    works,
                    announce("reading and writing while it runs"),
                )
            )
            queued = queue_up(
                observer,
                Scene(small.database, tables, small.spares),
                works,
                announce("starting it behind an open transaction"),
            )
            for number in range(1, ROUNDS + 1):
                self._progress(f"Measuring the time, round {number} of {ROUNDS}")
                for sample, runs in ((small, small_runs), (large, large_runs)):
                    run = partial(run_once, observer, sample.database, works)
                    runs.append(observer.repeat_if_clock_was_set(run))
        except psycopg.Error as error:
            message = error.diag.message_primary or str(error).strip()
            raise CheckError(f"The check could not be finished: {message}") from error
        reports = []
        for n, step in enumerate(steps):
            timing = compare(
                [run[n] for run in small_runs],
                [run[n] for run in large_runs],
                small.rows,
                large.rows,
                self._sizes,
            )
            reports.append(_report(step, seen[n], queued[n], None if step.is_setting else timing))
        if failure:
            reports.append(replace(_report(migration.steps[-1]), failure=failure))
        return reports


def _report(
    step: Step,
    evidence: Evidence | None = None,
    queue: Queue | None = None,
    timing: Timing | None = None,
) -> StepReport:
    return StepReport(
        number=step.number,
        line=step.statement.line,
        sql=step.statement.text,
        is_setting=step.is_setting,
        runs_alone=step.runs_alone,
        has_run=True,
        evidence=evidence,
        queue=queue,
        timing=timing,
    )


def _notes(needs: Needs, sample: Sample, failure: Failure | None) -> list[str]:
    notes = [
        f"Statement {assumption.number} only works if {assumption.text}. "
        "The generated rows were made to fit. Yours are not checked."
        for assumption in needs.assumptions
    ]
    if failure and failure.sqlstate[:2] in _CAUSED_BY_ROWS:
        notes.append(
            f"Statement {failure.number} failed because of what is in the tables, "
            "and here the rows are generated. Yours can be different."
        )
    return [*notes, *sample.problems]
