"""What a check found out, ready to be shown as text, JSON or a page."""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from statistics import median

from migration_locks.migration import Failure

LONG_MS = 1000  # a constant wait of this length is a problem as well


class Outcome(StrEnum):
    """What happened to a query that was sent while the statement ran."""

    PASSES = "passes"
    WOULD_WAIT = "would wait"  # a lock stood in the way, but no query came along in that moment
    BRIEFLY = "waits briefly"
    WAITS = "waits"
    UNKNOWN = "not tried"


BLOCKED = (Outcome.WOULD_WAIT, Outcome.BRIEFLY, Outcome.WAITS)


class Growth(StrEnum):
    CONSTANT = "constant"
    GROWS = "grows"
    UNCLEAR = "unclear"


class Verdict(StrEnum):
    CLEAR = "blocks nothing"
    BRIEF = "blocks for a moment"
    LONG = "blocks for long"
    FAILED = "fails"


@dataclass(frozen=True)
class Lock:
    relation: str
    kind: str  # table, index, sequence and so on
    mode: str
    held_ms: float
    taken_by: int  # the number of the statement that took it


@dataclass(frozen=True)
class Effect:
    """What one kind of query on one table went through."""

    table: str
    action: str  # SELECT, INSERT or UPDATE
    outcome: Outcome
    longest_ms: float  # that such a query had to wait
    waits_for: str  # what it had to wait for, if that wasn't the table itself


@dataclass(frozen=True)
class Evidence:
    """What was seen while a statement ran on the larger tables."""

    ms: float
    locks: tuple[Lock, ...]
    effects: tuple[Effect, ...]
    rewritten: tuple[str, ...]
    emptied: tuple[str, ...]


@dataclass(frozen=True)
class Queue:
    """What happens when another transaction has changed the tables and is still open."""

    waits: bool
    lock_timeout: str  # the setting of the migration, 0 means that it waits for ever
    behind: tuple[tuple[str, str], ...]  # tables and kinds of queries that queue behind it


@dataclass(frozen=True)
class Timing:
    small_ms: tuple[float, ...]
    large_ms: tuple[float, ...]
    small_rows: int  # that the statement read or wrote
    large_rows: int
    growth: Growth
    expected_ms: float | None  # for the size of the real table, if the time grows evenly


@dataclass(frozen=True)
class StepReport:
    number: int
    line: int
    sql: str
    has_run: bool = False  # nothing runs after a statement that fails
    is_setting: bool = False
    runs_alone: bool = False
    evidence: Evidence | None = None
    queue: Queue | None = None
    timing: Timing | None = None
    failure: Failure | None = None

    @property
    def verdict(self) -> Verdict:
        if self.failure:
            return Verdict.FAILED
        if not self.evidence or not self.timing:
            return Verdict.CLEAR
        outcomes = {effect.outcome for effect in self.evidence.effects}
        if Outcome.WAITS in outcomes:
            takes_long = median(self.timing.large_ms) >= LONG_MS
            grows = self.timing.growth == Growth.GROWS
            return Verdict.LONG if grows or takes_long else Verdict.BRIEF
        return Verdict.BRIEF if outcomes.intersection(BLOCKED) else Verdict.CLEAR

    def blocked(self) -> dict[str, list[str]]:
        """Return the kinds of queries that have to wait, by table."""
        found: dict[str, list[str]] = {}
        for effect in self.evidence.effects if self.evidence else ():
            if effect.outcome in BLOCKED:
                found.setdefault(effect.table, []).append(effect.action)
        return found


@dataclass(frozen=True)
class SaferWay:
    """Another way to do what a statement does, and how it went in the same test."""

    number: int  # of the statement that it replaces
    title: str
    cost: str
    steps: tuple[StepReport, ...] = ()  # empty if it is only advice
    problem: str = ""  # why it didn't work here


@dataclass(frozen=True)
class TableSize:
    label: str
    small: int
    large: int
    yours: int  # what the user said about the real table


@dataclass(frozen=True)
class Report:
    postgres: str
    in_one_transaction: bool
    sizes: tuple[TableSize, ...]
    steps: tuple[StepReport, ...]
    safer: tuple[SaferWay, ...]
    has_same_result: bool  # the safer statements end with the same schema
    notes: tuple[str, ...]

    @property
    def verdict(self) -> Verdict:
        order: Sequence[Verdict] = list(Verdict)
        return max((step.verdict for step in self.steps), key=order.index, default=Verdict.CLEAR)
