"""Records from inside the server which locks sessions hold and what they wait for.

The observer uses a database of its own. A query that runs for long in the database of the
migration would hold up CREATE INDEX CONCURRENTLY, which waits for older snapshots.
"""

import contextlib
import re
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Self

from migration_locks.sandbox import Connection, Sandbox

_CLOCK_TOLERANCE_SECONDS = 0.1
_CLOCK_TOLERANCE_SHARE = 0.05
_TRIES = 4

# Looking at first takes 0.1 ms and later once in a millisecond, because a long statement
# needs less precision and the looking itself costs processor time.
_SETUP = """
CREATE TABLE IF NOT EXISTS watching (active boolean NOT NULL);
TRUNCATE watching;
INSERT INTO watching VALUES (false);
CREATE OR REPLACE FUNCTION watch(pids int[])
RETURNS TABLE (pid int, relation oid, mode text, granted boolean, waitstart timestamptz, at float8)
LANGUAGE plpgsql AS $$
DECLARE
    began timestamptz := clock_timestamp();
BEGIN
    LOOP
        RETURN QUERY
            SELECT l.pid, CASE WHEN l.locktype = 'relation' THEN l.relation END, l.mode,
                   l.granted, l.waitstart, extract(epoch FROM clock_timestamp())::float8
            FROM pg_locks l
            WHERE l.pid = ANY (pids)
              AND (l.locktype = 'relation' AND l.relation >= 16384 OR NOT l.granted);
        EXIT WHEN NOT (SELECT active FROM watching);
        PERFORM pg_sleep(least(extract(epoch FROM clock_timestamp() - began) / 200, 0.001));
    END LOOP;
END $$;
"""


@dataclass(frozen=True)
class Seen:
    """A lock that a session held, or one wait for a lock, from when to when it was seen."""

    pid: int
    relation: int | None  # None when a session waits for a changed row or a transaction
    mode: str  # as the documentation writes it, such as ACCESS EXCLUSIVE
    granted: bool
    first: float  # in seconds, on the clock of the server
    last: float


class Observer:
    """One session that looks at the locks all the time and one to ask and to control."""

    def __init__(self, sandbox: Sandbox) -> None:
        self.sandbox = sandbox
        self._clock_was_set = False
        self._control = sandbox.connect()
        self._control.execute(_SETUP)
        self._sampler = sandbox.connect()
        self._thread = ThreadPoolExecutor(max_workers=1)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *error: object) -> None:
        self._control.close()
        self._sampler.close()
        self._thread.shutdown()

    @contextlib.contextmanager
    def watching_locks(self, pids: Sequence[int]) -> Iterator[list[Seen]]:
        """Watch what these sessions hold and wait for. The list is filled at the end."""
        seen: list[Seen] = []
        self._control.execute("UPDATE watching SET active = true")
        result = self._thread.submit(_watch, self._sampler, list(pids))
        try:
            yield seen
        finally:
            self._control.execute("UPDATE watching SET active = false")
            seen += result.result()

    def repeat_if_clock_was_set[T](self, run: Callable[[], T]) -> T:
        """Repeat a run in which the clock of the server was set, but not for ever.

        Docker Desktop on Windows sets the clock of its virtual machine back by almost a
        second about twice a minute. Every time that was measured across it is wrong.
        """
        for _ in range(_TRIES):
            self._clock_was_set = False
            result = run()
            if not self._clock_was_set:
                break
        return result

    @contextlib.contextmanager
    def watching_clock(self) -> Iterator[None]:
        """Compare the clock of the server with one of this computer that nobody can set."""
        before, started = self._now(), time.perf_counter()
        yield
        passed, elapsed = self._now() - before, time.perf_counter() - started
        tolerance = _CLOCK_TOLERANCE_SECONDS + elapsed * _CLOCK_TOLERANCE_SHARE
        if abs(passed - elapsed) > tolerance:
            self._clock_was_set = True

    def _now(self) -> float:
        row = self._control.execute(
            "SELECT extract(epoch FROM clock_timestamp())::float8"
        ).fetchone()
        assert row is not None
        return float(row[0])

    def last_statement(self, pid: int) -> tuple[float, float]:
        """Return when the last statement of a session began and ended.

        Postgres notes both. Asking for the time before and after the statement would
        measure the way into the container as well, which sometimes takes 40 ms.
        """
        row = self._control.execute(
            """
            SELECT extract(epoch FROM query_start)::float8, extract(epoch FROM state_change)::float8
            FROM pg_stat_activity WHERE pid = %s
            """,
            [pid],
        ).fetchone()
        assert row is not None
        return row[0], row[1]

    def is_waiting(self, pid: int) -> bool:
        waiting = "SELECT FROM pg_locks WHERE pid = %s AND NOT granted"
        return self._control.execute(waiting, [pid]).rowcount > 0

    def cancel(self, pids: Sequence[int]) -> None:
        cancel = "SELECT pg_cancel_backend(pid) FROM unnest(%s::int[]) AS pid"
        self._control.execute(cancel, [list(pids)])


def _watch(connection: Connection, pids: list[int]) -> list[Seen]:
    rows = connection.execute(
        """
        SELECT pid, relation, mode, granted, min(at), max(at) FROM watch(%s)
        GROUP BY pid, relation, mode, granted, waitstart ORDER BY min(at)
        """,
        [pids],
    ).fetchall()
    return [
        Seen(pid, relation, _readable(mode), granted, first, last)
        for pid, relation, mode, granted, first, last in rows
    ]


def _readable(mode: str) -> str:
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", mode.removesuffix("Lock")).upper()
