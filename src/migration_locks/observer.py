"""Records from inside the server which locks sessions hold and what they wait for.

The observer uses a database of its own. A query that runs for long in the database of the
migration would hold up CREATE INDEX CONCURRENTLY, which waits for older snapshots.
"""

import contextlib
import re
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Self

from migration_locks.sandbox import Connection, Sandbox

_CLOCK_TOLERANCE_SECONDS = 0.1
_CLOCK_TOLERANCE_SHARE = 0.05
_TRIES = 4

# At first there is no pause between two looks, so they are 0.1 to 0.3 ms apart. The shortest
# pause of pg_sleep takes about 2 ms, and some statements hold their locks for less than that.
# A longer time between two looks is reported in a row without a session.
#
# Sessions that write to the same table can meet at an "extend" lock. It only lasts while Postgres
# adds a page to the table, so a wait for it says nothing about the statement.
_SETUP = """
CREATE TABLE IF NOT EXISTS watching (active boolean NOT NULL);
TRUNCATE watching;
INSERT INTO watching VALUES (false);
CREATE OR REPLACE FUNCTION watch(pids int[])
RETURNS TABLE (pid int, relation oid, mode text, granted boolean, waitstart timestamptz, at float8)
LANGUAGE plpgsql AS $$
DECLARE
    began timestamptz;
    look float8;
    look_before float8;
BEGIN
    LOOP
        look := extract(epoch FROM clock_timestamp());
        IF look - look_before > 0.001 THEN
            RETURN QUERY SELECT NULL::int, NULL::oid, '', false, to_timestamp(look), unnest
            FROM unnest(ARRAY[look_before, look]);
        END IF;
        look_before := look;
        RETURN QUERY
            SELECT l.pid, CASE WHEN l.locktype = 'relation' THEN l.relation END, l.mode,
                   l.granted, l.waitstart, extract(epoch FROM clock_timestamp())::float8
            FROM pg_locks l
            WHERE l.pid = ANY (pids)
              AND (l.locktype = 'relation' AND l.relation >= 16384
                   OR NOT l.granted AND l.locktype <> 'extend');
        IF began IS NULL THEN
            began := clock_timestamp();
            RAISE NOTICE 'looking';
        END IF;
        EXIT WHEN NOT (SELECT active FROM watching);
        IF clock_timestamp() > began + interval '1 second' THEN
            PERFORM pg_sleep(0.001);
        END IF;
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


@dataclass
class Watch:
    """What the observer saw, and the times in which it didn't look."""

    seen: list[Seen] = field(default_factory=list)
    gaps: list[tuple[float, float]] = field(default_factory=list)


class Observer:
    """One session that looks at the locks all the time and one to ask and to control."""

    def __init__(self, sandbox: Sandbox) -> None:
        self.sandbox = sandbox
        self._is_doubtful = False
        self._control = sandbox.connect()
        self._control.execute(_SETUP)
        self._sampler = sandbox.connect()
        self._is_looking = threading.Event()
        self._sampler.add_notice_handler(lambda notice: self._is_looking.set())
        self._thread = ThreadPoolExecutor(max_workers=1)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *error: object) -> None:
        self._control.close()
        self._sampler.close()
        self._thread.shutdown()

    @contextlib.contextmanager
    def watching_locks(self, pids: Sequence[int]) -> Iterator[Watch]:
        """Watch what these sessions hold and wait for. The result is filled in at the end."""
        watch = Watch()
        self._control.execute("UPDATE watching SET active = true")
        self._is_looking.clear()
        result = self._thread.submit(_watch, self._sampler, list(pids))
        try:
            # The first look can take 10 ms, and by then a short statement would be over.
            while not self._is_looking.wait(0.1) and not result.done():
                pass
            yield watch
        finally:
            self._control.execute("UPDATE watching SET active = false")
            for pid, relation, mode, granted, first, last in result.result():
                if pid is None:
                    watch.gaps.append((first, last))
                else:
                    seen = Seen(pid, relation, _readable(mode), granted, first, last)
                    watch.seen.append(seen)

    def doubt(self) -> None:
        """Mark the current run as one that shouldn't be used."""
        self._is_doubtful = True

    def repeat_if_doubtful[T](self, run: Callable[[], T]) -> T:
        """Repeat a run that something from outside has disturbed, but not for ever."""
        for _ in range(_TRIES):
            self._is_doubtful = False
            result = run()
            if not self._is_doubtful:
                break
        return result

    @contextlib.contextmanager
    def watching_clock(self) -> Iterator[None]:
        """Compare the clock of the server with one of this computer that nobody can set.

        Docker Desktop on Windows sets the clock of its virtual machine back by almost a
        second about twice a minute. Every time that was measured across it is wrong.
        """
        before, started = self._now(), time.perf_counter()
        yield
        passed, elapsed = self._now() - before, time.perf_counter() - started
        tolerance = _CLOCK_TOLERANCE_SECONDS + elapsed * _CLOCK_TOLERANCE_SHARE
        if abs(passed - elapsed) > tolerance:
            self.doubt()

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


def _watch(connection: Connection, pids: list[int]) -> list[tuple[Any, ...]]:
    return connection.execute(
        """
        SELECT pid, relation, mode, granted, min(at), max(at) FROM watch(%s)
        GROUP BY pid, relation, mode, granted, waitstart ORDER BY min(at)
        """,
        [pids],
    ).fetchall()


def _readable(mode: str) -> str:
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", mode.removesuffix("Lock")).upper()
