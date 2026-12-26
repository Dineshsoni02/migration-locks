"""Complete checks, from SQL text to a report."""

from collections.abc import Mapping

import pytest

from migration_locks import docker
from migration_locks.check import Request, run_check
from migration_locks.errors import InputError, NotPossibleError
from migration_locks.report import Growth, Report, Verdict
from migration_locks.sandbox import Sandbox

pytestmark = pytest.mark.docker

SCHEMA = """
CREATE TABLE users (id bigserial PRIMARY KEY, email text NOT NULL, name text);
CREATE TABLE orders (id bigserial PRIMARY KEY, user_id bigint NOT NULL, total int);
CREATE TABLE logs (id bigserial PRIMARY KEY, body text);
"""


def check(
    sandbox: Sandbox,
    migration: str,
    sizes: Mapping[str, int] | None = None,
    schema: str = SCHEMA,
    together: bool = False,
) -> Report:
    # The databases of a check have fixed names, so each needs a server of its own.
    with Sandbox(sandbox.version) as box:
        request = Request(schema, migration, sandbox.version, sizes or {}, together)
        return run_check(request, box, lambda message: None)


def test_the_main_path(sandbox: Sandbox) -> None:
    report = check(
        sandbox,
        """
        ALTER TABLE orders ADD COLUMN note text NOT NULL DEFAULT '';
        CREATE INDEX orders_user ON orders (user_id);
        ALTER TABLE orders ADD FOREIGN KEY (user_id) REFERENCES users;
        """,
        {"orders": 50_000_000, "users": 20_000},
    )
    column, index, key = report.steps
    assert [step.verdict for step in report.steps] == [Verdict.BRIEF, Verdict.LONG, Verdict.LONG]
    assert column.blocked() == {"orders": ["SELECT", "INSERT", "UPDATE"]}
    assert index.blocked() == {"orders": ["INSERT", "UPDATE"]}
    assert key.blocked() == {"orders": ["INSERT", "UPDATE"], "users": ["INSERT", "UPDATE"]}

    # The estimate is for 500 times as many rows as in the test.
    assert index.timing is not None
    assert index.timing.expected_ms is not None
    assert index.timing.expected_ms > 100 * max(index.timing.large_ms)

    assert [way.number for way in report.safer] == [2, 3]
    assert report.has_same_result
    for way in report.safer:
        assert way.steps
        assert all(step.verdict in (Verdict.CLEAR, Verdict.BRIEF) for step in way.steps)

    sizes = {size.label: (size.small, size.large, size.yours) for size in report.sizes}
    assert sizes == {
        "users": (10_000, 20_000, 20_000),
        "orders": (10_000, 100_000, 50_000_000),
    }
    assert report.notes == (
        "Statement 3 only works if every orders.user_id exists in users. "
        "The generated rows were made to fit. Yours are not checked.",
    )


def test_a_lock_that_ends_before_the_statement_can_still_grow_with_the_table(
    sandbox: Sandbox,
) -> None:
    """Most of the time goes to ANALYZE here, or to the tables of Postgres itself."""
    report = check(sandbox, "VACUUM (FULL, ANALYZE) orders; VACUUM FULL")
    one_table, all_tables = report.steps
    everything = ["SELECT", "INSERT", "UPDATE"]
    assert one_table.blocked() == {"orders": everything}
    assert all_tables.blocked() == dict.fromkeys(("users", "orders", "logs"), everything)
    assert one_table.verdict == all_tables.verdict == Verdict.LONG
    for way in report.safer:
        assert all(step.verdict in (Verdict.CLEAR, Verdict.BRIEF) for step in way.steps)


def test_a_migration_that_fails_halfway(sandbox: Sandbox) -> None:
    report = check(
        sandbox,
        """
        ALTER TABLE users ADD COLUMN a int;
        CREATE UNIQUE INDEX CONCURRENTLY always_the_same ON users ((1));
        DROP TABLE logs;
        """,
    )
    first, failed, never = report.steps
    assert first.evidence is not None
    assert failed.failure is not None
    assert failed.failure.kept_until == 1
    assert failed.failure.invalid_indexes == ("always_the_same",)
    assert (never.has_run, never.sql) == (False, "DROP TABLE logs")
    assert report.verdict == Verdict.FAILED


def test_rows_are_made_to_fit_and_the_report_says_so(sandbox: Sandbox) -> None:
    report = check(
        sandbox,
        """
        ALTER TABLE users ALTER COLUMN name SET NOT NULL;
        ALTER TABLE users ADD UNIQUE (email);
        ALTER TABLE orders ADD CHECK (total > 100);
        """,
        dict.fromkeys(("users", "orders"), 2000),
    )
    assert not any(step.failure for step in report.steps)
    assumed = "\n".join(report.notes)
    assert "Statement 1 only works if users.name contains no NULL" in assumed
    assert "Statement 2 only works if no two rows of users have the same email" in assumed
    assert "Statement 3 only works if all rows of orders meet" in assumed


def test_without_a_transaction_for_all_safer_statements_keep_their_settings(
    sandbox: Sandbox,
) -> None:
    report = check(
        sandbox,
        """
        BEGIN;
        SET LOCAL lock_timeout = '2s';
        ALTER TABLE users ADD COLUMN a int;
        UPDATE users SET a = 1;
        COMMIT;
        """,
    )
    assert [step.is_setting for step in report.steps] == [True, True, False, False, True]
    assert report.steps[2].queue is not None
    assert report.steps[2].queue.lock_timeout == "2s"
    # The UPDATE itself only blocks other updates, but the lock of statement 3 is still held.
    assert report.steps[3].blocked() == {"users": ["SELECT", "INSERT", "UPDATE"]}
    [way] = report.safer
    assert way.number == 4
    [batches] = way.steps
    # It depends on luck whether another UPDATE comes along while its row is being changed.
    assert batches.blocked() in ({}, {"users": ["UPDATE"]})


@pytest.mark.parametrize(
    ("schema", "migration", "sizes", "message"),
    [
        (SCHEMA, "-- nothing", {}, "no statement"),
        (SCHEMA, "DROP TABLE a", {"order": 5}, "There is no table order in the schema. It has: "),
        ("CREATE TABLE a (b int);\nCREATE TABLE a ();", "DROP TABLE a", {}, "Line 2: relation"),
        ("CREATE EXTENSION postgis;", "SELECT 1", {}, "only has the extensions that come with"),
    ],
)
def test_wrong_input_is_explained(
    sandbox: Sandbox, schema: str, migration: str, sizes: dict[str, int], message: str
) -> None:
    with pytest.raises(InputError, match=message):
        check(sandbox, migration, sizes, schema)


def test_a_server_that_dies_is_explained(sandbox: Sandbox) -> None:
    with Sandbox(sandbox.version) as box:

        def kill_it(message: str) -> None:
            if message.startswith("Statement 1 of 1"):
                docker.run("kill", box.name)

        request = Request(SCHEMA, "DROP TABLE logs", sandbox.version)
        with pytest.raises(NotPossibleError, match="The check could not be finished: "):
            run_check(request, box, kill_it)


def test_loads_a_dump_with_roles_that_do_not_exist_here(sandbox: Sandbox) -> None:
    dump = r"""
    \restrict abc
    SET statement_timeout = 0;
    SELECT pg_catalog.set_config('search_path', '', false);
    CREATE TABLE public.items (id integer NOT NULL, name text);
    ALTER TABLE public.items OWNER TO "some app";
    CREATE SEQUENCE public.items_id_seq AS integer START WITH 1;
    ALTER SEQUENCE public.items_id_seq OWNER TO "some app";
    ALTER SEQUENCE public.items_id_seq OWNED BY public.items.id;
    ALTER TABLE ONLY public.items
        ALTER COLUMN id SET DEFAULT nextval('public.items_id_seq'::regclass);
    ALTER TABLE ONLY public.items ADD CONSTRAINT items_pkey PRIMARY KEY (id);
    GRANT SELECT ON TABLE public.items TO reader;
    \unrestrict abc
    """
    report = check(sandbox, "ALTER TABLE items DROP COLUMN name", {"items": 10_000}, dump)
    [step] = report.steps
    assert step.verdict == Verdict.BRIEF
    assert step.timing is not None
    assert step.timing.growth != Growth.GROWS  # the times of a busy computer can scatter
