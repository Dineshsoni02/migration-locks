"""Concludes from what was seen and tried which queries a statement blocks."""

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from migration_locks.catalog import Relation, Table
from migration_locks.observer import Seen
from migration_locks.report import Effect, Lock, Outcome
from migration_locks.traffic import ACTIONS, Attempt

# From weak to strong, see https://www.postgresql.org/docs/current/explicit-locking.html
MODES = (
    "ACCESS SHARE",
    "ROW SHARE",
    "ROW EXCLUSIVE",
    "SHARE UPDATE EXCLUSIVE",
    "SHARE",
    "SHARE ROW EXCLUSIVE",
    "EXCLUSIVE",
    "ACCESS EXCLUSIVE",
)
CHANGED_ROWS = "the rows it changes"

_MOST_OF_THE_TIME = 0.5
_WITH_DATA = ("table", "materialized view", "index")


@dataclass(frozen=True)
class Window:
    """The time in which a statement ran, in seconds on the clock of the server."""

    began: float
    ended: float
    is_held: bool  # the transaction stayed open afterwards, and with it the locks

    @property
    def seconds(self) -> float:
        return max(self.ended - self.began, 1e-6)

    def overlap(self, first: float, last: float) -> float:
        return max(min(last, self.ended) - max(first, self.began), 0)


@dataclass(frozen=True)
class _Try:
    attempt: Attempt
    waited_for: str | None  # empty for the table itself, None if there was no wait


def find_effects(
    tables: Mapping[int, Table],
    relations: Mapping[int, Relation],
    attempts: Iterable[Attempt],
    waits: Sequence[Seen],
    window: Window,
) -> tuple[Effect, ...]:
    """Say for every table what happened to each kind of query."""
    tries: defaultdict[tuple[int, str], list[_Try]] = defaultdict(list)
    waited: defaultdict[str, float] = defaultdict(float)
    for attempt in sorted(attempts, key=lambda attempt: attempt.began):
        if attempt.ended <= window.began:
            continue
        probe = attempt.probe
        waited_for = _waited_for(attempt, waits, relations)
        tries[probe.table, probe.action].append(_Try(attempt, waited_for))
        if waited_for is not None:
            waited[probe.action] += window.overlap(attempt.began, attempt.ended)
    return tuple(
        _effect(table.label, action, tries[oid, action], waited[action], window)
        for oid, table in tables.items()
        for action in (ACTIONS if table.kind != "materialized view" else ("SELECT",))
    )


def _waited_for(
    attempt: Attempt, waits: Sequence[Seen], relations: Mapping[int, Relation]
) -> str | None:
    for wait in waits:
        if wait.pid == attempt.pid and attempt.began <= wait.first <= attempt.ended:
            if wait.relation is None:
                return CHANGED_ROWS
            if wait.relation == attempt.probe.table or wait.relation not in relations:
                return ""
            return relations[wait.relation].label
    return None


def _effect(
    table: str, action: str, tries: Sequence[_Try], waited: float, window: Window
) -> Effect:
    """Judge one kind of query on one table. All tables together, that kind waited so long."""
    reasons = [some.waited_for for some in tries if some.waited_for is not None]
    if window.is_held:
        # Whatever still waits when the statement is done waits until the transaction ends.
        reasons = reasons if any(some.attempt.gave_up for some in tries[-1:]) else []
    if not reasons:
        return Effect(table, action, Outcome.PASSES if tries else Outcome.UNKNOWN, 0, "")
    if window.is_held:
        return Effect(table, action, Outcome.WAITS, window.seconds * 1000, reasons[-1])
    lengths = [window.overlap(*span) for span in _spans(tries)]
    # While a query of this kind waited for another table, this one couldn't be tried.
    seconds = window.seconds - (waited - sum(lengths))
    outcome = Outcome.WAITS if sum(lengths) >= seconds * _MOST_OF_THE_TIME else Outcome.BRIEFLY
    return Effect(table, action, outcome, max(lengths) * 1000, reasons[-1])


def _spans(tries: Sequence[_Try]) -> list[tuple[float, float]]:
    """Return when queries had to wait. Waits with no success between them are one."""
    spans: list[tuple[float, float]] = []
    waited_before = False
    for some in tries:
        attempt = some.attempt
        waits = some.waited_for is not None
        if waits and waited_before:
            spans[-1] = (spans[-1][0], attempt.ended)
        elif waits:
            spans.append((attempt.began, attempt.ended))
        waited_before = waits
    return spans


def find_locks(
    seen: Iterable[Seen],
    relations: Mapping[int, Relation],
    taken_by: Mapping[tuple[int | None, str], int],
    window: Window,
) -> tuple[Lock, ...]:
    """Return the strongest lock on each relation, and weaker ones that were held longer.

    The relations are those from before the statement, because nobody else can see what it
    creates.
    """
    found: list[Lock] = []
    longest: dict[int, float] = {}
    for lock in sorted(seen, key=lambda lock: -MODES.index(lock.mode)):
        if lock.relation is None or lock.relation not in relations:
            continue
        held_ms = window.overlap(lock.first, lock.last) * 1000
        if lock.relation in longest and held_ms <= longest[lock.relation] * 1.1 + 1:
            continue
        longest[lock.relation] = held_ms
        relation = relations[lock.relation]
        number = taken_by[lock.relation, lock.mode]
        found.append(Lock(relation.label, relation.kind, lock.mode, held_ms, number))
    return tuple(found)


def find_new_files(
    before: Mapping[int, Relation], after: Mapping[int, Relation]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return which relations were written anew and which tables were emptied.

    ALTER TABLE keeps the number of a table and gives it a new file, but it replaces an
    index by a new one with the same name. A renamed table keeps its number and its file.
    """
    old_files = {relation.file for relation in before.values()}
    old_names = {relation.label for relation in before.values()}
    changed = [
        relation
        for relation in after.values()
        if relation.kind in _WITH_DATA
        and relation.file
        and relation.file not in old_files
        and (relation.oid in before or relation.label in old_names)
    ]
    emptied = {
        relation.oid
        for relation in changed
        if relation.kind != "index"
        and relation.size == 0
        and relation.oid in before
        and before[relation.oid].size > 0
    }
    return (
        tuple(sorted(r.label for r in changed if r.table not in emptied)),
        tuple(sorted(r.label for r in changed if r.oid in emptied)),
    )
