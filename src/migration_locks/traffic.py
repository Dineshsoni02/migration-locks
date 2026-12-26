"""Plays the application: keeps trying to read, insert and update while a statement runs.

The attempts are made by a loop inside the server. From outside, one round trip into the
container takes several milliseconds, longer than many statements hold their locks.
"""

import json
import threading
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from functools import partial

from psycopg.errors import Diagnostic, LockNotAvailable, QueryCanceled

from migration_locks.catalog import Table
from migration_locks.observer import Observer
from migration_locks.sandbox import Connection, Sandbox
from migration_locks.values import quote

ACTIONS = ("SELECT", "INSERT", "UPDATE")
# How long an attempt waits for a lock before it gives up. A statement that runs alone can be
# over soon, and until then every table needs its turn.
PATIENCE_MS = 100
LITTLE_PATIENCE_MS = 10

_PASSED = "ML000"
_REPORT = "ML001"
_LOOP = """
DO $traffic$
DECLARE
    statements text[] := ARRAY[{statements}];
    began float8;
    outcome text;
    reason text;
BEGIN
    LOOP
        FOR n IN 1 .. cardinality(statements) LOOP
            began := extract(epoch FROM clock_timestamp());
            BEGIN
                SET CONSTRAINTS ALL IMMEDIATE;
                EXECUTE statements[n];
                RAISE SQLSTATE '{passed}';  -- undoes the change
            EXCEPTION WHEN OTHERS THEN
                outcome := SQLSTATE;
                reason := SQLERRM;
            END;
            RAISE NOTICE USING ERRCODE = '{report}', MESSAGE = json_build_array(
                n, began, extract(epoch FROM clock_timestamp()), outcome, reason);
            COMMIT;
        END LOOP;
        PERFORM pg_sleep(0.001);
    END LOOP;
END $traffic$
"""


@dataclass(frozen=True)
class Probe:
    """A query as an application would send it."""

    action: str
    table: int
    sql: str


@dataclass(frozen=True)
class Attempt:
    probe: Probe
    pid: int
    began: float  # in seconds, on the clock of the server
    ended: float
    error: str | None  # the SQLSTATE, or None if the query went through
    message: str

    @property
    def gave_up(self) -> bool:
        return self.error == LockNotAvailable.sqlstate


def probes(tables: Mapping[int, Table], spares: Mapping[int, Mapping[int, str]]) -> list[Probe]:
    """Write a SELECT, an INSERT and an UPDATE for every table."""
    found: list[Probe] = []
    for table in tables.values():
        found.append(Probe("SELECT", table.oid, f"SELECT * FROM {table.name} LIMIT 1"))
        if table.kind == "materialized view":
            continue
        if insert := _insert(table, tables, spares):
            found.append(Probe("INSERT", table.oid, insert))
        if update := update_one(table, f"SELECT %s FROM {table.name} LIMIT 1"):
            found.append(Probe("UPDATE", table.oid, update))
    return found


def update_one(table: Table, row: str) -> str | None:
    """Write an UPDATE that sets a column of one row to the value it has.

    The row is given as a query for its place, with %s where the column goes.
    """
    own = [column for column in table.columns if not column.filled_by_server]
    in_keys = frozenset[int]().union(*table.unique, table.partition_key)
    column = next((c for c in own if c.number not in in_keys), own[0] if own else None)
    if column is None:
        return None
    place = " AND ".join(f"{part} = ({row % part})" for part in ("tableoid", "ctid"))
    return f"UPDATE {table.name} SET {column.name} = {column.name} WHERE {place}"


def _insert(
    table: Table, tables: Mapping[int, Table], spares: Mapping[int, Mapping[int, str]]
) -> str | None:
    root = tables[table.root] if table.root else table
    if all(column.filled_by_server for column in root.columns):
        return f"INSERT INTO {root.name} DEFAULT VALUES"
    spare = next((spares[t.oid] for t in _parts(table, tables) if spares.get(t.oid)), None)
    if spare is None:
        return None
    values = {c.name: spare[c.number] for c in root.columns if c.number in spare}
    return f"INSERT INTO {root.name} ({', '.join(values)}) VALUES ({', '.join(values.values())})"


def _parts(table: Table, tables: Mapping[int, Table]) -> list[Table]:
    """Return the table itself, or the partitions that hold its rows."""
    if table.kind != "partitioned table":
        return [table]
    children = [child for child in tables.values() if child.parent == table.oid]
    return [part for child in children for part in _parts(child, tables)]


class Traffic:
    """Three sessions, one for each kind of query, so that one can't hold up the others."""

    def __init__(self, sandbox: Sandbox, database: str) -> None:
        self._threads = ThreadPoolExecutor(max_workers=len(ACTIONS))
        self._sessions = list(self._threads.map(lambda _: sandbox.connect(database), ACTIONS))
        self._loops: list[Future[None]] = []
        self._probes: list[list[Probe]] = []
        self._attempts: list[Attempt] = []
        self._latest: dict[Probe, float] = {}
        self._news = threading.Condition()
        for number, session in enumerate(self._sessions):
            session.add_notice_handler(partial(self._record, number))

    @property
    def pids(self) -> list[int]:
        return [session.info.backend_pid for session in self._sessions]

    def close(self) -> None:
        for session in self._sessions:
            session.close()
        self._threads.shutdown()

    def start(self, wanted: Sequence[Probe], patience_ms: int = PATIENCE_MS) -> None:
        self._probes = [[probe for probe in wanted if probe.action == kind] for kind in ACTIONS]
        self._attempts = []
        self._latest = dict.fromkeys(wanted, 0.0)
        self._loops = [
            self._threads.submit(_try_all, session, probes, patience_ms)
            for session, probes in zip(self._sessions, self._probes, strict=True)
            if probes
        ]

    def wait_for_round(self, after: float) -> None:
        """Wait until every query was tried at least once after this time."""
        slowest = max(len(probes) for probes in self._probes) * PATIENCE_MS / 1000
        deadline = time.monotonic() + 2 * slowest + 30
        with self._news:
            while any(began < after for began in self._latest.values()):
                if any(loop.done() for loop in self._loops) or time.monotonic() > deadline:
                    break
                self._news.wait(0.05)
        for loop in self._loops:
            if loop.done():
                loop.result()  # raises what ended it

    def stop(self, observer: Observer) -> list[Attempt]:
        # Postgres forgets a cancel that arrives together with a lock timeout.
        while not all(loop.done() for loop in self._loops):
            observer.cancel(self.pids)
            wait(self._loops, timeout=0.1)
        for loop in self._loops:
            loop.result()
        return self._attempts

    def _record(self, session: int, notice: Diagnostic) -> None:
        if notice.sqlstate != _REPORT:
            return
        number, began, ended, outcome, reason = json.loads(notice.message_primary or "")
        attempt = Attempt(
            probe=self._probes[session][number - 1],
            pid=self._sessions[session].info.backend_pid,
            began=began,
            ended=ended,
            error=None if outcome == _PASSED else outcome,
            message=reason,
        )
        with self._news:
            self._attempts.append(attempt)
            self._latest[attempt.probe] = began
            self._news.notify_all()


def _try_all(session: Connection, probes: list[Probe], patience_ms: int) -> None:
    session.execute(f"SET lock_timeout = {patience_ms}")
    statements = ", ".join(quote(probe.sql) for probe in probes)
    try:
        session.execute(_LOOP.format(statements=statements, passed=_PASSED, report=_REPORT))
    except QueryCanceled:
        return  # that is how it is told to stop
