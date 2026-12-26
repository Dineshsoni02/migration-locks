"""What a check found out, ready to be shown as text, JSON or a page."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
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
    # By table or index, for a statement that can release its locks before it is done
    lock_growth: Mapping[str, Growth] = field(default_factory=dict)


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
        effects = self.evidence.effects if self.evidence and self.timing else ()
        blocked = [effect for effect in effects if effect.outcome in BLOCKED]
        if not blocked:
            return Verdict.CLEAR
        return Verdict.LONG if any(map(self.is_long, blocked)) else Verdict.BRIEF

    @property
    def growth(self) -> Growth:
        """Say whether the waits of other queries get longer with the table."""
        effects = self.evidence.effects if self.evidence else ()
        found = {self._growth_of(effect) for effect in effects if effect.outcome in BLOCKED}
        return next((g for g in (Growth.GROWS, Growth.UNCLEAR) if g in found), Growth.CONSTANT)

    def is_long(self, effect: Effect) -> bool:
        """Tell whether a query waits for over a second, or longer the larger the table is."""
        if effect.outcome not in BLOCKED or not self.timing:
            return False
        waited_ms = effect.longest_ms if self.runs_alone else median(self.timing.large_ms)
        return waited_ms >= LONG_MS or self._growth_of(effect) == Growth.GROWS

    def _growth_of(self, effect: Effect) -> Growth:
        if not self.timing:
            return Growth.CONSTANT
        of_lock = self.timing.lock_growth.get(effect.waits_for or effect.table, Growth.CONSTANT)
        if effect.outcome == Outcome.WAITS and of_lock != Growth.GROWS:
            return self.timing.growth  # it waits for most of the time of the statement
        return of_lock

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
