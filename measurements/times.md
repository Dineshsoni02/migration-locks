# What the times are worth

16 statements on Postgres 19.0, on a table with generated rows. One verdict takes 5 runs with 10,000 rows and 5 with 100,000.
Of 160 verdicts 160 were right. If Postgres counts no rows that a statement reads or writes, the time decides.
Of 800 single runs with 100,000 rows, 0 took more than twice as long as the median of their statement.

Written by `measurements/times.py`. The times depend on the computer and on what else it has to do.

| Statement | Grows | Rows counted | Verdicts right | 100,000 rows | Estimate for 1,000,000 | Measured | Estimate / measured |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `ALTER TABLE orders ADD COLUMN note text NOT NULL DEFAULT ''` | no | 0 | 10 of 10 | 4.4 ms |  | 4.3 ms |  |
| `ALTER TABLE orders DROP COLUMN paid` | no | 0 | 10 of 10 | 1.6 ms |  | 1.6 ms |  |
| `ALTER TABLE orders RENAME COLUMN total TO amount` | no | 0 | 10 of 10 | 0.3 ms |  | 0.3 ms |  |
| `ALTER TABLE orders ALTER COLUMN status SET DEFAULT 'new'` | no | 0 | 10 of 10 | 0.6 ms |  | 0.5 ms |  |
| `ALTER TABLE orders ALTER COLUMN status TYPE text` | no | 0 | 10 of 10 | 2.0 ms |  | 1.9 ms |  |
| `ALTER TABLE orders ADD CONSTRAINT a CHECK (user_id > 0) NOT VALID` | no | 0 | 10 of 10 | 0.6 ms |  | 0.6 ms |  |
| `ALTER TABLE orders ADD CONSTRAINT b FOREIGN KEY (user_id) REFERENCES users NOT VALID` | no | 0 | 10 of 10 | 2.3 ms |  | 2.2 ms |  |
| `CREATE TABLE refunds (order_id bigint REFERENCES orders)` | no | 0 | 10 of 10 | 1.9 ms |  | 1.8 ms |  |
| `ALTER TABLE orders VALIDATE CONSTRAINT a` | yes | 100,000 | 10 of 10 | 6.9 ms | 59 ms | 49 ms | 1.20 |
| `ALTER TABLE orders VALIDATE CONSTRAINT b` | yes | 110,001 | 10 of 10 | 12 ms | 84 ms | 88 ms | 0.95 |
| `CREATE INDEX ON orders (user_id)` | yes | 100,000 | 10 of 10 | 24 ms | 215 ms | 215 ms | 1.00 |
| `CREATE INDEX CONCURRENTLY ON orders (status)` | yes | 200,000 | 10 of 10 | 127 ms | 1.2 s | 1.8 s | 0.69 |
| `ALTER TABLE orders ALTER COLUMN amount SET NOT NULL` | yes | 100,000 | 10 of 10 | 7.0 ms | 63 ms | 71 ms | 0.90 |
| `ALTER TABLE orders ALTER COLUMN amount TYPE bigint` | yes | 400,000 | 10 of 10 | 216 ms | 2.1 s | 2.7 s | 0.77 |
| `UPDATE orders SET note = 'x'` | yes | 200,000 | 10 of 10 | 959 ms | 9.6 s | 11 s | 0.88 |
| `VACUUM FULL orders` | yes | 500,000 | 10 of 10 | 231 ms | 2.2 s | 3.0 s | 0.75 |
