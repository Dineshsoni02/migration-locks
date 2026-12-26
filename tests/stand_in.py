"""Stands in for a check and its report, for tests that don't need a database."""

import threading
from collections.abc import Callable
from typing import Self

from migration_locks.check import Request
from migration_locks.migration import Failure
from migration_locks.report import (
    Effect,
    Evidence,
    Growth,
    Lock,
    Outcome,
    Queue,
    Report,
    SaferWay,
    StepReport,
    TableSize,
    Timing,
)

SIZES = (TableSize("orders", 10_000, 100_000, 50_000_000),)
QUICK = Timing((1.0,) * 5, (1.1,) * 5, 0, 0, Growth.CONSTANT, None)
SLOW = Timing((10.0,) * 5, (60.0,) * 5, 10_000, 100_000, Growth.GROWS, 28_000.0)


def step(
    number: int,
    timing: Timing = QUICK,
    outcome: Outcome = Outcome.WAITS,
    waits_for: str = "",
    failure: Failure | None = None,
) -> StepReport:
    effects = tuple(
        Effect("orders", action, outcome, 60.0, waits_for) for action in ("INSERT", "UPDATE")
    )
    lock = Lock("orders", "table", "SHARE", 60.0, number)
    return StepReport(
        number=number,
        line=number,
        sql=f"CREATE INDEX i{number} ON orders (id)",
        has_run=True,
        evidence=Evidence(90.0, (lock,), effects, (), ()),
        queue=Queue(False, "0", ()),
        timing=timing,
        failure=failure,
    )


def report(*steps: StepReport, together: bool = False, safer: tuple[SaferWay, ...] = ()) -> Report:
    return Report("19.0", together, SIZES, steps, safer, True, ())


class FakeSandbox:
    """Counts as running until it is closed, like the real one."""

    def __init__(self, version: int, say: Callable[[str], None]) -> None:
        self.version = version
        self.closed = threading.Event()
        self._say = say

    def __enter__(self) -> Self:
        self._say(f"Starting Postgres {self.version}")
        return self

    def __exit__(self, *error: object) -> None:
        self.close()

    def close(self) -> None:
        self.closed.set()


class FakeCheck:
    """Is called like run_check. Every check waits until the test lets it end."""

    def __init__(self) -> None:
        self.requests: list[Request] = []
        self.result: Report | BaseException = report(step(1))
        self.began = threading.Semaphore(0)
        self.may_end = threading.Event()
        self.may_end.set()

    def __call__(
        self, request: Request, sandbox: FakeSandbox, say: Callable[[str], None]
    ) -> Report:
        self.requests.append(request)
        say("Running the migration")
        self.began.release()
        while not self.may_end.wait(0.01):
            if sandbox.closed.is_set():
                raise ConnectionError("the server is gone")
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result
