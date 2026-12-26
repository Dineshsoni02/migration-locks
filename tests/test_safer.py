"""A safer way has to do the same as the statement that it replaces."""

import pytest

from migration_locks.catalog import describe_schema, read_relations
from migration_locks.effects import find_new_files
from migration_locks.migration import rehearse
from migration_locks.safer import Recorder, Way, find_way
from migration_locks.sandbox import Sandbox
from migration_locks.sqltext import split

pytestmark = pytest.mark.docker

SCHEMA = """
CREATE TABLE users (id bigserial PRIMARY KEY, email text NOT NULL, name text, code int);
CREATE TABLE orders (
    id bigserial PRIMARY KEY,
    user_id bigint,
    status text,
    total numeric(10, 2) NOT NULL
);
CREATE TABLE no_key (a int, b text);
CREATE MATERIALIZED VIEW totals AS SELECT user_id, sum(total) FROM orders GROUP BY user_id;
CREATE UNIQUE INDEX totals_user ON totals (user_id);
CREATE MATERIALIZED VIEW without_key AS SELECT user_id FROM orders;
CREATE SCHEMA billing;
CREATE TABLE billing.invoices (id uuid PRIMARY KEY, order_id bigint, paid boolean);
CREATE TABLE events (id bigint, at date NOT NULL, note text) PARTITION BY RANGE (at);
CREATE TABLE events_24 PARTITION OF events FOR VALUES FROM ('2024-01-01') TO ('2025-01-01');
CREATE TABLE events_25 PARTITION OF events FOR VALUES FROM ('2025-01-01') TO ('2026-01-01')
    PARTITION BY LIST (id);
CREATE TABLE events_25_a PARTITION OF events_25 FOR VALUES IN (1, 2, 3);
CREATE TABLE events_25_b PARTITION OF events_25 DEFAULT;
CREATE TABLE events_26 (id bigint, at date NOT NULL, note text);

INSERT INTO users SELECT n, 'mail ' || n, 'name', n FROM generate_series(1, 30) n;
INSERT INTO orders SELECT n, n % 30 + 1, 'new', n FROM generate_series(1, 2500) n;
INSERT INTO no_key SELECT n, n FROM generate_series(1, 9) n;
INSERT INTO billing.invoices SELECT gen_random_uuid(), n, false FROM generate_series(1, 9) n;
INSERT INTO events SELECT n, date '2024-06-01' + n * 30, 'note' FROM generate_series(1, 12) n;
INSERT INTO events_26 VALUES (1, '2026-06-01', 'note');
"""

REWRITTEN = [
    "CREATE INDEX orders_user ON orders (user_id)",
    "CREATE INDEX ON orders (user_id) WHERE status = 'new'",
    "CREATE UNIQUE INDEX IF NOT EXISTS u ON users (email)",
    "CREATE INDEX events_note ON events (note)",
    "CREATE INDEX ON ONLY events_24 USING btree (note, id)",
    "ALTER TABLE orders ADD CONSTRAINT o FOREIGN KEY (user_id) REFERENCES users ON DELETE CASCADE",
    "ALTER TABLE orders ADD FOREIGN KEY (user_id) REFERENCES users, ADD CHECK (total > 0), "
    "ADD COLUMN x int DEFAULT 5",
    "ALTER TABLE billing.invoices ADD CONSTRAINT o FOREIGN KEY (order_id) REFERENCES orders",
    "ALTER TABLE events ADD CONSTRAINT note_ok CHECK (note <> 'x')",
    "ALTER TABLE ONLY orders ALTER COLUMN status SET NOT NULL",
    "ALTER TABLE orders ALTER status SET NOT NULL, ALTER COLUMN user_id SET NOT NULL",
    "ALTER TABLE events ALTER COLUMN note SET NOT NULL",
    "ALTER TABLE users ADD UNIQUE (email)",
    "ALTER TABLE users ADD CONSTRAINT users_c UNIQUE NULLS NOT DISTINCT (code, email)",
    "ALTER TABLE no_key ADD PRIMARY KEY (a)",
    "ALTER TABLE orders ADD COLUMN buyer bigint REFERENCES users (id) ON DELETE SET NULL",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS ref uuid NOT NULL DEFAULT gen_random_uuid()",
    "ALTER TABLE orders ADD ref uuid DEFAULT gen_random_uuid() "
    "CONSTRAINT ref_ok CHECK (ref IS NOT NULL) UNIQUE",
    "ALTER TABLE events ATTACH PARTITION events_26 "
    "FOR VALUES FROM ('2026-01-01') TO ('2027-01-01')",
    "REINDEX TABLE orders",
    "REINDEX (VERBOSE) INDEX orders_pkey",
    "REFRESH MATERIALIZED VIEW totals",
    "UPDATE orders SET status = 'done' WHERE status = 'new' OR status IS NULL",
    "UPDATE billing.invoices SET paid = true",
    "DELETE FROM orders WHERE total < 2000",
]
ONLY_ADVICE = [
    "ALTER TABLE users ADD COLUMN n bigserial",
    "ALTER TABLE orders ALTER COLUMN id TYPE numeric",
    "REFRESH MATERIALIZED VIEW without_key",
    "UPDATE no_key SET b = 'x'",
    "UPDATE orders o SET total = 1",
]
REPACKED = [
    "VACUUM FULL orders",
    "VACUUM (FULL, ANALYZE) orders",
    "CLUSTER orders USING orders_pkey",
]


@pytest.fixture(scope="module")
def database(sandbox: Sandbox) -> str:
    sandbox.create("safer")
    with sandbox.connect("safer") as connection:
        connection.execute(SCHEMA)
    return "safer"


def contents(sandbox: Sandbox, database: str, statements: list[str]) -> tuple[object, object, Way]:
    """Run statements, and return the schema, the rows and the safer way for the first one."""
    with sandbox.copy(database) as copy, sandbox.connect(copy) as connection:
        before, recorder = read_relations(connection), Recorder(connection)
        script = [split(text)[0] for text in statements]
        migration, failure = rehearse(connection, script, False, recorder.look)
        assert failure is None
        rewritten, _ = find_new_files(before, read_relations(connection))
        step = migration.steps[0]
        way = find_way(step, recorder.changes[1], sandbox.version, bool(rewritten))
        rows = connection.execute(
            "SELECT (SELECT array_agg((status, total) ORDER BY id) FROM orders),"
            " (SELECT array_agg(paid) FROM billing.invoices)"
        ).fetchone()
        return describe_schema(connection), rows, way or Way("", "")


@pytest.mark.parametrize("sql", REWRITTEN)
def test_ends_with_the_same_schema_and_the_same_rows(
    sandbox: Sandbox, database: str, sql: str
) -> None:
    schema, rows, way = contents(sandbox, database, [sql])
    assert way.statements
    safer_schema, safer_rows, _ = contents(sandbox, database, list(way.statements))
    assert safer_schema == schema
    assert safer_rows == rows


@pytest.mark.parametrize("sql", ONLY_ADVICE)
def test_gives_advice_if_somebody_has_to_decide(sandbox: Sandbox, database: str, sql: str) -> None:
    _, _, way = contents(sandbox, database, [sql])
    assert way.title
    assert way.statements == ()


@pytest.mark.parametrize("sql", REPACKED)
def test_uses_repack_as_soon_as_postgres_has_it(sandbox: Sandbox, database: str, sql: str) -> None:
    schema, _, way = contents(sandbox, database, [sql])
    if sandbox.version < 19:
        assert way.statements == ()
        assert "pg_repack" in way.cost
    else:
        assert contents(sandbox, database, list(way.statements))[0] == schema
        assert "REPACK" in way.statements[0]


def test_a_required_column_goes_through_a_constraint(sandbox: Sandbox, database: str) -> None:
    _, _, way = contents(sandbox, database, ["ALTER TABLE users ALTER COLUMN name SET NOT NULL"])
    if sandbox.version < 18:
        assert way.statements == (
            "ALTER TABLE users ADD CONSTRAINT users_name_not_null "
            "CHECK (name IS NOT NULL) NOT VALID",
            "ALTER TABLE users VALIDATE CONSTRAINT users_name_not_null",
            "ALTER TABLE users ALTER COLUMN name SET NOT NULL",
            "ALTER TABLE users DROP CONSTRAINT users_name_not_null",
        )
    else:
        assert way.statements == (
            "ALTER TABLE users ADD CONSTRAINT users_name_not_null NOT NULL name NOT VALID",
            "ALTER TABLE users VALIDATE CONSTRAINT users_name_not_null",
        )
