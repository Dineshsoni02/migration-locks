from collections.abc import Iterator

import pytest

from migration_locks.catalog import read_tables
from migration_locks.rows import Demands, Filled, fill
from migration_locks.sandbox import Connection, Sandbox

pytestmark = pytest.mark.docker

WANTED = 500

SCHEMA = """
CREATE TYPE plan AS ENUM ('free', 'team', 'big company');
CREATE DOMAIN share AS numeric(3,2) CHECK (VALUE BETWEEN 0 AND 1);
CREATE EXTENSION btree_gist;

CREATE TABLE tenants (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    slug varchar(12) NOT NULL UNIQUE CHECK (slug ~ '^[a-z]{5}$'),
    country char(2) NOT NULL CHECK (country ~ '^[A-Z]{2}$'),
    plan plan NOT NULL DEFAULT 'free',
    discount share
);
CREATE TABLE users (
    tenant_id bigint NOT NULL REFERENCES tenants,
    id uuid DEFAULT gen_random_uuid(),
    email text NOT NULL CHECK (email LIKE '%@%' AND char_length(email) <= 40),
    birthday date CHECK (birthday > '1920-01-01' AND birthday < '2010-01-01'),
    "Manager" uuid,
    PRIMARY KEY (tenant_id, id),
    UNIQUE (email),
    FOREIGN KEY (tenant_id, "Manager") REFERENCES users
);
CREATE TABLE projects (
    tenant_id bigint NOT NULL REFERENCES tenants,
    id serial,
    code text NOT NULL CHECK (code LIKE 'PRJ-%'),
    starts_at timestamptz NOT NULL,
    ends_at timestamptz CHECK (ends_at > starts_at),
    PRIMARY KEY (tenant_id, id)
);
CREATE TABLE members (
    tenant_id bigint NOT NULL,
    user_id uuid NOT NULL,
    project_id int NOT NULL,
    level smallint NOT NULL CHECK (level IN (1, 5, 10)),
    PRIMARY KEY (tenant_id, user_id, project_id),
    FOREIGN KEY (tenant_id, user_id) REFERENCES users,
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects
);
CREATE TABLE profiles (  -- one to one
    tenant_id bigint, user_id uuid, bio text, links text[], settings jsonb NOT NULL,
    PRIMARY KEY (tenant_id, user_id),
    FOREIGN KEY (tenant_id, user_id) REFERENCES users,
    CHECK (jsonb_typeof(settings) = 'object'),
    CHECK (num_nonnulls(bio, links) = 1)
);
CREATE TABLE bookings (
    room int NOT NULL, during tstzrange NOT NULL,
    EXCLUDE USING gist (room WITH =, during WITH &&)
);
CREATE TABLE settings (only_row boolean PRIMARY KEY DEFAULT true CHECK (only_row), note text);

CREATE TABLE events (
    id bigint GENERATED ALWAYS AS IDENTITY, at timestamptz NOT NULL, kind text NOT NULL,
    PRIMARY KEY (id, at, kind)
) PARTITION BY RANGE (at);
CREATE TABLE events_2024 PARTITION OF events FOR VALUES FROM ('2024-01-01') TO ('2025-01-01');
CREATE TABLE events_2025 PARTITION OF events FOR VALUES FROM ('2025-01-01') TO ('2026-01-01')
    PARTITION BY LIST (kind);
CREATE TABLE events_2025_clicks PARTITION OF events_2025 FOR VALUES IN ('click', 'tap');
CREATE TABLE events_2025_others PARTITION OF events_2025 DEFAULT;
CREATE TABLE messages (id bigint PRIMARY KEY, body text) PARTITION BY HASH (id);
CREATE TABLE messages_0 PARTITION OF messages FOR VALUES WITH (MODULUS 2, REMAINDER 0);
CREATE TABLE messages_1 PARTITION OF messages FOR VALUES WITH (MODULUS 2, REMAINDER 1);

CREATE TABLE lines (
    id int PRIMARY KEY, amount numeric(8,2) NOT NULL CHECK (amount > 0),
    tax numeric GENERATED ALWAYS AS (amount * 0.2) STORED
);
CREATE MATERIALIZED VIEW totals AS SELECT id % 100 AS part, sum(amount) FROM lines GROUP BY 1;
"""


@pytest.fixture(scope="module")
def filled(sandbox: Sandbox) -> Iterator[tuple[Connection, dict[str, int], Filled]]:
    with sandbox.copy("template1") as database, sandbox.connect(database) as connection:
        connection.execute(SCHEMA)
        tables = read_tables(connection)
        wanted = {oid: 50 if t.label == "tenants" else WANTED for oid, t in tables.items()}
        result = fill(connection, tables, wanted, Demands())
        yield connection, {table.label: oid for oid, table in tables.items()}, result


def test_every_table_gets_the_rows_that_fit(
    filled: tuple[Connection, dict[str, int], Filled],
) -> None:
    _, oids, result = filled
    rows = {label: result.rows[oid] for label, oid in oids.items()}

    assert rows == {
        **dict.fromkeys(rows, WANTED),
        "tenants": 50,
        "profiles": WANTED - 1,  # every user has one, except for the spare profile
        "events_2024": 166,
        "events_2025_clicks": 166,
        "events_2025_others": 166,
        "events_2025": 332,
        "events": 498,
        "messages_0": 250,
        "messages_1": 250,
        "settings": 1,
        "totals": 100,
    }
    assert [problem.split(":")[0] for problem in result.problems] == ["settings"]


def test_a_table_with_one_row_is_not_left_empty_by_chance(sandbox: Sandbox) -> None:
    """More than half of the candidates have both values or none, and are rejected."""
    with sandbox.copy("template1") as database, sandbox.connect(database) as connection:
        for number in range(30):
            check = "CHECK (num_nonnulls(a, b) = 1)"
            connection.execute(f"CREATE TABLE only_one_{number} (a int, b int, {check})")
        tables = read_tables(connection)
        result = fill(connection, tables, dict.fromkeys(tables, 1), Demands())
    assert result.problems == []
    assert set(result.rows.values()) == {1}


def test_the_reported_numbers_are_the_real_ones(
    filled: tuple[Connection, dict[str, int], Filled],
) -> None:
    connection, oids, result = filled
    for label, oid in oids.items():
        [count] = connection.execute(f"SELECT count(*) FROM {label}").fetchone() or [None]
        assert count == result.rows[oid], label


def test_foreign_keys_hold_although_their_triggers_were_off(
    filled: tuple[Connection, dict[str, int], Filled],
) -> None:
    connection, _, _ = filled
    keys = connection.execute(
        "SELECT conrelid::regclass::text, pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE contype = 'f' AND conparentid = 0"
    ).fetchall()
    assert len(keys) == 6
    for number, (table, definition) in enumerate(keys):
        connection.execute(f"ALTER TABLE {table} ADD CONSTRAINT again_{number} {definition}")


def test_the_spare_row_can_be_inserted(
    filled: tuple[Connection, dict[str, int], Filled],
) -> None:
    connection, oids, result = filled
    tables = read_tables(connection)
    for label, oid in oids.items():
        if label in ("settings", "totals") or oid not in result.spares:
            continue
        usual = tables[tables[oid].root or oid]
        columns = ", ".join(usual.column(number).name for number in result.spares[oid])
        values = ", ".join(result.spares[oid].values())
        with connection.transaction(force_rollback=True):
            connection.execute(f"INSERT INTO {usual.name} ({columns}) VALUES ({values})")
