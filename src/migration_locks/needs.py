"""Finds out what a migration expects of the rows that are already there.

The migration runs once on empty tables. New constraints and types in the catalog then tell
which rows it can work with. Without that, a new unique constraint would fail on generated
rows and nobody would learn how it behaves on good ones.
"""

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

from migration_locks.catalog import Check, DataType, ForeignKey, Table, read_relations, read_tables
from migration_locks.migration import Failure, Step, rehearse
from migration_locks.rows import Demands
from migration_locks.sandbox import Connection
from migration_locks.sqltext import Statement
from migration_locks.values import narrower

# Words that can stand between a column and the constant it is compared with.
_BETWEEN = {"ANY", "ARRAY", "DATE", "ILIKE", "IN", "LIKE", "NOT", "TIMESTAMP", "TIMESTAMPTZ"}
_NOT_NULL_VIOLATION = "23502"
_CHECK_VIOLATION = "23514"


@dataclass(frozen=True)
class Assumption:
    """Something the generated rows fulfil because a statement would fail otherwise."""

    number: int  # of the statement
    text: str


@dataclass(frozen=True)
class Needs:
    demands: Demands
    tables: frozenset[int]  # that the migration uses, directly or through a foreign key
    assumptions: tuple[Assumption, ...]
    later_checks: Mapping[int, tuple[Check, ...]]  # needed only if rows are in the way


def find_needs(connection: Connection, statements: Sequence[Statement], together: bool) -> Needs:
    """Run a migration on empty tables, up to the first statement that fails."""
    learner = _Learner(connection)
    rehearse(connection, statements, together, learner.look)
    return Needs(
        demands=Demands(
            unique=_as_tuples(learner.unique),
            foreign_keys=_as_tuples(learner.foreign_keys),
            types=learner.types,
            constants=_constants(statements),
        ),
        tables=frozenset(learner.used),
        assumptions=tuple(learner.assumptions),
        later_checks=_as_tuples(learner.checks),
    )


def adapt(needs: Needs, failure: Failure, tables: Iterable[Table]) -> Needs | None:
    """Ask for more suitable rows after a failure, or return None if that can't help."""
    demands = needs.demands
    if failure.sqlstate == _NOT_NULL_VIOLATION:
        found = [
            (table, column)
            for table in tables
            for column in table.columns
            if (table.name.split(".")[-1].strip('"'), column.name.strip('"'))
            == (failure.table, failure.column)
            and (table.root or table.oid, column.number) not in demands.filled
        ]
        if found:
            table, column = found[0]
            filled = demands.filled | {(table.root or table.oid, column.number)}
            text = f"{table.label}.{column.name} contains no NULL"
            return _with(needs, replace(demands, filled=filled), Assumption(failure.number, text))
    if failure.sqlstate == _CHECK_VIOLATION and needs.later_checks and not demands.checks:
        labels = {table.oid: table.label for table in tables}
        text = "; ".join(
            f"all rows of {labels[oid]} meet {check.condition}"
            for oid, checks in needs.later_checks.items()
            for check in checks
        )
        checked = replace(demands, checks=needs.later_checks)
        return _with(needs, checked, Assumption(failure.number, text))
    return None


class _Learner:
    """Compares the catalog after each statement with the one before the migration."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection
        self._tables = read_tables(connection)
        self.used: set[int] = set()
        self.unique: defaultdict[int, list[frozenset[int]]] = defaultdict(list)
        self.foreign_keys: defaultdict[int, list[ForeignKey]] = defaultdict(list)
        self.checks: defaultdict[int, list[Check]] = defaultdict(list)
        self.types: dict[tuple[int, int], DataType] = {}
        self.assumptions: list[Assumption] = []

    def look(self, step: Step) -> None:
        self._find_used(step)
        for oid, after in read_tables(self._connection).items():
            if before := self._tables.get(oid):
                self._compare(step.number, before, after)

    def _find_used(self, step: Step) -> None:
        relations = read_relations(self._connection)
        if step.runs_alone:  # its locks are gone, so its text has to tell
            words = set(re.findall(r"\w+", step.statement.text.lower()))
            named = {
                relation.table
                for relation in relations.values()
                if relation.label.split(".")[-1].strip('"').lower() in words
            }
            self.used |= named or self._tables.keys()
            return
        locked = self._connection.execute(
            "SELECT relation FROM pg_locks WHERE pid = pg_backend_pid() AND relation >= 16384"
        )
        self.used |= {relations[oid].table for (oid,) in locked if oid in relations}

    def _compare(self, number: int, before: Table, after: Table) -> None:
        names = {column.number: column.name for column in before.columns}
        same_names = {c.number for c in after.columns if names.get(c.number) == c.name}

        def assume(text: str) -> None:
            if before.root is None:
                self.assumptions.append(Assumption(number, text))

        for unique in after.unique:
            if unique not in (*before.unique, *self.unique[before.oid]) and unique <= names.keys():
                self.unique[before.oid].append(unique)
                columns = " and ".join(names[n] for n in sorted(unique))
                assume(f"no two rows of {before.label} have the same {columns}")
        known = [(key.columns, key.target) for key in before.foreign_keys]
        known += [(key.columns, key.target) for key in self.foreign_keys[before.oid]]
        for key in after.foreign_keys:
            target = self._tables.get(key.target)
            if (key.columns, key.target) in known or target is None:
                continue
            if set(key.columns) <= names.keys():
                self.foreign_keys[before.oid].append(replace(key, target_name=target.name))
                columns = " and ".join(names[n] for n in key.columns)
                assume(f"every {before.label}.{columns} exists in {target.label}")
        for column in after.columns:
            if column.number not in names:
                continue
            place = (before.oid, column.number)
            old = self.types.get(place, before.column(column.number).type)
            if column.type.sql != old.sql:
                self.types[place] = column.type
                if narrower(old, column.type) != old:
                    name = f"{before.label}.{names[column.number]}"
                    assume(f"every {name} can be converted to {column.type.sql}")
        if after.bounds and not before.bounds:  # it becomes a partition
            self.checks[before.oid].append(Check(frozenset(), after.bounds))
        for check in after.checks:
            if check not in (*before.checks, *self.checks[before.oid]) and (
                check.columns <= same_names
            ):
                self.checks[before.oid].append(check)


def _constants(statements: Iterable[Statement]) -> dict[str, tuple[str, ...]]:
    """Collect constants by the column they are compared with.

    A migration often changes only rows with a certain value. Without that value in the
    generated rows, the statement would have nothing to do.
    """
    found: defaultdict[str, list[str]] = defaultdict(list)
    for statement in statements:
        name = ""
        for token in statement.tokens:
            if token.kind == "name" or (token.keyword and token.keyword not in _BETWEEN):
                name = token.text.strip('"').lower()
            elif token.kind == "string" and token.text.startswith("'"):
                found[name].append(token.text[1:-1].replace("''", "'"))
            elif token.kind == "number":
                found[name].append(token.text)
    return _as_tuples(found)


def _with(needs: Needs, demands: Demands, assumption: Assumption) -> Needs:
    return replace(needs, demands=demands, assumptions=(*needs.assumptions, assumption))


def _as_tuples[Key, Item](found: Mapping[Key, Iterable[Item]]) -> dict[Key, tuple[Item, ...]]:
    return {key: tuple(items) for key, items in found.items() if items}
