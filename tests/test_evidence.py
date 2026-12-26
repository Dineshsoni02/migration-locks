"""What is observed when real statements run on Postgres 15 and 19."""

import contextlib
import time
from collections.abc import Iterator, Sequence
from statistics import median

import pytest

from migration_locks.catalog import read_tables
from migration_locks.evidence import Scene, observe, queue_up
from migration_locks.migration import Migration, rehearse
from migration_locks.observer import Observer, Watch
from migration_locks.report import BLOCKED, Evidence, Outcome, Queue
from migration_locks.rows import Demands
from migration_locks.samples import prepare
from migration_locks.sandbox import Sandbox
from migration_locks.sqltext import split
from migration_locks.traffic import Probe, Traffic

pytestmark = pytest.mark.docker

SCHEMA = """
CREATE TABLE users (id bigserial PRIMARY KEY, email text NOT NULL, name text);
CREATE TABLE orders (
    id bigserial PRIMARY KEY,
    user_id bigint NOT NULL REFERENCES users,
    status text NOT NULL
);
CREATE INDEX orders_status ON orders (status);
CREATE TABLE notes (id bigserial PRIMARY KEY, body text);
CREATE TABLE events (id bigint NOT NULL, at date NOT NULL, kind text) PARTITION BY RANGE (at);
CREATE TABLE events_2024 PARTITION OF events FOR VALUES FROM ('2024-01-01') TO ('2025-01-01');
CREATE TABLE events_2025 PARTITION OF events FOR VALUES FROM ('2025-01-01') TO ('2026-01-01');
CREATE MATERIALIZED VIEW totals AS SELECT user_id, count(*) FROM orders GROUP BY user_id;
"""
WRITES = ("INSERT", "UPDATE")
ALL = ("SELECT", *WRITES)


@pytest.fixture(scope="module")
def scene(sandbox: Sandbox) -> Scene:
    sandbox.create("evidence_empty")
    with sandbox.connect("evidence_empty") as connection:
        connection.execute(SCHEMA)
        tables = read_tables(connection)
    rows = {oid: 3000 for oid, table in tables.items() if table.root is None}
    # VACUUM FULL has to take long enough for every kind of query to come along.
    rows |= {oid: 40_000 for oid, table in tables.items() if table.label == "users"}
    sample = prepare(sandbox, "evidence_empty", "evidence", rows, Demands())
    assert sample.problems == ()
    return Scene(sample.database, frozenset(tables), sample.spares)


@pytest.fixture(scope="module")
def observer(sandbox: Sandbox) -> Iterator[Observer]:
    with Observer(sandbox) as observer:
        yield observer


def plan(observer: Observer, scene: Scene, sql: str, together: bool = False) -> Migration:
    sandbox = observer.sandbox
    with sandbox.copy(scene.database) as copy, sandbox.connect(copy) as connection:
        migration, failure = rehearse(connection, split(sql), together)
    assert failure is None
    return migration


def watch(observer: Observer, scene: Scene, sql: str, together: bool = False) -> list[Evidence]:
    migration = plan(observer, scene, sql, together)
    found = observer.repeat_if_doubtful(
        lambda: observe(observer, scene, migration, lambda step: None)
    )
    return [evidence for evidence in found if evidence]


def queue(observer: Observer, scene: Scene, sql: str) -> list[Queue]:
    migration = plan(observer, scene, sql)
    return [q for q in queue_up(observer, scene, migration, lambda step: None) if q]


def blocked(evidence: Evidence, outcome: Outcome = Outcome.WAITS) -> set[tuple[str, str]]:
    return {(e.action, e.table) for e in evidence.effects if e.outcome == outcome}


def on(table: str, actions: tuple[str, ...]) -> set[tuple[str, str]]:
    return {(action, table) for action in actions}


def locks(evidence: Evidence) -> dict[str, str]:
    """Return the strongest lock by relation."""
    return {lock.relation: lock.mode for lock in reversed(evidence.locks)}


def test_adding_a_column_also_blocks_inserts_into_a_table_that_points_to_it(
    observer: Observer, scene: Scene
) -> None:
    [evidence] = watch(observer, scene, "ALTER TABLE users ADD COLUMN phone text")
    assert locks(evidence)["users"] == "ACCESS EXCLUSIVE"
    assert blocked(evidence) == {*on("users", ALL), ("INSERT", "orders")}
    [insert] = [e for e in evidence.effects if (e.action, e.table) == ("INSERT", "orders")]
    assert insert.waits_for == "users"


def test_an_ordinary_index_blocks_writes_and_a_concurrent_one_nothing(
    observer: Observer, scene: Scene
) -> None:
    ordinary, concurrent = watch(
        observer,
        scene,
        "CREATE INDEX a ON orders (user_id); CREATE INDEX CONCURRENTLY b ON orders (user_id)",
    )
    assert locks(ordinary)["orders"] == "SHARE"
    assert blocked(ordinary) == on("orders", WRITES)
    assert locks(concurrent)["orders"] == "SHARE UPDATE EXCLUSIVE"
    assert blocked(concurrent) == blocked(concurrent, Outcome.UNKNOWN) == set()


def test_a_foreign_key_locks_both_tables(observer: Observer, scene: Scene) -> None:
    [evidence] = watch(
        observer, scene, "ALTER TABLE notes ADD FOREIGN KEY (id) REFERENCES users NOT VALID"
    )
    assert locks(evidence)["notes"] == locks(evidence)["users"] == "SHARE ROW EXCLUSIVE"
    assert blocked(evidence) == {*on("notes", WRITES), *on("users", WRITES)}


def test_dropping_a_table_locks_the_one_it_points_to(observer: Observer, scene: Scene) -> None:
    [_, evidence] = watch(observer, scene, "DROP MATERIALIZED VIEW totals; DROP TABLE orders")
    assert locks(evidence)["users"] == "ACCESS EXCLUSIVE"
    assert blocked(evidence) == {*on("orders", ALL), *on("users", ALL)}


def test_a_lock_on_one_partition_leaves_the_others_alone(observer: Observer, scene: Scene) -> None:
    [evidence] = watch(observer, scene, "CREATE INDEX ON events_2024 (kind)")
    assert ("INSERT", "events_2024") in blocked(evidence)
    assert not on("events_2025", ALL) & blocked(evidence)
    # An UPDATE of the whole table can touch every partition, so it waits as well.
    assert ("UPDATE", "events") in blocked(evidence)
    assert ("SELECT", "events") not in blocked(evidence)


def test_a_very_short_lock_is_reported_whether_or_not_a_query_hits_it(
    observer: Observer, scene: Scene
) -> None:
    seen = 0
    for _ in range(5):
        [evidence] = watch(
            observer, scene, "ALTER TABLE events DETACH PARTITION events_2024 CONCURRENTLY"
        )
        if locks(evidence).get("events_2024") == "ACCESS EXCLUSIVE":
            seen += 1
            outcomes = {e.action: e.outcome for e in evidence.effects if e.table == "events_2024"}
            assert set(outcomes) == set(ALL)
            assert set(outcomes.values()) <= set(BLOCKED)
    # It lasts for 0.7 ms. With two processors for five busy sessions, 1 of 60 looks missed it.
    assert seen >= 3


def test_an_update_blocks_updates_of_the_rows_it_changes(observer: Observer, scene: Scene) -> None:
    [evidence] = watch(observer, scene, "UPDATE notes SET body = 'x' WHERE id BETWEEN 90 AND 95")
    assert blocked(evidence) == {("UPDATE", "notes")}
    [update] = [e for e in evidence.effects if (e.action, e.table) == ("UPDATE", "notes")]
    assert update.waits_for == "the rows it changes"


def test_refreshing_a_view_blocks_reading_it(observer: Observer, scene: Scene) -> None:
    [evidence] = watch(observer, scene, "REFRESH MATERIALIZED VIEW totals")
    assert blocked(evidence) == {("SELECT", "totals")}
    assert evidence.rewritten == ("totals",)


def test_finds_rewritten_and_emptied_tables(observer: Observer, scene: Scene) -> None:
    any_length, shorter, truncate, full = watch(
        observer,
        scene,
        """
        ALTER TABLE orders ALTER COLUMN status TYPE varchar;
        ALTER TABLE orders ALTER COLUMN status TYPE varchar(40);
        TRUNCATE notes;
        VACUUM FULL users;
        """,
    )
    assert any_length.rewritten == any_length.emptied == ()
    assert shorter.rewritten == ("orders", "orders_pkey", "orders_status")
    assert (truncate.rewritten, truncate.emptied) == ((), ("notes",))
    assert full.rewritten == ("users", "users_pkey")
    assert blocked(full) >= on("users", ALL)


def test_a_lock_stays_until_the_end_of_the_transaction(observer: Observer, scene: Scene) -> None:
    script = "ALTER TABLE notes ADD COLUMN size int; UPDATE notes SET size = 1"
    _, together = watch(observer, scene, script, together=True)
    _, apart = watch(observer, scene, script)
    assert blocked(together) == on("notes", ALL)
    assert [lock.taken_by for lock in together.locks if lock.relation == "notes"] == [1]
    assert blocked(apart) == {("UPDATE", "notes")}


def test_sees_locks_that_are_held_for_less_than_a_millisecond(
    observer: Observer, scene: Scene
) -> None:
    sandbox = observer.sandbox
    with sandbox.copy(scene.database) as copy, sandbox.connect(copy) as connection:
        connection.execute(
            "DO $$ BEGIN FOR n IN 1 .. 20 LOOP EXECUTE 'CREATE TABLE t' || n || '()'; "
            "END LOOP; END $$"
        )
        seen = []
        for _ in range(3):
            with observer.watching_locks([connection.info.backend_pid]) as watch:
                connection.execute(
                    """
                    DO $$ DECLARE began timestamptz; BEGIN
                        FOR n IN 1 .. 20 LOOP
                            EXECUTE 'LOCK TABLE t' || n;
                            began := clock_timestamp();
                            WHILE clock_timestamp() < began + interval '0.7 ms' LOOP END LOOP;
                            COMMIT;
                        END LOOP;
                    END $$
                    """
                )
            seen.append(len({s.relation for s in watch.seen if s.mode == "ACCESS EXCLUSIVE"}))
    # A busy computer can hold up the observer for some milliseconds, but hardly every time.
    assert max(seen) >= 17


def test_a_run_is_repeated_if_the_observer_was_held_up(
    observer: Observer, scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a busy computer it sometimes gets no processor time while a statement runs."""
    watching, disturbed = observer.watching_locks, iter([True])

    @contextlib.contextmanager
    def watching_locks(pids: Sequence[int]) -> Iterator[Watch]:
        with watching(pids) as watch:
            yield watch
        if next(disturbed, False):
            watch.seen.clear()
            watch.gaps.append((0, float("inf")))

    monkeypatch.setattr(observer, "watching_locks", watching_locks)
    [evidence] = watch(observer, scene, "VACUUM FULL users")
    assert locks(evidence)["users"] == "ACCESS EXCLUSIVE"


def test_the_observer_reports_when_it_did_not_look(observer: Observer) -> None:
    def watch_nobody() -> Watch:
        with observer.watching_clock(), observer.watching_locks([]) as watch:
            time.sleep(1.2)  # after the first second there is a pause between two looks
        return watch

    watch = observer.repeat_if_doubtful(watch_nobody)
    pauses = [last - first for first, last in watch.gaps]
    assert len(pauses) > 20
    assert 0.001 < median(pauses) < 0.02


def test_traffic_can_always_be_stopped(observer: Observer, scene: Scene) -> None:
    """A cancel can arrive together with a lock timeout, and then Postgres forgets it."""
    sandbox = observer.sandbox
    with sandbox.copy(scene.database) as copy, sandbox.connect(copy) as connection:
        wanted = [Probe("SELECT", 1, "SELECT FROM notes"), Probe("INSERT", 1, "LOCK notes")]
        traffic = Traffic(sandbox, copy)
        connection.execute("BEGIN; LOCK TABLE notes")
        for _ in range(100):
            traffic.start(wanted, patience_ms=1)
            traffic.wait_for_round(after=0.1)
            assert all(attempt.gave_up for attempt in traffic.stop(observer))
        traffic.close()


def test_a_transaction_in_the_script_is_watched_as_well(observer: Observer, scene: Scene) -> None:
    script = "BEGIN; ALTER TABLE notes ADD COLUMN size int; ANALYZE notes; COMMIT"
    alter, analyze = watch(observer, scene, script)
    assert blocked(alter) == blocked(analyze) == on("notes", ALL)


def test_everybody_queues_behind_a_statement_that_waits(observer: Observer, scene: Scene) -> None:
    column, index, concurrent, analyze = queue(
        observer,
        scene,
        """
        ALTER TABLE notes ADD COLUMN size int;
        SET lock_timeout = '3s';
        CREATE INDEX ON notes (body);
        CREATE INDEX CONCURRENTLY ON notes (size);
        ANALYZE notes;
        """,
    )
    assert column == Queue(
        True, "0", (("notes", "SELECT"), ("notes", "INSERT"), ("notes", "UPDATE"))
    )
    assert index == Queue(True, "3s", (("notes", "INSERT"), ("notes", "UPDATE")))
    assert concurrent == Queue(True, "3s", ())
    assert analyze == Queue(False, "3s", ())
