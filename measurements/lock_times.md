# Locks that end before the statement does

8 statements that can't run in a transaction, on Postgres 19.0. One verdict takes 5 runs with 10,000 rows and 5 with 100,000.
Of 80 verdicts 80 were right.

Written by `measurements/lock_times.py`. The times depend on the computer and on what else it has to do. They are the longest time without a break for which a table or an index couldn't be read or written, as a median.

| Statement | Lock grows | Verdicts right | 10,000 rows | 100,000 rows |
| --- | --- | --- | --- | --- |
| `CREATE INDEX CONCURRENTLY ON orders (user_id)` | no | 10 of 10 | none | none |
| `REINDEX TABLE CONCURRENTLY orders` | no | 10 of 10 | 2.5 ms | 2.4 ms |
| `VACUUM orders` | no | 10 of 10 | none | none |
| `REPACK (CONCURRENTLY) orders` | no | 10 of 10 | 3.7 ms | 3.8 ms |
| `VACUUM (FULL, ANALYZE) orders` | yes | 10 of 10 | 25 ms | 212 ms |
| `VACUUM FULL` | yes | 10 of 10 | 24 ms | 208 ms |
| `ALTER TABLE events DETACH PARTITION events_2025 CONCURRENTLY` | no | 10 of 10 | 0.9 ms | 0.8 ms |
| `DROP INDEX CONCURRENTLY orders_status` | no | 10 of 10 | 0.2 ms | 0.2 ms |
