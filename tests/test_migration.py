"""How a script is run: one by one, in one transaction, or as the script itself says."""

from collections.abc import Iterator

import pytest

from migration_locks.migration import Failure, Migration, rehearse
from migration_locks.sandbox import Connection, Sandbox
from migration_locks.sqltext import split

pytestmark = pytest.mark.docker


@pytest.fixture
def connection(sandbox: Sandbox) -> Iterator[Connection]:
    with sandbox.copy("template1") as database, sandbox.connect(database) as connection:
        connection.execute(
            """
            CREATE TABLE users (id int PRIMARY KEY, name text);
            CREATE TABLE orders (id int PRIMARY KEY, user_id int);
            INSERT INTO users VALUES (1, 'a'), (2, 'a');
            INSERT INTO orders VALUES (1, 1), (2, 3);
            """
        )
        yield connection


def run(connection: Connection, sql: str, together: bool = False) -> tuple[Migration, Failure]:
    migration, failure = rehearse(connection, split(sql), together)
    assert failure is not None
    return migration, failure


def columns(connection: Connection, table: str) -> list[str]:
    found = connection.execute(
        "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0", [table]
    )
    return [name for (name,) in found]


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE INDEX CONCURRENTLY ON users (name)",
        "VACUUM users",
        "REINDEX TABLE CONCURRENTLY users",
        "DO $$ BEGIN UPDATE users SET name = 'b'; COMMIT; END $$",
    ],
)
def test_notices_which_statements_need_to_run_alone(connection: Connection, sql: str) -> None:
    script = f"ALTER TABLE users ADD COLUMN a int; {sql}; DROP TABLE orders"
    migration, failure = rehearse(connection, split(script), False)
    assert failure is None
    assert [step.runs_alone for step in migration.steps] == [False, True, False]


def test_such_a_statement_fails_if_everything_runs_in_one_transaction(
    connection: Connection,
) -> None:
    script = "ALTER TABLE users ADD COLUMN a int; CREATE INDEX CONCURRENTLY ON users (name)"
    _, failure = run(connection, script, together=True)
    assert (failure.number, failure.kept_until) == (2, 0)
    assert "cannot run inside a transaction block" in failure.message
    assert columns(connection, "users") == ["id", "name"]


def test_statements_before_a_failure_stay(connection: Connection) -> None:
    script = """
    ALTER TABLE users ADD COLUMN a int;
    ALTER TABLE users ADD COLUMN b int;
    ALTER TABLE orders ADD FOREIGN KEY (user_id) REFERENCES users;
    DROP TABLE users;
    """
    migration, failure = run(connection, script)
    assert (failure.number, failure.kept_until) == (3, 2)
    assert "violates foreign key constraint" in failure.message
    assert "user_id" in failure.detail
    assert len(migration.steps) == 3
    assert columns(connection, "users") == ["id", "name", "a", "b"]


def test_a_transaction_in_the_script_is_undone_as_a_whole(connection: Connection) -> None:
    script = """
    ALTER TABLE users ADD COLUMN a int;
    BEGIN;
    ALTER TABLE users ADD COLUMN b int;
    ALTER TABLE users ADD UNIQUE (name);
    COMMIT;
    """
    _, failure = run(connection, script)
    assert (failure.number, failure.kept_until) == (4, 1)
    assert columns(connection, "users") == ["id", "name", "a"]


def test_a_failed_concurrent_index_stays_and_is_reported(connection: Connection) -> None:
    _, failure = run(connection, "CREATE UNIQUE INDEX CONCURRENTLY users_name ON users (name)")
    assert failure.invalid_indexes == ("users_name",)


def test_a_deferred_constraint_can_fail_at_the_very_end(connection: Connection) -> None:
    script = """
    ALTER TABLE users ADD UNIQUE (name) DEFERRABLE INITIALLY DEFERRED;
    INSERT INTO users VALUES (3, 'c'), (4, 'c');
    """
    connection.execute("UPDATE users SET name = id")
    _, failure = run(connection, script, together=True)
    assert (failure.number, failure.sqlstate, failure.kept_until) == (2, "23505", 0)
