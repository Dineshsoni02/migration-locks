"""Runs checks in the background, one after the other, and keeps the last ones in memory."""

import logging
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import StrEnum
from itertools import pairwise
from secrets import token_urlsafe

from migration_locks.check import Request, run_check
from migration_locks.errors import InputError, NotPossibleError
from migration_locks.report import Report
from migration_locks.sandbox import Sandbox

LIMIT_SECONDS = 600
_KEPT = 50

_log = logging.getLogger(__name__)


class State(StrEnum):
    WAITING = "waiting"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    STOPPED = "stopped"


@dataclass(frozen=True)
class Message:
    text: str
    at: float


class Job:
    """One check. The worker writes to it while the page reads it."""

    def __init__(self, request: Request) -> None:
        self.id = token_urlsafe(8)
        self.request = request
        self.state = State.WAITING
        self.messages: list[Message] = []
        self.report: Report | None = None
        self.error = ""
        self._sandbox = Sandbox(request.version, self._say)
        self._end: tuple[State, str] | None = None

    @property
    def is_finished(self) -> bool:
        return self.state not in (State.WAITING, State.RUNNING)

    @property
    def is_stopping(self) -> bool:
        return self._end is not None and not self.is_finished

    def finished_messages(self) -> list[tuple[str, float]]:
        """Return everything but the current message, with the seconds it took."""
        pairs = pairwise(list(self.messages))
        return [(message.text, after.at - message.at) for message, after in pairs]

    def seconds(self) -> float:
        return time.monotonic() - self.messages[0].at if self.messages else 0

    def run(self) -> None:
        if self._end:
            return
        self.state = State.RUNNING
        late = f"The check was stopped, because it took longer than {LIMIT_SECONDS // 60} minutes."
        limit = threading.Timer(LIMIT_SECONDS, self._interrupt, (State.FAILED, late))
        limit.daemon = True
        limit.start()
        try:
            with self._sandbox:
                self.report = run_check(self.request, self._sandbox, self._say)
            self.state = State.DONE
        except Exception as error:
            # An interrupted check ends with whatever error the lost connection caused.
            if self._end:
                self.state, self.error = self._end
            elif isinstance(error, InputError | NotPossibleError):
                self.state, self.error = State.FAILED, str(error)
            else:
                _log.exception("A check failed unexpectedly")
                self.state = State.FAILED
                self.error = "Something unexpected happened. The terminal shows the details."
        finally:
            limit.cancel()

    def stop(self) -> None:
        if not self.is_finished:
            self._interrupt(State.STOPPED, "")

    def _interrupt(self, state: State, error: str) -> None:
        self._end = (state, error)
        if self.state == State.WAITING:
            self.state = state
        self._sandbox.close()

    def _say(self, text: str) -> None:
        self.messages.append(Message(text, time.monotonic()))


class Jobs:
    """One check at a time, because two would disturb each other's times."""

    def __init__(self) -> None:
        self._worker = ThreadPoolExecutor(1, thread_name_prefix="check")
        self._jobs: OrderedDict[str, Job] = OrderedDict()

    def submit(self, request: Request) -> Job:
        job = Job(request)
        self._jobs[job.id] = job
        while len(self._jobs) > _KEPT:
            _, oldest = self._jobs.popitem(last=False)
            oldest.stop()
        self._worker.submit(job.run)
        return job

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def ahead_of(self, job: Job) -> int:
        """Count the checks that have to finish before this one can start."""
        unfinished = [other.id for other in list(self._jobs.values()) if not other.is_finished]
        return unfinished.index(job.id) if job.id in unfinished else 0

    def close(self) -> None:
        for job in list(self._jobs.values()):
            job.stop()
        self._worker.shutdown()
