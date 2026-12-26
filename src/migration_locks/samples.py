"""Decides how many rows each table gets and prepares two filled databases."""

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass

from migration_locks.catalog import Table, read_tables
from migration_locks.rows import Demands, fill
from migration_locks.sandbox import Sandbox

SMALL, LARGE = 10_000, 100_000
USUAL_ROWS = 1_000_000  # of a real table about which nothing was said

_MOST_ROWS = 5 * LARGE  # of all tables together
_UNUSED = 100  # rows for a table that the migration doesn't use


class UnknownTableError(ValueError):
    """A size was given for a table that isn't in the schema."""


@dataclass(frozen=True)
class Sample:
    """A filled database, with the number of rows and one spare row by table."""

    database: str
    rows: Mapping[int, int]
    spares: Mapping[int, Mapping[int, str]]
    problems: tuple[str, ...]


def real_sizes(tables: Mapping[int, Table], given: Mapping[str, int]) -> dict[int, int]:
    """Return the size of every real table. A partition gets its share of the whole."""
    by_name = {_plain(table.label): oid for oid, table in tables.items()}
    unknown = [name for name in given if _plain(name) not in by_name]
    if unknown:
        known = ", ".join(table.label for table in tables.values() if table.root is None)
        raise UnknownTableError(f"There is no table {unknown[0]} in the schema. It has: {known}")
    sizes = {by_name[_plain(name)]: rows for name, rows in given.items()}
    for oid, table in tables.items():
        parts = sum(other.root == table.root and other.kind == "table" for other in tables.values())
        whole = sizes.get(table.root or oid, USUAL_ROWS)
        sizes.setdefault(oid, whole // parts if table.root and table.kind == "table" else whole)
    return sizes


def plan_rows(
    tables: Mapping[int, Table], used: Collection[int], sizes: Mapping[int, int], most: int
) -> dict[int, int]:
    """Give many rows to the tables the migration uses and to those they point to."""
    roots = {oid: table for oid, table in tables.items() if table.root is None}
    needed = _with_parents(tables, used)
    wanted = {oid: min(sizes[oid], most if oid in needed else _UNUSED) for oid in roots}
    share = min(_MOST_ROWS * most / LARGE / max(sum(wanted.values()), 1), 1)
    return {oid: max(int(rows * share), 1) for oid, rows in wanted.items()}


def prepare(
    sandbox: Sandbox, template: str, database: str, rows: Mapping[int, int], demands: Demands
) -> Sample:
    sandbox.create(database, template)
    with sandbox.connect(database) as connection:
        filled = fill(connection, read_tables(connection), rows, demands)
    return Sample(database, filled.rows, filled.spares, tuple(filled.problems))


def _with_parents(tables: Mapping[int, Table], used: Iterable[int]) -> set[int]:
    waiting = [tables[oid].root or oid for oid in used if oid in tables]
    found: set[int] = set()
    while waiting:
        oid = waiting.pop()
        if oid not in found:
            found.add(oid)
            targets = (key.target for key in tables[oid].foreign_keys)
            waiting += [tables[target].root or target for target in targets]
    return found


def _plain(name: str) -> str:
    return name.replace('"', "").removeprefix("public.").lower()
