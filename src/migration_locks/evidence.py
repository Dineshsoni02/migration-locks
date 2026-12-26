"""Runs a migration while other sessions watch its locks and really try to use the tables.

A statement inside a transaction keeps its locks until the transaction ends. So the
transaction is held open after each statement until every kind of query was tried once more.
Statements that can't run inside a transaction are watched while they run.
"""

import contextlib
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from migration_locks.catalog import Table, read_relations, read_tables
from migration_locks.counters import changed_tables, start_counting
from migration_locks.effects import Window, find_effects, find_locks, find_new_files
from migration_locks.migration import LIMITS, Migration, MigrationSession, Step
from migration_locks.observer import Observer
from migration_locks.report import Evidence, Queue
from migration_locks.traffic import (
    ACTIONS,
    LITTLE_PATIENCE_MS,
    PATIENCE_MS,
    Attempt,
    Probe,
    Traffic,
    probes,
    update_one,
)
from migration_locks.values import quote

_HOLD_TABLES = """
DO $hold$
DECLARE
    command text;
BEGIN
    FOREACH command IN ARRAY ARRAY[{commands}]::text[] LOOP
        BEGIN
            EXECUTE command;
        EXCEPTION WHEN lock_not_available THEN
            NULL;  -- the migration holds this table already
        END;
    END LOOP;
END $hold$
"""


@dataclass(frozen=True)
class Scene:
    """A copy of the filled database with the tables that the application uses."""

    database: str
    tables: frozenset[int]  # those that existed before the migration
    spares: Mapping[int, Mapping[int, str]]


class _Stage:
    """The connections of one run: the migration itself and the sessions around it."""

    def __init__(
        self, observer: Observer, scene: Scene, database: str, in_one_transaction: bool
    ) -> None:
        sandbox = observer.sandbox
        self.observer = observer
        self.traffic = Traffic(sandbox, database)
        self.outside = sandbox.connect(database, lock_timeout=str(PATIENCE_MS))
        self.migration = sandbox.connect(database, **LIMITS)
        self.session = MigrationSession(self.migration, in_one_transaction)
        self.pid = self.migration.info.backend_pid
        self.tables: dict[int, Table] = {}
        self.probes: list[Probe] = []
        self._scene = scene

    def refresh(self) -> None:
        """Look at the tables as other sessions see them. An open transaction hides changes."""
        if not self.session.is_open:
            current = read_tables(self.outside)
            self.tables = {oid: t for oid, t in current.items() if oid in self._scene.tables}
            self.probes = probes(self.tables, self._scene.spares)

    def try_once(self, wanted: Sequence[Probe]) -> list[Attempt]:
        self.traffic.start(wanted)
        self.traffic.wait_for_round(after=0.1)
        return self.traffic.stop(self.observer)

    def close(self) -> None:
        self.migration.close()
        self.outside.close()
        self.traffic.close()


@contextlib.contextmanager
def _staged(observer: Observer, scene: Scene, migration: Migration) -> Iterator[_Stage]:
    with observer.sandbox.copy(scene.database) as database:
        stage = _Stage(observer, scene, database, migration.in_one_transaction)
        try:
            yield stage
        finally:
            stage.close()


def observe(
    observer: Observer, scene: Scene, migration: Migration, announce: Callable[[Step], None]
) -> list[Evidence | None]:
    """Watch each step. The result is None for a step that only changes settings."""
    found: list[Evidence | None] = []
    with _staged(observer, scene, migration) as stage:
        taken_by: dict[tuple[int | None, str], int] = {}
        for step in migration.steps:
            announce(step)
            if not stage.session.is_open:
                taken_by = {}
            stage.refresh()  # also before a BEGIN in the script, because afterwards it is too late
            if step.is_setting:
                stage.session.run(step)
                found.append(None)
            else:
                with observer.watching_clock():
                    found.append(_observe_step(stage, step, taken_by))
    return found


def _observe_step(
    stage: _Stage, step: Step, taken_by: dict[tuple[int | None, str], int]
) -> Evidence:
    before = read_relations(stage.migration)
    if not stage.session.is_open:
        start_counting(stage.migration)
    changed_before = changed_tables(stage.migration)
    with stage.observer.watching_locks([stage.pid, *stage.traffic.pids]) as watch:
        patience = LITTLE_PATIENCE_MS if step.runs_alone else PATIENCE_MS
        stage.traffic.start(stage.probes, patience)
        stage.traffic.wait_for_round(after=0.1)
        stage.session.run(step)
        began, ended = stage.observer.last_statement(stage.pid)
        window = Window(began, ended, is_held=stage.session.is_open)
        if window.is_held:
            stage.traffic.wait_for_round(after=ended)
        attempts = stage.traffic.stop(stage.observer)
        if window.is_held:
            changed = changed_tables(stage.migration) - changed_before
            attempts += _try_changed_rows(stage, changed)
    after = read_relations(stage.migration)
    stage.session.settle()

    if not window.is_held and window.is_hidden_by(watch.gaps):
        stage.observer.doubt()
    own = [lock for lock in watch.seen if lock.pid == stage.pid and lock.granted]
    for lock in own:
        taken_by.setdefault((lock.relation, lock.mode), step.number)
    waits = [lock for lock in watch.seen if lock.pid != stage.pid and not lock.granted]
    rewritten, emptied = find_new_files(before, after)
    return Evidence(
        ms=window.seconds * 1000,
        locks=find_locks(own, before, taken_by, window),
        effects=find_effects(stage.tables, before, attempts, [*own, *waits], window),
        rewritten=rewritten,
        emptied=emptied,
    )


def _try_changed_rows(stage: _Stage, changed: frozenset[int]) -> list[Attempt]:
    """Try to update a row that the statement has changed. The usual attempt takes any row."""
    xid = stage.migration.execute("SELECT pg_current_xact_id_if_assigned()::xid::text").fetchone()
    updates = []
    for table in (stage.tables[oid] for oid in changed & stage.tables.keys()):
        row = f"SELECT %s FROM {table.name} WHERE xmax = '{xid[0] if xid else 0}'::xid LIMIT 1"
        if update := update_one(table, row):
            updates.append(Probe("UPDATE", table.oid, update))
    return stage.try_once(updates) if updates else []


def queue_up(
    observer: Observer, scene: Scene, migration: Migration, announce: Callable[[Step], None]
) -> list[Queue | None]:
    """Run each step while another transaction has changed the tables and is still open."""
    found: list[Queue | None] = []
    with (
        _staged(observer, scene, migration) as stage,
        ThreadPoolExecutor(max_workers=1) as thread,
    ):
        for step in migration.steps:
            announce(step)
            stage.refresh()
            if step.is_setting:
                stage.session.run(step)
                found.append(None)
            else:
                found.append(_queue_step(stage, step, thread))
    return found


def _queue_step(stage: _Stage, step: Step, thread: ThreadPoolExecutor) -> Queue:
    [lock_timeout] = stage.migration.execute("SHOW lock_timeout").fetchone() or [""]
    stage.outside.execute("BEGIN")
    stage.outside.execute(_hold(stage.tables.values()))
    running = thread.submit(stage.session.run, step)
    while not (waits := stage.observer.is_waiting(stage.pid)) and not running.done():
        time.sleep(0.002)
    attempts = stage.try_once(stage.probes) if waits else []
    stage.outside.execute("ROLLBACK")
    running.result()
    stage.session.settle()
    behind = {(a.probe.table, a.probe.action) for a in attempts if a.gave_up}
    return Queue(
        waits=waits,
        lock_timeout=lock_timeout,
        behind=tuple(
            (table.label, action)
            for oid, table in stage.tables.items()
            for action in ACTIONS
            if (oid, action) in behind
        ),
    )


def _hold(tables: Iterable[Table]) -> str:
    """Write a block that locks tables the way an ordinary write does, and views like a read."""
    commands = [
        f"SELECT FROM {table.name} LIMIT 1"
        if table.kind == "materialized view"
        else f"LOCK TABLE {table.name} IN ROW EXCLUSIVE MODE NOWAIT"
        for table in tables
    ]
    return _HOLD_TABLES.format(commands=", ".join(quote(command) for command in commands))
