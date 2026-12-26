"""Runs a complete check: from pasted SQL to a report."""

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial

import psycopg

from migration_locks.catalog import Table, describe_schema, read_tables
from migration_locks.errors import NotPossibleError
from migration_locks.evidence import Scene, observe, queue_up
from migration_locks.migration import (
    LIMITS,
    STATEMENT_SECONDS,
    Failure,
    Migration,
    Step,
    rehearse,
)
from migration_locks.needs import Needs, adapt, find_needs
from migration_locks.observer import Observer
from migration_locks.report import (
    Evidence,
    Queue,
    Report,
    SaferWay,
    StepReport,
    TableSize,
    Timing,
    Verdict,
)
from migration_locks.safer import Change, Recorder, Way, find_way
from migration_locks.samples import LARGE, SMALL, Sample, plan_rows, prepare, real_sizes
from migration_locks.sandbox import Sandbox
from migration_locks.schema import load_schema
from migration_locks.sqltext import SqlTextError, Statement, split
from migration_locks.timing import ROUNDS, Run, compare, run_once

_MOST_ADAPTATIONS = 8
_STOPPED = "57014"  # the SQLSTATE after a statement_timeout
_CAUSED_BY_ROWS = ("22", "23")  # classes of SQLSTATE: unsuitable values, broken constraints
_ALONE = "Give it a transaction of its own"
_ALONE_COST = (
    "Locks of earlier statements are then gone. If a later statement fails, the earlier ones stay."
)

Progress = Callable[[str], None]


class CheckError(NotPossibleError):
    """The check started, but could not be finished."""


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
        raise SqlTextError("There is no statement in the migration.")
    try:
        with Observer(sandbox) as observer:
            check = _Check(sandbox, observer, progress)
            check.load(schema, request.sizes)
            return check.run(statements, request.in_one_transaction)
    except psycopg.Error as error:
        message = error.diag.message_primary or str(error).strip()
        raise CheckError(f"The check could not be finished: {message}") from error


@dataclass(frozen=True)
class _Rehearsed:
    """A migration that was run on suitable rows, up to the statement that fails, if any."""

    migration: Migration
    failure: Failure | None
    needs: Needs
    small: Sample
    changes: Mapping[int, Change]
    result: frozenset[str]  # describes the schema afterwards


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
        rehearsed = self._rehearse(needs, statements, in_one_transaction)
        needs, small = rehearsed.needs, rehearsed.small
        self._progress(f"Filling the tables with up to {LARGE:,} rows")
        large = self._fill("large", LARGE, needs)
        steps = self._examine(rehearsed.migration, rehearsed.failure, small, large)
        steps += [
            StepReport(number, statement.line, statement.text)
            for number, statement in enumerate(statements, start=1)
            if number > len(steps)
        ]
        safer, has_same_result = self._try_safer_ways(rehearsed, steps, large)
        with self._sandbox.connect() as connection:
            [version] = connection.execute("SHOW server_version").fetchone() or [""]
        roots = {self._tables[oid].root or oid for oid in needs.tables if oid in self._tables}
        return Report(
            postgres=version,
            in_one_transaction=in_one_transaction,
            sizes=tuple(
                TableSize(table.label, small.rows[oid], large.rows[oid], self._sizes[oid])
                for oid, table in self._tables.items()
                if oid in roots
            ),
            steps=tuple(steps),
            safer=safer,
            has_same_result=has_same_result,
            notes=tuple(_notes(needs, large, rehearsed.failure)),
        )

    def _rehearse(
        self, needs: Needs, statements: Sequence[Statement], in_one_transaction: bool
    ) -> _Rehearsed:
        """Generate rows until the migration accepts them or nothing more can be done."""
        attempt = 0
        while True:
            self._progress(f"Running the migration on up to {SMALL:,} rows")
            small = self._fill(f"small_{attempt}", SMALL, needs)
            with (
                self._sandbox.copy(small.database) as database,
                self._sandbox.connect(database, **LIMITS) as session,
            ):
                recorder = Recorder(session)
                migration, failure = rehearse(
                    session, statements, in_one_transaction, recorder.look
                )
                result = describe_schema(session)
            better = adapt(needs, failure, self._tables.values()) if failure else None
            if better is None or attempt == _MOST_ADAPTATIONS:
                return _Rehearsed(migration, failure, needs, small, recorder.changes, result)
            needs = better
            attempt += 1

    def _fill(self, name: str, most: int, needs: Needs) -> Sample:
        rows = plan_rows(self._tables, needs.tables, self._sizes, most)
        return prepare(self._sandbox, "empty", name, rows, needs.demands)

    def _examine(
        self,
        migration: Migration,
        failure: Failure | None,
        small: Sample,
        large: Sample,
        with_queue: bool = True,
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
        seen = observer.repeat_if_doubtful(
            lambda: observe(
                observer,
                Scene(large.database, tables, large.spares),
                works,
                announce("reading and writing while it runs"),
            )
        )
        queued: list[Queue | None] = [None] * len(steps)
        if with_queue:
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
                runs.append(observer.repeat_if_doubtful(run))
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

    def _try_safer_ways(
        self, rehearsed: _Rehearsed, reports: Sequence[StepReport], large: Sample
    ) -> tuple[tuple[SaferWay, ...], bool]:
        """Replace what blocks for long and run the result through the same test."""
        steps = rehearsed.migration.steps
        long = {report.number for report in reports if report.verdict == Verdict.LONG}
        if rehearsed.failure or not long:
            return (), True
        ways: dict[int, Way] = {}
        for step in steps:
            evidence = reports[step.number - 1].evidence
            if step.number in long and evidence:
                change, rewritten = rehearsed.changes[step.number], bool(evidence.rewritten)
                way = find_way(step, change, self._sandbox.version, rewritten)
                ways[step.number] = way or Way(_ALONE, _ALONE_COST, (step.statement.text,))
        problems: dict[int, str] = {}
        while True:
            script = _replace_steps(steps, ways, problems.keys())
            self._progress("Trying safer statements")
            with (
                self._sandbox.copy(rehearsed.small.database) as database,
                self._sandbox.connect(database, **LIMITS) as session,
            ):
                statements = [statement for _, statement in script]
                migration, failure = rehearse(session, statements, in_one_transaction=False)
                has_same_result = describe_schema(session) == rehearsed.result
            if failure is None:
                break
            number = script[failure.number - 1][0]
            if number in problems or number not in ways:
                problems |= dict.fromkeys(ways, failure.message)
                break
            problems[number] = failure.message
        tested: list[StepReport] = []
        if len(problems) < len(ways):
            tested = self._examine(migration, None, rehearsed.small, large, with_queue=False)
        found = []
        for number, way in ways.items():
            if number in problems or not way.statements:
                found.append(SaferWay(number, way.title, way.cost, (), problems.get(number, "")))
                continue
            replaced = zip(script, tested, strict=True)
            own = tuple(report for (origin, _), report in replaced if origin == number)
            found.append(SaferWay(number, way.title, way.cost, own))
        return tuple(found), has_same_result


def _replace_steps(
    steps: Sequence[Step], ways: Mapping[int, Way], without: Collection[int]
) -> list[tuple[int, Statement]]:
    """Write the migration with safer statements, each in a transaction of its own."""
    script: list[tuple[int, Statement]] = []
    for step in steps:
        way = ways.get(step.number)
        statement = step.statement
        if way and way.statements and step.number not in without:
            script += [(step.number, split(text)[0]) for text in way.statements]
        elif [token.keyword for token in statement.tokens[:2]] == ["SET", "LOCAL"]:
            # It would end with the transaction, and there is none for the whole script.
            script.append((step.number, split(f"SET {statement.cut(statement.tokens[2:])}")[0]))
        elif not statement.controls_transaction:
            script.append((step.number, statement))
    return script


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
    if failure and failure.sqlstate == _STOPPED:
        notes.append(
            f"Statement {failure.number} was stopped, because no statement may take longer than "
            f"{STATEMENT_SECONDS} seconds here."
        )
    if failure and failure.sqlstate[:2] in _CAUSED_BY_ROWS:
        notes.append(
            f"Statement {failure.number} failed because of what is in the tables, "
            "and here the rows are generated. Yours can be different."
        )
    return [*notes, *sample.problems]
