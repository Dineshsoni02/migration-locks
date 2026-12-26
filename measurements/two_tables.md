# The estimate for two tables of different sizes

`ALTER TABLE orders ADD FOREIGN KEY (user_id) REFERENCES users` on Postgres 19.0, medians of 5 runs. The estimates are made from 10,000 and 100,000 rows in both tables.

Written by `measurements/two_tables.py`. The times depend on the computer and on what else it has to do.

| Rows of orders | Rows of users | Estimate | Measured | Estimate / measured |
| --- | --- | --- | --- | --- |
| 1,000,000 | 1,000,000 | 319 ms | 433 ms | 0.74 |
| 1,000,000 | 100,000 | 178 ms | 106 ms | 1.68 |
| 1,000,000 | 10,000 | 178 ms | 82 ms | 2.17 |
| 2,000,000 | 20,000 | 335 ms | 152 ms | 2.20 |
