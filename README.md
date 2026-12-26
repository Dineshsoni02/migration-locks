# migration-locks

[![CI](https://github.com/Dineshsoni02/migration-locks/actions/workflows/ci.yml/badge.svg)](https://github.com/Dineshsoni02/migration-locks/actions/workflows/ci.yml)

For backend developers who are about to run a migration on a Postgres database with live traffic.

A harmless-looking `ALTER TABLE` can block every read and write on a busy table for minutes. Which
statement does that depends on the version, the constraints and the number of rows, so people often
find out in production. This tool runs the migration in a throwaway Postgres with generated rows.
While a statement holds its locks, other sessions really try to read, insert and update. The report
shows who had to wait and whether the wait grows with the table, and runs a safer way for known
traps through the same test.

![The report for a new foreign key: writing to both tables had to wait, and the safer way was tested as well](docs/report.png)

## Try it

You need Docker and [uv](https://docs.astral.sh/uv/getting-started/installation/).

```sh
git clone https://github.com/Dineshsoni02/migration-locks
cd migration-locks
uv run migration-locks serve
```

Open <http://127.0.0.1:8500>, choose an example and run the check. It takes less than half a minute.
The first one also downloads the Postgres image.

The same check as a command, for example in CI:

```sh
uv run migration-locks check examples/schema.sql examples/migration.sql --rows orders=50M
```

A part of what it prints:

```
 2  CREATE INDEX orders_user_id_idx ON orders (user_id)
    BLOCKS FOR LONG: INSERT and UPDATE on orders
    Locks: SHARE on orders
    6.2 ms with 10,000 rows, 35 ms with 100,000. The time grows with the table: about 16 s with your
    size.
```

The exit code is 1 if a statement blocks other queries for over a second or for a time that grows
with the table, 3 if the migration fails, and 0 if all is well. `uv run migration-locks check --help`
lists the others.

## How it works

1. A Postgres of your version (15 to 19) starts in a container with limited memory and no network. It
   ends together with this program, also after a crash.
2. Your tables get generated rows that respect types, constraints and foreign keys, once up to 10,000
   and once up to 100,000.
3. Each statement runs in a transaction that stays open until every query was tried: three sessions
   send `SELECT`, `INSERT` and `UPDATE` to every table with a short `lock_timeout`, and a fourth one
   reads `pg_locks`. Statements that can't run in a transaction, such as
   `CREATE INDEX CONCURRENTLY`, are watched while they run.
4. Without these queries, each statement then runs five times at both sizes. Its time grows with the
   table if Postgres counts more rows that it reads or writes. Only if nothing is counted, the times
   decide. A statement that can't run in a transaction may release a lock before it is done, so there
   the length of the lock is compared as well.
5. Each statement also starts behind an open transaction, to see who queues up behind it.
6. For known traps, a safer way goes through the same test, and the final schemas are compared.

The code starts in [`check.py`](src/migration_locks/check.py). The core is
[`evidence.py`](src/migration_locks/evidence.py).

## Results

Measured with generated rows on a laptop with Docker Desktop, by the scripts in
[measurements](measurements). `uv run measurements/locks.py` starts one of them, for example. Each
takes one to five minutes.

- **The locks match the documentation.** For 37 common statements with 43 documented locks on Postgres
  15.15 and 19.0, 82 of 84 comparisons agree in three out of three runs. Both differences are
  `REINDEX TABLE`: the [overview](https://www.postgresql.org/docs/19/explicit-locking.html) lists it
  under `ACCESS EXCLUSIVE`, which is the lock on the indexes. The table itself gets a `SHARE` lock.
  ([All statements](measurements/locks.md))
- **The lock level alone doesn't tell who waits.** With 15 of the 37 statements, a query had to wait
  in every run although the lock on its own table lets it through. For example, adding a column to
  `orders` also blocks an `INSERT` into every table with a foreign key to `orders`.
- **Growing or not:** 160 of 160 verdicts were right, for 16 statements with a known answer. In half
  of them nothing was counted, and the times had to decide. ([All statements](measurements/times.md))
  For 8 statements that can't run in a transaction, 80 of 80 verdicts about their locks were right.
  ([Locks](measurements/lock_times.md))
- **The time for the real size is a rough estimate.** Made from 10,000 and 100,000 rows, the one for a
  million rows was between 0.7 and 1.2 times the measured time. For a new foreign key from a large
  table to a much smaller one, it was up to 2.2 times. ([All sizes](measurements/two_tables.md))

## Similar tools

- [squawk](https://github.com/sbdchd/squawk) reads the SQL and applies rules. It answers at once,
  needs no database, and also knows problems that have nothing to do with locks.
- [eugene](https://kaveland.no/eugene/) has rules too, and `eugene trace` runs a migration in a
  temporary server and reports locks and rewritten tables.
- [pgfence](https://github.com/flvmnt/pgfence) reads the migrations of several ORMs, and
  `pgfence trace` compares its rules with the locks it sees in a container.
- [pglockanalyze](https://github.com/agis/pglockanalyze) lists the locks that statements take in a
  test database of yours.

They are faster, and the first three fit better into a pipeline that checks every new file. What is
different here, as of December 2026: the tables have rows, other sessions really send queries, each
statement runs at two table sizes, and a safer way has to pass the same test.

## Limits

- The rows are generated. The tool can't tell whether your real rows meet a new constraint.
- The times are from your computer, with all files in memory and no other load. The time for the real
  size is a straight line through two points. If a statement reads two tables, a row of each counts
  the same.
- For a statement that can't run in a transaction, the longest wait is from a single run.
- A lock of less than a millisecond can be missed if the computer has few processors.
- Deadlocks, and locks on single rows under real traffic, aren't tested.
- Only extensions that come with the official Postgres image can be loaded, and no data from a dump.
- It never connects to a real database, knows only Postgres and has no user accounts. The page only
  answers on this computer and forgets all checks when it stops.
- It was tested on Windows and Linux, but never on a Mac.
- Nobody uses it yet.

## Development

```sh
uv run pytest -m "not docker"   # the fast tests
uv run pytest                   # all, with Docker and a browser, in about five minutes
uv run ruff check . && uv run mypy
```

By default the tests use Postgres 15 and 19. CI also runs them with 16, 17 and 18.
