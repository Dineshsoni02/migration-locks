import pytest

from migration_locks.catalog import read_tables
from migration_locks.sandbox import Sandbox
from migration_locks.values import Literals, expressions

TYPES = """
    smallint, integer, bigint, oid, numeric, numeric(10,2), numeric(3,3), real, double precision,
    money, text, varchar(3), varchar(40), char(2), name, citext, boolean, date, timestamp,
    timestamptz, time, timetz, interval, uuid, json, jsonb, bytea, inet, cidr, macaddr, bit(4),
    bit varying, tsvector, xml, hstore, ltree, point, integer[], text[], int4range, numrange,
    daterange, tstzrange, mood, mood[], positive, short_code
"""
CONDITIONS = ("x > 10 AND x < 20", "x IN ('2024-01-01', '2024-06-01', 'ORD-%', '^[A-Z]{2}$')")


@pytest.mark.docker
@pytest.mark.parametrize("distinct", [False, True])
def test_postgres_accepts_every_expression(sandbox: Sandbox, distinct: bool) -> None:
    declared = _split_types(TYPES)
    with sandbox.copy("template1") as database, sandbox.connect(database) as connection:
        for extension in ("citext", "hstore", "ltree"):
            connection.execute(f"CREATE EXTENSION {extension}")
        connection.execute("CREATE TYPE mood AS ENUM ('good', 'it''s fine')")
        connection.execute("CREATE DOMAIN positive AS int CHECK (VALUE > 0)")
        connection.execute("CREATE DOMAIN short_code AS varchar(6)")
        columns = ", ".join(f"c{number} {name}" for number, name in enumerate(declared))
        connection.execute(f"CREATE TABLE every_type ({columns})")
        [table] = read_tables(connection).values()
        assert len(table.columns) == len(declared)

        for column, name in zip(table.columns, declared, strict=True):
            found = expressions(column.type, distinct, Literals.find(CONDITIONS))
            assert found, name
            for expression in found:
                connection.execute(
                    f"SELECT ({expression.sql})::{column.type.sql} "
                    "FROM (SELECT i::bigint FROM generate_series(1, 300) AS g(i)) AS gen"
                )


def test_finds_the_constants_in_a_condition() -> None:
    found = Literals.find(["(age >= 18) AND (code ~ 'it''s') AND (at < '2024-01-01'::date)"])

    assert found.texts == ("18", "it's", "2024-01-01")
    assert found.numbers == ("18",)
    assert found.moments == ("2024-01-01",)


def _split_types(text: str) -> list[str]:
    names: list[str] = []
    for part in text.split(","):
        if names and names[-1].count("(") > names[-1].count(")"):
            names[-1] += f",{part}"
        else:
            names.append(part.strip())
    return names
