"""Reads from the Postgres catalog what the other modules need to know about a schema."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

from psycopg.rows import namedtuple_row

from migration_locks.sandbox import Connection

_USER_SCHEMA = "n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_'"
_LABEL = """CASE WHEN n.nspname = 'public' THEN '' ELSE quote_ident(n.nspname) || '.' END
            || quote_ident(c.relname)"""


@dataclass(frozen=True)
class DataType:
    """A type with everything needed to write a value of it."""

    name: str  # the built-in name, such as int8 or varchar; for a domain that of its base type
    sql: str  # for a cast; for a domain the type below it, which accepts any value
    length: int | None = None
    precision: int | None = None
    scale: int = 0
    labels: tuple[str, ...] = ()  # of an enum
    element: "DataType | None" = None  # of an array or a range
    conditions: tuple[str, ...] = ()  # of a domain, written about VALUE


@dataclass(frozen=True)
class Column:
    number: int
    name: str  # quoted where necessary
    type: DataType
    not_null: bool
    default: str | None
    filled_by_server: bool  # identity, serial or generated


@dataclass(frozen=True)
class Check:
    columns: frozenset[int]
    condition: str


@dataclass(frozen=True)
class ForeignKey:
    columns: tuple[int, ...]
    target: int
    target_name: str
    target_columns: tuple[str, ...]


@dataclass(frozen=True)
class Table:
    oid: int
    name: str  # qualified and quoted, ready for a statement
    label: str  # as a person would write it
    kind: str  # table, partitioned table or materialized view
    parent: int | None  # for a partition, the table it is a part of
    root: int | None  # for a partition, the table that queries normally use
    bounds: str | None  # for a partition, the condition its rows meet
    columns: tuple[Column, ...]
    checks: tuple[Check, ...]
    unique: tuple[frozenset[int], ...]
    primary_key: tuple[int, ...]
    partition_key: tuple[int, ...]
    foreign_keys: tuple[ForeignKey, ...]

    def column(self, number: int) -> Column:
        return next(column for column in self.columns if column.number == number)


@dataclass(frozen=True)
class Relation:
    """Anything a lock can be taken on, with the file that holds its data."""

    oid: int
    label: str
    kind: str
    table: int  # for an index the table it belongs to, otherwise the relation itself
    file: int
    size: int
    valid: bool


@dataclass(frozen=True)
class Constraint:
    oid: int
    name: str  # quoted where necessary
    kind: str  # the letter from pg_constraint: c, f, n, p, u or x
    table: int
    columns: tuple[int, ...]


@dataclass(frozen=True)
class Index:
    oid: int
    name: str  # quoted where necessary
    label: str  # with the schema, if that isn't public
    table: int
    parent: int | None  # the index of the partitioned table that it is a part of


def plain(name: str) -> str:
    """Return a name without quotes and without the usual schema, to compare it."""
    return name.replace('"', "").removeprefix("public.").lower()


def read_relations(connection: Connection) -> dict[int, Relation]:
    rows = _query(
        connection,
        f"""
        SELECT c.oid, {_LABEL} AS label,
               CASE c.relkind WHEN 'r' THEN 'table' WHEN 'p' THEN 'partitioned table'
                    WHEN 'm' THEN 'materialized view' WHEN 'S' THEN 'sequence'
                    WHEN 'v' THEN 'view' WHEN 'f' THEN 'foreign table' ELSE 'index' END AS kind,
               coalesce(i.indrelid, c.oid) AS table_oid,
               c.relfilenode AS file,
               CASE WHEN c.relfilenode = 0 THEN 0 ELSE pg_relation_size(c.oid) END AS size,
               coalesce(i.indisvalid, true) AS valid
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_index i ON i.indexrelid = c.oid
        WHERE {_USER_SCHEMA} AND c.relkind IN ('r', 'p', 'm', 'S', 'v', 'f', 'i', 'I')
        """,
    )
    return {row.oid: Relation(*row) for row in rows}


def read_tables(connection: Connection) -> dict[int, Table]:
    """Read all user tables, partitions and materialized views."""
    types = _Types(connection)
    columns = _group(
        (row.table_oid, _column(row, types))
        for row in _query(
            connection,
            """
            SELECT a.attrelid AS table_oid, a.attnum AS number, quote_ident(a.attname) AS name,
                   a.atttypid AS type, a.atttypmod AS modifier,
                   format_type(a.atttypid, a.atttypmod) AS declared,
                   a.attnotnull AS not_null, pg_get_expr(d.adbin, d.adrelid) AS default,
                   a.attidentity <> '' OR a.attgenerated <> '' AS by_server
            FROM pg_attribute a
            LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
            WHERE a.attnum > 0 AND NOT a.attisdropped AND a.attrelid >= 16384
            ORDER BY a.attrelid, a.attnum
            """,
        )
    )
    checks = _group(
        (row.table_oid, Check(frozenset(row.columns or ()), row.condition))
        for row in _query(
            connection,
            """
            SELECT conrelid AS table_oid, conkey AS columns,
                   pg_get_expr(conbin, conrelid) AS condition
            FROM pg_constraint WHERE contype = 'c' AND conrelid >= 16384
            """,
        )
    )
    foreign_keys = _group(
        (
            row.table_oid,
            ForeignKey(tuple(row.columns), row.target, row.name, tuple(row.target_columns)),
        )
        for row in _query(
            connection,
            """
            SELECT k.conrelid AS table_oid, k.conkey AS columns, k.confrelid AS target,
                   quote_ident(n.nspname) || '.' || quote_ident(c.relname) AS name,
                   ARRAY(SELECT quote_ident(a.attname)
                         FROM unnest(k.confkey) WITH ORDINALITY AS key(number, position)
                         JOIN pg_attribute a ON a.attrelid = k.confrelid AND a.attnum = key.number
                         ORDER BY key.position) AS target_columns
            FROM pg_constraint k
            JOIN pg_class c ON c.oid = k.confrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE k.contype = 'f' AND k.conrelid >= 16384
              -- a key that points to a partitioned table has a copy for every partition
              AND NOT EXISTS (SELECT FROM pg_constraint p
                              WHERE p.oid = k.conparentid AND p.conrelid = k.conrelid)
            """,
        )
    )
    indexes = _group(
        (row.table_oid, row)
        for row in _query(
            connection,
            """
            SELECT indrelid AS table_oid, indisprimary AS is_primary,
                   (indkey::int2[])[0:indnkeyatts - 1] AS columns
            FROM pg_index
            WHERE indisunique AND indpred IS NULL AND indexprs IS NULL AND indrelid >= 16384
            """,
        )
    )
    rows = _query(
        connection,
        f"""
        SELECT c.oid, quote_ident(n.nspname) || '.' || quote_ident(c.relname) AS name,
               {_LABEL} AS label,
               CASE c.relkind WHEN 'r' THEN 'table' WHEN 'p' THEN 'partitioned table'
                    ELSE 'materialized view' END AS kind,
               CASE WHEN c.relispartition THEN h.inhparent END AS parent,
               CASE WHEN c.relispartition THEN pg_partition_root(c.oid) END::oid AS root,
               CASE WHEN c.relispartition THEN pg_get_partition_constraintdef(c.oid) END AS bounds,
               p.partattrs::int2[] AS partition_key
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_partitioned_table p ON p.partrelid = c.oid
        LEFT JOIN pg_inherits h ON h.inhrelid = c.oid AND c.relispartition
        WHERE {_USER_SCHEMA} AND c.relkind IN ('r', 'p', 'm')
        ORDER BY label
        """,
    )
    return {
        row.oid: Table(
            oid=row.oid,
            name=row.name,
            label=row.label,
            kind=row.kind,
            parent=row.parent,
            root=row.root,
            bounds=row.bounds,
            columns=tuple(columns[row.oid]),
            checks=tuple(checks[row.oid]),
            unique=tuple(frozenset(index.columns) for index in indexes[row.oid]),
            primary_key=next((tuple(i.columns) for i in indexes[row.oid] if i.is_primary), ()),
            partition_key=tuple(number for number in row.partition_key or () if number),
            foreign_keys=tuple(foreign_keys[row.oid]),
        )
        for row in rows
    }


def read_constraints(connection: Connection) -> dict[int, Constraint]:
    rows = _query(
        connection,
        """
        SELECT oid, quote_ident(conname) AS name, contype AS kind, conrelid AS table_oid,
               coalesce(conkey, '{}') AS columns
        FROM pg_constraint WHERE conrelid >= 16384 ORDER BY oid
        """,
    )
    return {r.oid: Constraint(r.oid, r.name, r.kind, r.table_oid, tuple(r.columns)) for r in rows}


def read_indexes(connection: Connection) -> dict[int, Index]:
    rows = _query(
        connection,
        f"""
        SELECT i.indexrelid AS oid, quote_ident(c.relname) AS name, {_LABEL} AS label,
               i.indrelid AS table_oid, h.inhparent AS parent
        FROM pg_index i
        JOIN pg_class c ON c.oid = i.indexrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_inherits h ON h.inhrelid = i.indexrelid
        WHERE i.indrelid >= 16384 ORDER BY i.indexrelid
        """,
    )
    return {row.oid: Index(*row) for row in rows}


def describe_schema(connection: Connection) -> frozenset[str]:
    """Describe a schema so that two databases can be compared for the same result."""
    rows = _query(
        connection,
        f"""
        WITH tables AS (
            SELECT c.oid, c.relkind, c.relpersistence, c.reloptions, {_LABEL} AS label
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE {_USER_SCHEMA}
        )
        SELECT format('column %s.%I %s%s%s%s', t.label, a.attname,
                      format_type(a.atttypid, a.atttypmod),
                      CASE WHEN a.attnotnull THEN ' not null' END,
                      ' default ' || pg_get_expr(d.adbin, d.adrelid),
                      a.attidentity::text || a.attgenerated::text)
        FROM tables t
        JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum > 0 AND NOT a.attisdropped
        LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE t.relkind IN ('r', 'p', 'm', 'v')
        UNION ALL
        SELECT format('constraint %s.%I %s', t.label, k.conname, pg_get_constraintdef(k.oid))
        FROM tables t JOIN pg_constraint k ON k.conrelid = t.oid
        UNION ALL
        SELECT format('index %s%s', pg_get_indexdef(t.oid),
                      CASE WHEN NOT i.indisvalid THEN ' (invalid)' END)
        FROM tables t JOIN pg_index i ON i.indexrelid = t.oid
        UNION ALL
        SELECT format('trigger %s', pg_get_triggerdef(g.oid))
        FROM tables t JOIN pg_trigger g ON g.tgrelid = t.oid WHERE NOT g.tgisinternal
        UNION ALL
        SELECT format('%s %s %s %s', CASE relkind WHEN 'S' THEN 'sequence' ELSE 'relation' END,
                      label, relpersistence, reloptions)
        FROM tables
        """,
    )
    return frozenset(row[0] for row in rows)


class _Types:
    """Resolves type numbers, including domains, arrays, enums and ranges."""

    def __init__(self, connection: Connection) -> None:
        self._rows = {
            row.oid: row
            for row in _query(
                connection,
                """
                SELECT t.oid, t.typname AS name, t.typtype AS kind, t.typbasetype AS base,
                       t.typtypmod AS modifier, t.typnotnull AS not_null,
                       CASE WHEN t.typcategory = 'A' THEN t.typelem END AS element,
                       r.rngsubtype AS bound,
                       ARRAY(SELECT enumlabel::text FROM pg_enum
                             WHERE enumtypid = t.oid ORDER BY enumsortorder) AS labels,
                       ARRAY(SELECT pg_get_expr(conbin, 0) FROM pg_constraint
                             WHERE contypid = t.oid AND contype = 'c') AS conditions,
                       format_type(t.oid, NULL) AS sql
                FROM pg_type t LEFT JOIN pg_range r ON r.rngtypid = t.oid
                """,
            )
        }

    def is_not_null(self, oid: int) -> bool:
        row = self._rows[oid]
        return bool(row.not_null) or (row.kind == "d" and self.is_not_null(row.base))

    def resolve(self, oid: int, modifier: int, declared: str | None = None) -> DataType:
        row = self._rows[oid]
        sql = declared or row.sql
        if row.kind == "d":
            base = self.resolve(row.base, row.modifier)
            return replace(base, conditions=base.conditions + tuple(row.conditions))
        inner = row.element or row.bound
        element = self.resolve(inner, modifier if row.element else -1) if inner else None
        if modifier < 0:
            return DataType(row.name, sql, labels=tuple(row.labels), element=element)
        if row.name == "numeric":
            # precision and scale share one number, see numerictypmodin() in Postgres
            packed = modifier - 4
            scale = ((packed & 0x7FF) ^ 1024) - 1024
            return DataType(row.name, sql, precision=packed >> 16 & 0xFFFF, scale=scale)
        length = modifier - 4 if row.name in ("varchar", "bpchar") else modifier
        return DataType(row.name, sql, length=length, labels=tuple(row.labels), element=element)


def _column(row: Any, types: _Types) -> Column:
    serial = row.default is not None and row.default.startswith("nextval(")
    return Column(
        number=row.number,
        name=row.name,
        type=types.resolve(row.type, row.modifier, row.declared),
        not_null=row.not_null or types.is_not_null(row.type),
        default=row.default,
        filled_by_server=row.by_server or serial,
    )


def _query(connection: Connection, sql: str) -> list[Any]:
    with connection.cursor(row_factory=namedtuple_row) as cursor:
        return cursor.execute(sql).fetchall()


def _group[Item](pairs: Iterable[tuple[int, Item]]) -> defaultdict[int, list[Item]]:
    groups: defaultdict[int, list[Item]] = defaultdict(list)
    for table, item in pairs:
        groups[table].append(item)
    return groups
