"""Checks the conclusions that rest on times: does a time grow, and what is the estimate worth?

The verdict is repeated for statements whose answer is known, because they either have to go
through all rows or don't look at them. The estimate for a table with a million rows is made
from the usual two smaller tables and compared with a real run. Writes times.md.
"""

import sys
from collections import Counter
from dataclasses import replace
from functools import partial
from pathlib import Path
from statistics import median

from migration_locks.catalog import read_tables
from migration_locks.migration import Migration, rehearse
from migration_locks.needs import find_needs
from migration_locks.observer import Observer
from migration_locks.report import Growth
from migration_locks.samples import LARGE, SMALL, prepare
from migration_locks.sandbox import VERSIONS, Sandbox
from migration_locks.sqltext import split
from migration_locks.timing import ROUNDS, Run, compare, run_once
from migration_locks.wording import duration

REPEATS = 10
REAL = 1_000_000
USERS = 10_000

SCHEMA = """
CREATE TABLE users (id bigserial PRIMARY KEY, name text);
CREATE TABLE orders (
    id bigserial PRIMARY KEY,
    user_id bigint NOT NULL,
    status varchar(20) NOT NULL,
    total int,
    paid int
);
"""
CONSTANT, GROWS = Growth.CONSTANT, Growth.GROWS
STATEMENTS = (
    ("ALTER TABLE orders ADD COLUMN note text NOT NULL DEFAULT ''", CONSTANT),
    ("ALTER TABLE orders DROP COLUMN paid", CONSTANT),
    ("ALTER TABLE orders RENAME COLUMN total TO amount", CONSTANT),
    ("ALTER TABLE orders ALTER COLUMN status SET DEFAULT 'new'", CONSTANT),
    ("ALTER TABLE orders ALTER COLUMN status TYPE text", CONSTANT),
    ("ALTER TABLE orders ADD CONSTRAINT a CHECK (user_id > 0) NOT VALID", CONSTANT),
    (
        "ALTER TABLE orders ADD CONSTRAINT b FOREIGN KEY (user_id) REFERENCES users NOT VALID",
        CONSTANT,
    ),
    ("CREATE TABLE refunds (order_id bigint REFERENCES orders)", CONSTANT),
    ("ALTER TABLE orders VALIDATE CONSTRAINT a", GROWS),
    ("ALTER TABLE orders VALIDATE CONSTRAINT b", GROWS),
    ("CREATE INDEX ON orders (user_id)", GROWS),
    ("CREATE INDEX CONCURRENTLY ON orders (status)", GROWS),
    ("ALTER TABLE orders ALTER COLUMN amount SET NOT NULL", GROWS),
    ("ALTER TABLE orders ALTER COLUMN amount TYPE bigint", GROWS),
    ("UPDATE orders SET note = 'x'", GROWS),
    ("VACUUM FULL orders", GROWS),
)


def main() -> int:
    script = split(";\n".join(sql for sql, _ in STATEMENTS))
    with Sandbox(VERSIONS[0], print, gigabytes=2) as sandbox, Observer(sandbox) as observer:
        with sandbox.connect() as connection:
            [server] = connection.execute("SHOW server_version").fetchone() or [""]
        sandbox.create("empty")
        with sandbox.connect("empty") as connection:
            connection.execute(SCHEMA)
            tables = read_tables(connection)
        with sandbox.copy("empty") as copy, sandbox.connect(copy) as connection:
            needs = find_needs(connection, script, together=False)
        no_nulls = frozenset(
            (oid, column.number)
            for oid, table in tables.items()
            for column in table.columns
            if column.name == "total"  # which becomes NOT NULL
        )
        demands = replace(needs.demands, filled=no_nulls)
        sizes = {
            count: {oid: USERS if t.label == "users" else count for oid, t in tables.items()}
            for count in (SMALL, LARGE, REAL)
        }
        for count, rows in sizes.items():
            print(f"Filling a table with {count:,} rows")
            prepare(sandbox, "empty", f"rows_{count}", rows, demands)
        with sandbox.copy(f"rows_{SMALL}") as copy, sandbox.connect(copy) as connection:
            migration, failure = rehearse(connection, script, False)
        if failure:
            raise RuntimeError(f"Statement {failure.number}: {failure.message}")

        print(f"Running the statements on {REAL:,} rows")
        real = [_run(observer, REAL, migration) for _ in range(ROUNDS)]
        verdicts: list[Counter[Growth]] = [Counter() for _ in STATEMENTS]
        estimates: list[list[float]] = [[] for _ in STATEMENTS]
        times: list[list[float]] = [[] for _ in STATEMENTS]
        counted = [0 for _ in STATEMENTS]
        for repeat in range(1, REPEATS + 1):
            print(f"Repeat {repeat} of {REPEATS}")
            small, large = [], []
            for _ in range(ROUNDS):
                small.append(_run(observer, SMALL, migration))
                large.append(_run(observer, LARGE, migration))
            for n in range(len(STATEMENTS)):
                timing = compare(
                    [run[n] for run in small],
                    [run[n] for run in large],
                    sizes[SMALL],
                    sizes[LARGE],
                    sizes[REAL],
                )
                verdicts[n][timing.growth] += 1
                times[n] += timing.large_ms
                counted[n] = timing.large_rows
                if timing.expected_ms:
                    estimates[n].append(timing.expected_ms)

    right = sum(verdicts[n][truth] for n, (_, truth) in enumerate(STATEMENTS))
    outliers = sum(ms > 2 * median(found) for found in times for ms in found)
    lines = [
        "# What the times are worth",
        "",
        f"{len(STATEMENTS)} statements on Postgres {server}, on a table with generated rows. "
        f"One verdict takes {ROUNDS} runs with {SMALL:,} rows and {ROUNDS} with {LARGE:,}.",
        f"Of {REPEATS * len(STATEMENTS)} verdicts {right} were right. If Postgres counts no rows "
        "that a statement reads or writes, the time decides.",
        f"Of {sum(map(len, times))} single runs with {LARGE:,} rows, {outliers} took more than "
        "twice as long as the median of their statement.",
        "",
        "Written by `measurements/times.py`. The times depend on the computer and on what else "
        "it has to do.",
        "",
        f"| Statement | Grows | Rows counted | Verdicts right | {LARGE:,} rows | "
        f"Estimate for {REAL:,} | Measured | Estimate / measured |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for n, (sql, truth) in enumerate(STATEMENTS):
        measured = median(run[n].ms for run in real)
        cells = ["", ""]
        if estimates[n]:
            estimate = median(estimates[n])
            cells = [duration(estimate), f"{estimate / measured:.2f}"]
        lines.append(
            f"| `{sql}` | {'yes' if truth == GROWS else 'no'} | {counted[n]:,} "
            f"| {verdicts[n][truth]} of {REPEATS} | {duration(median(times[n]))} "
            f"| {cells[0]} | {duration(measured)} | {cells[1]} |"
        )
    target = Path(__file__).with_name("times.md")
    target.write_text("\n".join([*lines, ""]), encoding="utf-8", newline="\n")
    print(*lines[3:5], sep="\n")
    return 0


def _run(observer: Observer, count: int, migration: Migration) -> list[Run]:
    run = partial(run_once, observer, f"rows_{count}", migration)
    return observer.repeat_if_doubtful(run)


if __name__ == "__main__":
    sys.exit(main())
