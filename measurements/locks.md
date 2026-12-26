# Lock levels: documentation and observation

37 statements with 43 documented locks, observed on Postgres 15.15 and 19.0 with 20,000 generated rows for each table.
Each statement was watched 3 times on each version, in 216 runs. Of 84 comparisons 82 agree in every run, and 2 differ.

Written by `measurements/locks.py`. The sentences of the documentation that the
comparison rests on are in `measurements/statements.py`.

| Statement | Relation | Documented | 15 | 19 |
| --- | --- | --- | --- | --- |
| `ALTER TABLE orders ADD COLUMN note text` | orders | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/sql-altertable.html) | same | same |
| `ALTER TABLE orders DROP COLUMN total` | orders | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/sql-altertable.html) | same | same |
| `ALTER TABLE orders RENAME COLUMN total TO amount` | orders | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/sql-altertable.html) | same | same |
| `ALTER TABLE orders ALTER COLUMN total TYPE bigint` | orders | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/sql-altertable.html) | same | same |
| `ALTER TABLE orders ALTER COLUMN status SET DEFAULT 'new'` | orders | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/sql-altertable.html) | same | same |
| `ALTER TABLE users ALTER COLUMN email DROP NOT NULL` | users | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/sql-altertable.html) | same | same |
| `ALTER TABLE orders ADD CHECK (user_id IS NOT NULL)` | orders | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/sql-altertable.html) | same | same |
| `ALTER TABLE orders ADD CONSTRAINT buyer FOREIGN KEY (user_id) REFERENCES users` | orders | [SHARE ROW EXCLUSIVE](https://www.postgresql.org/docs/19/sql-altertable.html) | same | same |
| `ALTER TABLE orders ADD CONSTRAINT buyer FOREIGN KEY (user_id) REFERENCES users` | users | [SHARE ROW EXCLUSIVE](https://www.postgresql.org/docs/19/sql-altertable.html) | same | same |
| `ALTER TABLE orders VALIDATE CONSTRAINT buyer` | orders | [SHARE UPDATE EXCLUSIVE](https://www.postgresql.org/docs/19/sql-altertable.html) | same | same |
| `ALTER TABLE orders VALIDATE CONSTRAINT buyer` | users | [ROW SHARE](https://www.postgresql.org/docs/19/sql-altertable.html) | same | same |
| `ALTER TABLE orders ALTER COLUMN status SET STATISTICS 500` | orders | [SHARE UPDATE EXCLUSIVE](https://www.postgresql.org/docs/19/sql-altertable.html) | same | same |
| `ALTER TABLE orders SET (fillfactor = 80)` | orders | [SHARE UPDATE EXCLUSIVE](https://www.postgresql.org/docs/19/sql-altertable.html) | same | same |
| `ALTER TABLE notes DISABLE TRIGGER touched` | notes | [SHARE ROW EXCLUSIVE](https://www.postgresql.org/docs/19/sql-altertable.html) | same | same |
| `ALTER TABLE events ATTACH PARTITION events_2027 FOR VALUES FROM ('2027-01-01') TO ('2028-01-01')` | events | [SHARE UPDATE EXCLUSIVE](https://www.postgresql.org/docs/19/sql-altertable.html) | same | same |
| `ALTER TABLE events ATTACH PARTITION events_2027 FOR VALUES FROM ('2027-01-01') TO ('2028-01-01')` | events_2027 | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/sql-altertable.html) | same | same |
| `ALTER TABLE events DETACH PARTITION events_2025 CONCURRENTLY` | events | [SHARE UPDATE EXCLUSIVE](https://www.postgresql.org/docs/19/sql-altertable.html) | same | same |
| `ALTER TABLE events DETACH PARTITION events_2025 CONCURRENTLY` | events_2025 | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/sql-altertable.html) | same | same |
| `CREATE TABLE events_2028 PARTITION OF events FOR VALUES FROM ('2028-01-01') TO ('2029-01-01')` | events | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/sql-createtable.html) | same | same |
| `DROP TABLE events_2025` | events | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/sql-createtable.html) | same | same |
| `DROP TABLE events_2025` | events_2025 | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/explicit-locking.html) | same | same |
| `CREATE TABLE refunds (order_id bigint REFERENCES orders)` | orders | [SHARE ROW EXCLUSIVE](https://www.postgresql.org/docs/19/sql-createtable.html) | same | same |
| `CREATE INDEX ON orders (user_id)` | orders | [SHARE](https://www.postgresql.org/docs/19/explicit-locking.html) | same | same |
| `CREATE INDEX CONCURRENTLY ON orders (user_id)` | orders | [SHARE UPDATE EXCLUSIVE](https://www.postgresql.org/docs/19/explicit-locking.html) | same | same |
| `DROP INDEX orders_status` | orders | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/sql-dropindex.html) | same | same |
| `ALTER INDEX orders_status RENAME TO orders_state` | orders_status | [SHARE UPDATE EXCLUSIVE](https://www.postgresql.org/docs/19/sql-alterindex.html) | same | same |
| `REINDEX TABLE orders` | orders | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/explicit-locking.html) | **SHARE** | **SHARE** |
| `REINDEX TABLE orders` | orders_status | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/sql-reindex.html) | same | same |
| `REINDEX TABLE CONCURRENTLY orders` | orders | [SHARE UPDATE EXCLUSIVE](https://www.postgresql.org/docs/19/explicit-locking.html) | same | same |
| `CREATE TRIGGER touched BEFORE UPDATE ON orders FOR EACH ROW EXECUTE FUNCTION touch()` | orders | [SHARE ROW EXCLUSIVE](https://www.postgresql.org/docs/19/explicit-locking.html) | same | same |
| `CREATE STATISTICS pairs ON user_id, status FROM orders` | orders | [SHARE UPDATE EXCLUSIVE](https://www.postgresql.org/docs/19/explicit-locking.html) | same | same |
| `COMMENT ON TABLE orders IS 'What people bought'` | orders | [SHARE UPDATE EXCLUSIVE](https://www.postgresql.org/docs/19/sql-comment.html) | same | same |
| `UPDATE orders SET status = 'x' WHERE id = 1` | orders | [ROW EXCLUSIVE](https://www.postgresql.org/docs/19/explicit-locking.html) | same | same |
| `VACUUM orders` | orders | [SHARE UPDATE EXCLUSIVE](https://www.postgresql.org/docs/19/explicit-locking.html) | same | same |
| `ANALYZE orders` | orders | [SHARE UPDATE EXCLUSIVE](https://www.postgresql.org/docs/19/explicit-locking.html) | same | same |
| `VACUUM FULL orders` | orders | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/sql-vacuum.html) | same | same |
| `CLUSTER orders USING orders_pkey` | orders | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/explicit-locking.html) | same | same |
| `TRUNCATE notes` | notes | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/sql-truncate.html) | same | same |
| `DROP TABLE items` | items | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/explicit-locking.html) | same | same |
| `REFRESH MATERIALIZED VIEW totals` | totals | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/explicit-locking.html) | same | same |
| `REFRESH MATERIALIZED VIEW CONCURRENTLY totals` | totals | [EXCLUSIVE](https://www.postgresql.org/docs/19/explicit-locking.html) | same | same |
| `REPACK orders` | orders | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/sql-repack.html) | does not exist | same |
| `REPACK (CONCURRENTLY) orders` | orders | [ACCESS EXCLUSIVE](https://www.postgresql.org/docs/19/sql-repack.html) | does not exist | same |

## Differences

- `REINDEX TABLE orders`, observed on orders: SHARE. The overview of all lock levels lists REINDEX under ACCESS EXCLUSIVE, but that is the lock on each index. The page on REINDEX says that the table is only locked against writing, and that is what was observed. Reading had to wait all the same, because planning a query needs a lock on every index of the table.

## Other tables that a statement locks

Found by observation. None of the quoted sentences mentions them.

| Statement | Also locks | Level | 15, runs | 19, runs |
| --- | --- | --- | --- | --- |
| `DROP TABLE items` | orders | ACCESS EXCLUSIVE | 3 of 3 | 3 of 3 |

## Queries that wait although the lock on their table lets them through

This happened in every run with 15 of the 37 statements, and in some runs with 1 more. The lock on a table isn't enough to predict it.
If it happened only in some runs, the lock was so short that a query met it by chance.

| Statement | Waiting | What for | 15, runs | 19, runs |
| --- | --- | --- | --- | --- |
| `ALTER TABLE orders ADD COLUMN note text` | INSERT on items | orders | 3 of 3 | 3 of 3 |
| `ALTER TABLE orders DROP COLUMN total` | INSERT on items | orders | 3 of 3 | 3 of 3 |
| `ALTER TABLE orders RENAME COLUMN total TO amount` | INSERT on items | orders | 3 of 3 | 3 of 3 |
| `ALTER TABLE orders ALTER COLUMN total TYPE bigint` | INSERT on items | orders | 3 of 3 | 3 of 3 |
| `ALTER TABLE orders ALTER COLUMN status SET DEFAULT 'new'` | INSERT on items | orders | 3 of 3 | 3 of 3 |
| `ALTER TABLE orders ADD CHECK (user_id IS NOT NULL)` | INSERT on items | orders | 3 of 3 | 3 of 3 |
| `CREATE TABLE events_2028 PARTITION OF events FOR VALUES FROM ('2028-01-01') TO ('2029-01-01')` | INSERT on events_2025 | events | 3 of 3 | 3 of 3 |
| `CREATE TABLE events_2028 PARTITION OF events FOR VALUES FROM ('2028-01-01') TO ('2029-01-01')` | INSERT on events_2026 | events | 3 of 3 | 3 of 3 |
| `DROP TABLE events_2025` | INSERT on events_2026 | events | 3 of 3 | 3 of 3 |
| `DROP INDEX orders_status` | INSERT on items | orders | 3 of 3 | 3 of 3 |
| `REINDEX TABLE orders` | INSERT on items | orders_pkey | 3 of 3 | 3 of 3 |
| `REINDEX TABLE orders` | SELECT on orders | orders_pkey | 3 of 3 | 3 of 3 |
| `UPDATE orders SET status = 'x' WHERE id = 1` | UPDATE on orders | the rows it changes | 3 of 3 | 3 of 3 |
| `VACUUM FULL orders` | INSERT on items | orders | 3 of 3 | 3 of 3 |
| `CLUSTER orders USING orders_pkey` | INSERT on items | orders | 3 of 3 | 3 of 3 |
| `ALTER TABLE events DETACH PARTITION events_2025 CONCURRENTLY` | SELECT on events | events_2025 | 0 of 3 | 1 of 3 |
| `REPACK orders` | INSERT on items | orders | does not exist | 3 of 3 |
| `REPACK (CONCURRENTLY) orders` | INSERT on items | orders | does not exist | 3 of 3 |
