"""Checks the estimate for a statement that reads two tables of different sizes.

The tool spreads the time evenly over the rows of both tables. Here its estimate for a new
foreign key is compared with real runs. Writes two_tables.md.
"""

import sys
from functools import partial
from pathlib import Path
from statistics import median

from migration_locks.catalog import read_tables
from migration_locks.migration import rehearse
from migration_locks.needs import find_needs
from migration_locks.observer import Observer
from migration_locks.samples import LARGE, SMALL, prepare
from migration_locks.sandbox import VERSIONS, Sandbox
from migration_locks.sqltext import split
from migration_locks.timing import ROUNDS, Run, compare, run_once
from migration_locks.wording import duration

SCHEMA = """
CREATE TABLE users (id bigserial PRIMARY KEY, name text);
CREATE TABLE orders (
    id bigserial PRIMARY KEY,
    user_id bigint NOT NULL,
    status varchar(20) NOT NULL
);
"""
STATEMENT = "ALTER TABLE orders ADD FOREIGN KEY (user_id) REFERENCES users"
TESTED = ((SMALL, SMALL), (LARGE, LARGE))  # rows of orders and of users
REAL = (
    (1_000_000, 1_000_000),
    (1_000_000, 100_000),
    (1_000_000, 10_000),
    (2_000_000, 20_000),
)


def main() -> int:
    script = split(STATEMENT)
    with Sandbox(VERSIONS[0], print, gigabytes=3) as sandbox, Observer(sandbox) as observer:
        with sandbox.connect() as connection:
            [server] = connection.execute("SHOW server_version").fetchone() or [""]
        sandbox.create("empty")
        with sandbox.connect("empty") as connection:
            connection.execute(SCHEMA)
            tables = read_tables(connection)
        with sandbox.copy("empty") as copy, sandbox.connect(copy) as connection:
            demands = find_needs(connection, script, together=False).demands
        sizes = [
            {oid: users if table.label == "users" else orders for oid, table in tables.items()}
            for orders, users in TESTED + REAL
        ]
        for n, rows in enumerate(sizes):
            print("Filling {:,} orders and {:,} users".format(*(TESTED + REAL)[n]))
            prepare(sandbox, "empty", f"sizes_{n}", rows, demands)
        with sandbox.copy("sizes_0") as copy, sandbox.connect(copy) as connection:
            migration, failure = rehearse(connection, script, False)
        if failure:
            raise RuntimeError(failure.message)

        print(f"Running the statement {ROUNDS} times with each size")
        runs: list[list[Run]] = [[] for _ in sizes]
        for _ in range(ROUNDS):
            for n in range(len(sizes)):
                run = partial(run_once, observer, f"sizes_{n}", migration)
                runs[n] += observer.repeat_if_doubtful(run)

    lines = [
        "# The estimate for two tables of different sizes",
        "",
        f"`{STATEMENT}` on Postgres {server}, medians of {ROUNDS} runs. The estimates are made "
        f"from {SMALL:,} and {LARGE:,} rows in both tables.",
        "",
        "Written by `measurements/two_tables.py`. The times depend on the computer and on what "
        "else it has to do.",
        "",
        "| Rows of orders | Rows of users | Estimate | Measured | Estimate / measured |",
        "| --- | --- | --- | --- | --- |",
    ]
    for n, (orders, users) in enumerate(REAL, start=len(TESTED)):
        estimate = compare(runs[0], runs[1], sizes[0], sizes[1], sizes[n]).expected_ms
        if estimate is None:
            raise RuntimeError("There is no estimate, because the time didn't grow")
        measured = median(run.ms for run in runs[n])
        lines.append(
            f"| {orders:,} | {users:,} | {duration(estimate)} | {duration(measured)} "
            f"| {estimate / measured:.2f} |"
        )
    target = Path(__file__).with_name("two_tables.md")
    target.write_text("\n".join([*lines, ""]), encoding="utf-8", newline="\n")
    print(*lines[6:], sep="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
