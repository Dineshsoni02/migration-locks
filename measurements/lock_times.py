"""Checks the verdict for statements that can release a lock before they are done.

They can't run in a transaction. Some block other queries only for a moment at the end, others
for longer the larger the table is, although not for most of their time. Writes lock_times.md.
"""

import sys
from functools import partial
from pathlib import Path
from statistics import median

from migration_locks.catalog import read_tables
from migration_locks.migration import rehearse
from migration_locks.needs import find_needs
from migration_locks.observer import Observer
from migration_locks.report import Growth
from migration_locks.samples import LARGE, SMALL, prepare
from migration_locks.sandbox import VERSIONS, Sandbox
from migration_locks.sqltext import split
from migration_locks.timing import ROUNDS, Run, compare, run_once
from migration_locks.wording import duration

REPEATS = 10

SCHEMA = """
CREATE TABLE orders (
    id bigserial PRIMARY KEY,
    user_id bigint NOT NULL,
    status varchar(20) NOT NULL
);
CREATE INDEX orders_status ON orders (status);
CREATE TABLE events (at date NOT NULL, body text) PARTITION BY RANGE (at);
CREATE TABLE events_2025 PARTITION OF events FOR VALUES FROM ('2025-01-01') TO ('2026-01-01');
CREATE TABLE events_2026 PARTITION OF events FOR VALUES FROM ('2026-01-01') TO ('2027-01-01');
"""
CONSTANT, GROWS = Growth.CONSTANT, Growth.GROWS
STATEMENTS = (
    ("CREATE INDEX CONCURRENTLY ON orders (user_id)", CONSTANT),
    ("REINDEX TABLE CONCURRENTLY orders", CONSTANT),
    ("VACUUM orders", CONSTANT),
    ("REPACK (CONCURRENTLY) orders", CONSTANT),
    ("VACUUM (FULL, ANALYZE) orders", GROWS),
    ("VACUUM FULL", GROWS),
    ("ALTER TABLE events DETACH PARTITION events_2025 CONCURRENTLY", CONSTANT),
    ("DROP INDEX CONCURRENTLY orders_status", CONSTANT),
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
            demands = find_needs(connection, script, together=False).demands
        sizes = {count: dict.fromkeys(tables, count) for count in (SMALL, LARGE)}
        for count, rows in sizes.items():
            prepare(sandbox, "empty", f"rows_{count}", rows, demands)
        with sandbox.copy(f"rows_{SMALL}") as copy, sandbox.connect(copy) as connection:
            migration, failure = rehearse(connection, script, False)
        if failure:
            raise RuntimeError(f"Statement {failure.number}: {failure.message}")

        right = [0 for _ in STATEMENTS]
        longest: dict[int, list[list[float]]] = {n: [[] for _ in STATEMENTS] for n in sizes}
        for repeat in range(1, REPEATS + 1):
            print(f"Repeat {repeat} of {REPEATS}")
            runs: dict[int, list[list[Run]]] = {count: [] for count in sizes}
            for _ in range(ROUNDS):
                for count in sizes:
                    run = partial(run_once, observer, f"rows_{count}", migration)
                    runs[count].append(observer.repeat_if_doubtful(run))
            for n, (_, truth) in enumerate(STATEMENTS):
                small, large = ([run[n] for run in runs[count]] for count in (SMALL, LARGE))
                found = compare(small, large, sizes[SMALL], sizes[LARGE], sizes[LARGE])
                right[n] += (GROWS if GROWS in found.lock_growth.values() else CONSTANT) == truth
                for count, times in longest.items():
                    times[n] += [max(run[n].locked_ms.values(), default=0) for run in runs[count]]

    lines = [
        "# Locks that end before the statement does",
        "",
        f"{len(STATEMENTS)} statements that can't run in a transaction, on Postgres {server}. "
        f"One verdict takes {ROUNDS} runs with {SMALL:,} rows and {ROUNDS} with {LARGE:,}.",
        f"Of {REPEATS * len(STATEMENTS)} verdicts {sum(right)} were right.",
        "",
        "Written by `measurements/lock_times.py`. The times depend on the computer and on what "
        "else it has to do. They are the longest time without a break for which a table or an "
        "index couldn't be read or written, as a median.",
        "",
        f"| Statement | Lock grows | Verdicts right | {SMALL:,} rows | {LARGE:,} rows |",
        "| --- | --- | --- | --- | --- |",
    ]
    for n, (sql, truth) in enumerate(STATEMENTS):
        short, long = (median(longest[count][n]) for count in (SMALL, LARGE))
        lines.append(
            f"| `{sql}` | {'yes' if truth == GROWS else 'no'} | {right[n]} of {REPEATS} "
            f"| {duration(short) if short else 'none'} | {duration(long) if long else 'none'} |"
        )
    target = Path(__file__).with_name("lock_times.md")
    target.write_text("\n".join([*lines, ""]), encoding="utf-8", newline="\n")
    print(*lines[3:], sep="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
