"""Fills tables with generated rows that the schema accepts.

The rows are made inside the database. For every column there are expressions that produce
plausible values, and the conditions of the schema decide which rows are kept, so a CHECK
constraint doesn't have to be understood, only evaluated.
"""

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace

import psycopg
from psycopg.errors import ExclusionViolation, UniqueViolation

from migration_locks.catalog import Check, Column, DataType, ForeignKey, Table
from migration_locks.sandbox import Connection
from migration_locks.sqltext import Statement, conjuncts, split
from migration_locks.values import (
    Expression,
    Literals,
    Spread,
    expressions,
    mentioned,
    narrower,
)

_SAMPLE = 200
_ROUNDS = 12
_MOST_CANDIDATES_PER_ROW = 5
_LOW_SHARE = 0.2  # of the candidates that are accepted
_HOPELESS_SHARE = 1 / (_ROUNDS * _MOST_CANDIDATES_PER_ROW)
_WORTH_MENTIONING = 0.5  # of the rows that were asked for
_NULL_SHARE = 0.1
_NULL_SHARE_IN_CONDITIONS = 0.3


@dataclass(frozen=True)
class Demands:
    """What the migration expects of existing rows beyond the current schema."""

    checks: Mapping[int, tuple[Check, ...]] = field(default_factory=dict)
    unique: Mapping[int, tuple[frozenset[int], ...]] = field(default_factory=dict)
    foreign_keys: Mapping[int, tuple[ForeignKey, ...]] = field(default_factory=dict)
    types: Mapping[tuple[int, int], DataType] = field(default_factory=dict)
    filled: frozenset[tuple[int, int]] = frozenset()  # columns that may not contain NULL
    constants: Mapping[str, tuple[str, ...]] = field(default_factory=dict)  # by column name


@dataclass(frozen=True)
class Filled:
    rows: dict[int, int]
    # For every table one more row, removed again so that an INSERT can add it: SQL literals
    # by the number of the column. For a partition, the columns are those of the root table.
    spares: dict[int, dict[int, str]]
    problems: list[str]


def fill(
    connection: Connection,
    tables: Mapping[int, Table],
    wanted: Mapping[int, int],
    demands: Demands,
) -> Filled:
    """Fill the tables, parents before the tables that point to them."""
    filled = Filled({}, {}, [])
    # Constraint triggers would check every row again, and other triggers could change rows.
    connection.execute("SET session_replication_role = replica")
    for table in _parents_first(tables.values(), demands):
        root = tables[table.root] if table.root else table
        siblings = sum(t.root == table.root and t.kind == "table" for t in tables.values())
        share = wanted[root.oid] if table.root is None else wanted[root.oid] // siblings
        filler = _TableFiller(connection, table, root, demands)
        try:
            rows, spare = filler.fill(max(share, 1))
        except psycopg.Error as error:
            filled.problems.append(f"{table.label}: no rows, {error.diag.message_primary}")
            rows, spare = 0, {}
        else:
            if rows < share * _WORTH_MENTIONING:
                filled.problems.append(
                    f"{table.label}: only {rows:,} of {share:,} rows could be generated. The "
                    "constraints allow no more or are too special for the generator."
                )
        filled.rows[table.oid], filled.spares[table.oid] = rows, spare
    connection.execute("RESET session_replication_role")
    for table in sorted(tables.values(), key=lambda table: table.oid):
        if table.kind == "materialized view":
            connection.execute(f"REFRESH MATERIALIZED VIEW {table.name}")
        if table.kind != "table":
            [count] = connection.execute(f"SELECT count(*) FROM {table.name}").fetchone() or [0]
            filled.rows[table.oid] = count
    connection.execute("VACUUM (FREEZE, ANALYZE)")
    return filled


class _TableFiller:
    """Generates the rows of one table. Rows of a partition go through its root table."""

    def __init__(
        self,
        connection: Connection,
        table: Table,
        root: Table,
        demands: Demands,
    ) -> None:
        self._connection = connection
        self._table = table
        self._root = root
        self._demands = demands
        self._collides = False  # looking for conflicts makes every insert ten times slower
        self._names = {(t.oid, c.number): c.name for t in (table, root) for c in t.columns}
        self._conditions = self._find_conditions()
        self._unique = {
            frozenset(self._names[t.oid, number] for number in numbers)
            for t in (table, root)
            for numbers in (*t.unique, *demands.unique.get(t.oid, ()))
        }
        self._keys = self._find_foreign_keys()
        self._columns = [column for column in root.columns if not column.filled_by_server]

    def fill(self, wanted: int) -> tuple[int, dict[int, str]]:
        """Add rows and return how many there are, and one more that fits but is left out."""
        have = self._add(wanted + 1)
        surplus = max(have - wanted, 0) or int(have > 1)
        return have - surplus, self._take_out(surplus)

    def _add(self, wanted: int) -> int:
        """Add rows until there are enough or no more can be found. May add a few too many."""
        written = {
            column.name: sql for column in self._columns if (sql := self._expression(column))
        }
        points_to_itself = any(key.target == self._root.oid for key in self._keys)
        have, first, share = 0, 1, 1.0
        for number in range(_ROUNDS):
            missing = wanted - have
            if number == 0 and points_to_itself:
                missing = math.ceil(missing / 10)  # rows for the later ones to point to
            most = wanted * _MOST_CANDIDATES_PER_ROW
            candidates = min(math.ceil(missing / max(share, _HOPELESS_SHARE)), most)
            if number > 0:
                candidates = max(candidates, _SAMPLE)
            added = self._insert(written, first, first + candidates - 1)
            have += added
            first += candidates
            before, share = share, added / candidates / 1.1
            if have >= wanted:
                break
            if candidates < _SAMPLE:
                continue  # chance alone can reject a few candidates, so this proves nothing
            finds_few = number > 0 and added < missing / 2
            if share < _HOPELESS_SHARE or (finds_few and share < min(before / 2, _LOW_SHARE)):
                break
        return have

    def _take_out(self, count: int) -> dict[int, str]:
        """Remove the last rows and return one of them, written as SQL literals."""
        if not self._columns:
            return {}
        literals = ", ".join(f"quote_nullable({c.name}::text)" for c in self._columns)
        table = self._table.name
        sql = f"SELECT {literals} FROM {table} LIMIT 1"
        if count:
            last = f"ARRAY(SELECT ctid FROM {table} ORDER BY ctid DESC LIMIT {count})"
            sql = f"DELETE FROM {table} WHERE ctid = ANY ({last}) RETURNING {literals}"
        row = self._connection.execute(sql).fetchone()
        return dict(zip((c.number for c in self._columns), row, strict=True)) if row else {}

    def _insert(self, written: Mapping[str, str], first: int, last: int) -> int:
        if not written:  # every column is filled by the server
            sql = f"INSERT INTO {self._root.name} SELECT FROM generate_series({first}, {last})"
            return self._connection.execute(sql).rowcount
        columns = ", ".join(written)
        values = ", ".join(f"{sql} AS {name}" for name, sql in written.items())
        picks = "".join(f", random() AS pick{n}" for n in range(len(self._keys)))
        parents, joins = self._parents(first_round=first == 1)
        conditions = [text for text, names in self._conditions.items() if names <= written.keys()]
        conditions += [
            f"{column.name} IS NOT NULL"
            for column in self._columns
            if column.not_null and column.name in written
        ]
        insert = f"""
            WITH {parents} numbers AS (
                SELECT i::bigint AS i, i::bigint - {first} AS place{picks}
                FROM generate_series({first}, {last}) AS g(i)
            )
            INSERT INTO {self._root.name} ({columns})
            SELECT {columns} FROM (SELECT {values} FROM numbers AS gen {joins}) AS candidate
            WHERE {" AND ".join(conditions) or "true"}
        """
        if not self._collides:
            try:
                return self._connection.execute(insert).rowcount
            except (UniqueViolation, ExclusionViolation):
                self._collides = True
        return self._connection.execute(f"{insert} ON CONFLICT DO NOTHING").rowcount

    def _parents(self, first_round: bool) -> tuple[str, str]:
        """Number the rows that foreign keys can point to, to pick one of them for each row.

        Two keys can share a column, such as a tenant. Then the second key is numbered
        within each value of that column, so that both keys agree on it.
        """
        parents, joins, known = "", "", dict[str, str]()
        for n, key in enumerate(self._keys):
            pairs = list(zip(key.columns, key.target_columns, strict=True))
            shared = [(known[mine], theirs) for mine, theirs in pairs if mine in known]
            groups = ", ".join(theirs for _, theirs in shared)
            theirs = ", ".join(key.target_columns)
            usable = [f"{column} IS NOT NULL" for column in key.target_columns]
            one_to_one = frozenset(key.columns) in self._unique
            if one_to_one:
                taken = f"SELECT {', '.join(key.columns)} FROM {self._root.name}"
                usable.append(f"({theirs}) NOT IN ({taken})")
            parents += f"""
                parent{n} AS MATERIALIZED (
                    SELECT {theirs},
                           row_number() OVER ({f"PARTITION BY {groups}" if groups else ""}) - 1 AS n
                    FROM {key.target_name} WHERE {" AND ".join(usable)}
                ),
                size{n} AS MATERIALIZED (
                    SELECT {groups + "," if groups else ""} count(*) AS rows
                    FROM parent{n} {f"GROUP BY {groups}" if groups else ""}
                ),"""
            same = [f"size{n}.{theirs} = {mine}" for mine, theirs in shared]
            joins += f" LEFT JOIN size{n} ON {' AND '.join(same) or 'true'}"
            same = [f"parent{n}.{theirs} = {mine}" for mine, theirs in shared]
            pick = f"floor(gen.pick{n} * size{n}.rows)::bigint"
            if one_to_one:
                pick = "gen.place" if first_round else f"gen.place % nullif(size{n}.rows, 0)"
            joins += f" LEFT JOIN parent{n} ON {' AND '.join([f'parent{n}.n = {pick}', *same])}"
            known |= {mine: f"parent{n}.{theirs}" for mine, theirs in pairs if mine not in known}
        return parents, joins

    def _expression(self, column: Column) -> str | None:
        """Write the value of a column, or None to leave it to its default."""
        for n, key in enumerate(self._keys):
            if column.name in key.columns:
                position = key.columns.index(column.name)
                return self._with_nulls(column, f"parent{n}.{key.target_columns[position]}")
        kind = column.type
        if later := self._demands.types.get((self._root.oid, column.number)):
            kind = narrower(kind, later)
        distinct = any(column.name in names for names in self._unique)
        near = Literals.find(
            text for text, names in self._conditions.items() if column.name in names
        )
        found = expressions(kind, distinct, near)
        if not distinct:
            default = Literals.find([column.default] if column.default else ()).texts
            constants = (*self._demands.constants.get(column.name.strip('"').lower(), ()), *default)
            found += mentioned(kind, constants)
        if not found:
            return None
        found = [replace(e, sql=f"(({e.sql})::{kind.sql})::{column.type.sql}") for e in found]
        chosen = self._choose(column, found, distinct)
        if len(chosen) == 1:
            return self._with_nulls(column, chosen[0].sql)
        cases = " ".join(f"WHEN {n} THEN {e.sql}" for n, e in enumerate(chosen))
        return self._with_nulls(column, f"CASE floor(random() * {len(chosen)})::int {cases} END")

    def _choose(self, column: Column, found: list[Expression], distinct: bool) -> list[Expression]:
        """Keep the expressions whose values meet the conditions about this column alone."""
        alone = [text for text, names in self._conditions.items() if names == {column.name}]
        if not alone:
            return found[:1] if distinct else found
        sample = " UNION ALL ".join(
            f"SELECT {n} AS number, {expression.sql} AS {column.name} "
            f"FROM (SELECT i::bigint FROM generate_series(1, {_SAMPLE}) AS g(i)) AS gen"
            for n, expression in enumerate(found)
        )
        accepted: dict[int, int] = dict(
            self._connection.execute(
                f"SELECT number, count(*) FROM ({sample}) AS s "
                f"WHERE {' AND '.join(alone)} GROUP BY number"
            ).fetchall()
        )
        if distinct:
            widest = max((found[n].spread for n in accepted), default=Spread.DISTINCT)
            accepted = {n: count for n, count in accepted.items() if found[n].spread == widest}
        best = max(accepted.values(), default=0)
        return [e for n, e in enumerate(found) if accepted.get(n, -1) * 2 >= best]

    def _with_nulls(self, column: Column, value: str) -> str:
        if column.not_null or (self._root.oid, column.number) in self._demands.filled:
            return value
        compared = any(
            len(names) > 1 and column.name in names for names in self._conditions.values()
        )
        share = _NULL_SHARE_IN_CONDITIONS if compared else _NULL_SHARE
        return f"CASE WHEN random() < {share} THEN NULL ELSE {value} END"

    def _find_conditions(self) -> dict[str, frozenset[str]]:
        """Return the conditions every row has to meet, with the columns they are about."""
        names = {column.name for column in self._root.columns}
        found: dict[str, frozenset[str]] = {}
        for table in (self._table, self._root):
            for check in (*table.checks, *self._demands.checks.get(table.oid, ())):
                for part in conjuncts(check.condition):
                    found[f"({part.text}) IS NOT FALSE"] = _mentions(part, names)
        for column in self._root.columns:
            for condition in column.type.conditions:
                about = _replace_word(condition, "VALUE", column.name)
                found[f"({about}) IS NOT FALSE"] = frozenset({column.name})
        for part in conjuncts(self._table.bounds) if self._table.bounds else ():
            found[f"({part.text}) IS TRUE"] = _mentions(part, names)
        return found

    def _find_foreign_keys(self) -> list["_Key"]:
        keys = [
            _Key(
                columns=tuple(self._names[self._root.oid, number] for number in key.columns),
                target=key.target,
                target_name=key.target_name,
                target_columns=key.target_columns,
            )
            for key in (
                *self._root.foreign_keys,
                *self._demands.foreign_keys.get(self._root.oid, ()),
            )
        ]
        # A key to the table itself finds nothing at first, so it may not decide about a
        # column that another key needs as well.
        return sorted(dict.fromkeys(keys), key=lambda key: key.target == self._root.oid)


@dataclass(frozen=True)
class _Key:
    """A foreign key with names instead of numbers."""

    columns: tuple[str, ...]
    target: int
    target_name: str
    target_columns: tuple[str, ...]


def _mentions(part: Statement, names: set[str]) -> frozenset[str]:
    return frozenset(token.text for token in part.tokens if token.text in names)


def _replace_word(condition: str, word: str, by: str) -> str:
    text = condition
    for token in reversed(split(condition)[0].tokens):
        if token.keyword == word:
            text = text[: token.start] + by + text[token.end :]
    return text


def _parents_first(tables: Iterable[Table], demands: Demands) -> list[Table]:
    """Order the tables that hold rows so that foreign keys find something to point to.

    In a circle of tables, the one with the fewest missing parents comes first. Its key
    stays empty if it may, and otherwise the table can't be filled.
    """
    waiting = {table.oid: table for table in tables if table.kind == "table"}
    order: list[Table] = []
    while waiting:
        # a key can point to a partitioned table, whose rows are in its partitions
        unfilled = waiting.keys() | {table.root for table in waiting.values()}
        missing = {
            oid: sum(
                key.target in unfilled and key.target not in (oid, table.root)
                for key in (*table.foreign_keys, *demands.foreign_keys.get(oid, ()))
            )
            for oid, table in waiting.items()
        }
        order.append(waiting.pop(min(missing, key=lambda oid: missing[oid])))
    return order
