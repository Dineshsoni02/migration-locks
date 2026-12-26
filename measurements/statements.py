"""Common statements, and the lock level that the official documentation states for them.

Every claim carries the sentence it rests on. quotes.py checks that the sentences are really
there, for the oldest and the newest supported version.
"""

from dataclasses import dataclass

VERSIONS = (15, 19)

SCHEMA = """
CREATE TABLE users (id bigserial PRIMARY KEY, email text NOT NULL);
CREATE TABLE orders (
    id bigserial PRIMARY KEY,
    user_id bigint NOT NULL,
    status text NOT NULL,
    total numeric(10, 2)
);
CREATE INDEX orders_status ON orders (status);
CREATE TABLE items (id bigserial PRIMARY KEY, order_id bigint NOT NULL REFERENCES orders);
CREATE TABLE notes (id bigserial PRIMARY KEY, body text);
CREATE FUNCTION touch() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$;
CREATE TRIGGER touched BEFORE UPDATE ON notes FOR EACH ROW EXECUTE FUNCTION touch();
CREATE MATERIALIZED VIEW totals AS SELECT status, count(*) FROM orders GROUP BY status;
CREATE UNIQUE INDEX totals_status ON totals (status);
CREATE TABLE events (id bigint NOT NULL, at date NOT NULL) PARTITION BY RANGE (at);
CREATE TABLE events_2025 PARTITION OF events FOR VALUES FROM ('2025-01-01') TO ('2026-01-01');
CREATE TABLE events_2026 PARTITION OF events FOR VALUES FROM ('2026-01-01') TO ('2027-01-01');
CREATE TABLE events_2027 (
    id bigint NOT NULL,
    at date NOT NULL CHECK (at >= '2027-01-01' AND at < '2028-01-01')
);
"""
ROWS = 20_000

SHARE_UPDATE, SHARE, SHARE_ROW = "SHARE UPDATE EXCLUSIVE", "SHARE", "SHARE ROW EXCLUSIVE"
EXCLUSIVE, ACCESS = "EXCLUSIVE", "ACCESS EXCLUSIVE"


@dataclass(frozen=True)
class Claim:
    """The documentation says that a statement takes this lock on this relation."""

    sql: str
    relation: str
    mode: str
    page: str
    quote: str
    before: str = ""  # statements that have to run first
    since: int = VERSIONS[0]


_LEVELS = "explicit-locking"
_TABLE = "sql-altertable"

_UNLESS_NOTED = "An ACCESS EXCLUSIVE lock is acquired unless explicitly noted."
_ADD_CONSTRAINT = (
    "Although most forms of ADD table_constraint require an ACCESS EXCLUSIVE lock, "
    "ADD FOREIGN KEY requires only a SHARE ROW EXCLUSIVE lock. Note that ADD FOREIGN KEY also "
    "acquires a SHARE ROW EXCLUSIVE lock on the referenced table"
)
_ATTACH = (
    "Attaching a partition acquires a SHARE UPDATE EXCLUSIVE lock on the parent table, in "
    "addition to the ACCESS EXCLUSIVE locks on the table being attached and on the default "
    "partition (if any)."
)
_DETACH = (
    "Once all those transactions have completed, the second transaction acquires SHARE UPDATE "
    "EXCLUSIVE on the partitioned table and ACCESS EXCLUSIVE on the partition"
)
_SHARE_UPDATE_LEVEL = (
    "Acquired by VACUUM (without FULL), ANALYZE, CREATE INDEX CONCURRENTLY, CREATE STATISTICS, "
    "COMMENT ON, REINDEX CONCURRENTLY, and certain ALTER INDEX and ALTER TABLE variants"
)
_ACCESS_LEVEL = (
    "Acquired by the DROP TABLE, TRUNCATE, REINDEX, CLUSTER, VACUUM FULL, and REFRESH "
    "MATERIALIZED VIEW (without CONCURRENTLY) commands."
)
_STORAGE = (
    "SHARE UPDATE EXCLUSIVE lock will be taken for fillfactor, toast and autovacuum storage "
    "parameters"
)

ADD_KEY = "ALTER TABLE orders ADD CONSTRAINT buyer FOREIGN KEY (user_id) REFERENCES users"
_VALIDATE = "ALTER TABLE orders VALIDATE CONSTRAINT buyer"
_ATTACH_2027 = (
    "ALTER TABLE events ATTACH PARTITION events_2027 FOR VALUES FROM ('2027-01-01') TO "
    "('2028-01-01')"
)
_DETACH_2025 = "ALTER TABLE events DETACH PARTITION events_2025 CONCURRENTLY"

CLAIMS = (
    Claim("ALTER TABLE orders ADD COLUMN note text", "orders", ACCESS, _TABLE, _UNLESS_NOTED),
    Claim("ALTER TABLE orders DROP COLUMN total", "orders", ACCESS, _TABLE, _UNLESS_NOTED),
    Claim(
        "ALTER TABLE orders RENAME COLUMN total TO amount", "orders", ACCESS, _TABLE, _UNLESS_NOTED
    ),
    Claim(
        "ALTER TABLE orders ALTER COLUMN total TYPE bigint", "orders", ACCESS, _TABLE, _UNLESS_NOTED
    ),
    Claim(
        "ALTER TABLE orders ALTER COLUMN status SET DEFAULT 'new'",
        "orders",
        ACCESS,
        _TABLE,
        _UNLESS_NOTED,
    ),
    Claim(
        "ALTER TABLE users ALTER COLUMN email DROP NOT NULL", "users", ACCESS, _TABLE, _UNLESS_NOTED
    ),
    Claim(
        "ALTER TABLE orders ADD CHECK (user_id IS NOT NULL)",
        "orders",
        ACCESS,
        _TABLE,
        _ADD_CONSTRAINT,
    ),
    Claim(ADD_KEY, "orders", SHARE_ROW, _TABLE, _ADD_CONSTRAINT),
    Claim(ADD_KEY, "users", SHARE_ROW, _TABLE, _ADD_CONSTRAINT),
    Claim(
        _VALIDATE,
        "orders",
        SHARE_UPDATE,
        _TABLE,
        "This command acquires a SHARE UPDATE EXCLUSIVE lock.",
        before=f"{ADD_KEY} NOT VALID",
    ),
    Claim(
        _VALIDATE,
        "users",
        "ROW SHARE",
        _TABLE,
        "If the constraint is a foreign key then a ROW SHARE lock is also required on the table "
        "referenced by the constraint.",
        before=f"{ADD_KEY} NOT VALID",
    ),
    Claim(
        "ALTER TABLE orders ALTER COLUMN status SET STATISTICS 500",
        "orders",
        SHARE_UPDATE,
        _TABLE,
        "SET STATISTICS acquires a SHARE UPDATE EXCLUSIVE lock.",
    ),
    Claim("ALTER TABLE orders SET (fillfactor = 80)", "orders", SHARE_UPDATE, _TABLE, _STORAGE),
    Claim(
        "ALTER TABLE notes DISABLE TRIGGER touched",
        "notes",
        SHARE_ROW,
        _TABLE,
        "This command acquires a SHARE ROW EXCLUSIVE lock.",
    ),
    Claim(_ATTACH_2027, "events", SHARE_UPDATE, _TABLE, _ATTACH),
    Claim(_ATTACH_2027, "events_2027", ACCESS, _TABLE, _ATTACH),
    Claim(_DETACH_2025, "events", SHARE_UPDATE, _TABLE, _DETACH),
    Claim(_DETACH_2025, "events_2025", ACCESS, _TABLE, _DETACH),
    Claim(
        "CREATE TABLE events_2028 PARTITION OF events FOR VALUES FROM ('2028-01-01') TO "
        "('2029-01-01')",
        "events",
        ACCESS,
        "sql-createtable",
        "creating a partition using PARTITION OF requires taking an ACCESS EXCLUSIVE lock on the "
        "parent partitioned table.",
    ),
    Claim(
        "DROP TABLE events_2025",
        "events",
        ACCESS,
        "sql-createtable",
        "dropping a partition with DROP TABLE requires taking an ACCESS EXCLUSIVE lock on the "
        "parent table.",
    ),
    Claim("DROP TABLE events_2025", "events_2025", ACCESS, _LEVELS, _ACCESS_LEVEL),
    Claim(
        "CREATE TABLE refunds (order_id bigint REFERENCES orders)",
        "orders",
        SHARE_ROW,
        "sql-createtable",
        "The addition of a foreign key constraint requires a SHARE ROW EXCLUSIVE lock on the "
        "referenced table.",
    ),
    Claim(
        "CREATE INDEX ON orders (user_id)",
        "orders",
        SHARE,
        _LEVELS,
        "Acquired by CREATE INDEX (without CONCURRENTLY).",
    ),
    Claim(
        "CREATE INDEX CONCURRENTLY ON orders (user_id)",
        "orders",
        SHARE_UPDATE,
        _LEVELS,
        _SHARE_UPDATE_LEVEL,
    ),
    Claim(
        "DROP INDEX orders_status",
        "orders",
        ACCESS,
        "sql-dropindex",
        "A normal DROP INDEX acquires an ACCESS EXCLUSIVE lock on the table",
    ),
    Claim(
        "ALTER INDEX orders_status RENAME TO orders_state",
        "orders_status",
        SHARE_UPDATE,
        "sql-alterindex",
        "Renaming an index acquires a SHARE UPDATE EXCLUSIVE lock.",
    ),
    Claim("REINDEX TABLE orders", "orders", ACCESS, _LEVELS, _ACCESS_LEVEL),
    Claim(
        "REINDEX TABLE orders",
        "orders_status",
        ACCESS,
        "sql-reindex",
        "It also takes an ACCESS EXCLUSIVE lock on the specific index being processed",
    ),
    Claim(
        "REINDEX TABLE CONCURRENTLY orders", "orders", SHARE_UPDATE, _LEVELS, _SHARE_UPDATE_LEVEL
    ),
    Claim(
        "CREATE TRIGGER touched BEFORE UPDATE ON orders FOR EACH ROW EXECUTE FUNCTION touch()",
        "orders",
        SHARE_ROW,
        _LEVELS,
        "Acquired by CREATE TRIGGER and some forms of ALTER TABLE.",
    ),
    Claim(
        "CREATE STATISTICS pairs ON user_id, status FROM orders",
        "orders",
        SHARE_UPDATE,
        _LEVELS,
        _SHARE_UPDATE_LEVEL,
    ),
    Claim(
        "COMMENT ON TABLE orders IS 'What people bought'",
        "orders",
        SHARE_UPDATE,
        "sql-comment",
        "A SHARE UPDATE EXCLUSIVE lock is acquired on the object to be commented.",
    ),
    Claim(
        "UPDATE orders SET status = 'x' WHERE id = 1",
        "orders",
        "ROW EXCLUSIVE",
        _LEVELS,
        "The commands UPDATE, DELETE, INSERT, and MERGE acquire this lock mode on the target table",
    ),
    Claim("VACUUM orders", "orders", SHARE_UPDATE, _LEVELS, _SHARE_UPDATE_LEVEL),
    Claim("ANALYZE orders", "orders", SHARE_UPDATE, _LEVELS, _SHARE_UPDATE_LEVEL),
    Claim(
        "VACUUM FULL orders",
        "orders",
        ACCESS,
        "sql-vacuum",
        "requires an ACCESS EXCLUSIVE lock on each table while it is being processed.",
    ),
    Claim("CLUSTER orders USING orders_pkey", "orders", ACCESS, _LEVELS, _ACCESS_LEVEL),
    Claim(
        "TRUNCATE notes",
        "notes",
        ACCESS,
        "sql-truncate",
        "TRUNCATE acquires an ACCESS EXCLUSIVE lock on each table it operates on",
    ),
    Claim("DROP TABLE items", "items", ACCESS, _LEVELS, _ACCESS_LEVEL),
    Claim("REFRESH MATERIALIZED VIEW totals", "totals", ACCESS, _LEVELS, _ACCESS_LEVEL),
    Claim(
        "REFRESH MATERIALIZED VIEW CONCURRENTLY totals",
        "totals",
        EXCLUSIVE,
        _LEVELS,
        "Acquired by REFRESH MATERIALIZED VIEW CONCURRENTLY.",
    ),
    Claim(
        "REPACK orders",
        "orders",
        ACCESS,
        "sql-repack",
        "When a table is being repacked, an ACCESS EXCLUSIVE lock is acquired on it, unless the "
        "CONCURRENTLY option is given.",
        since=19,
    ),
    Claim(
        "REPACK (CONCURRENTLY) orders",
        "orders",
        ACCESS,
        "sql-repack",
        "the ACCESS EXCLUSIVE lock is only acquired during the final phase to swap the table and "
        "index files.",
        since=19,
    ),
)

# Why the observation differs from the claim, by statement and relation.
EXPLANATIONS = {
    ("REINDEX TABLE orders", "orders"): (
        "The overview of all lock levels lists REINDEX under ACCESS EXCLUSIVE, but that is the "
        "lock on each index. The page on REINDEX says that the table is only locked against "
        "writing, and that is what was observed. Reading had to wait all the same, because "
        "planning a query needs a lock on every index of the table."
    ),
}
