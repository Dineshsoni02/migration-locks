"""Compares the lock levels in the documentation with what the tool observes.

Writes locks.json and locks.md next to this file. Fails if a difference has no explanation.
"""

import json
import sys
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from migration_locks.catalog import read_tables
from migration_locks.effects import MODES
from migration_locks.evidence import Scene, observe
from migration_locks.migration import rehearse
from migration_locks.needs import find_needs
from migration_locks.observer import Observer
from migration_locks.report import Evidence, Outcome
from migration_locks.samples import prepare
from migration_locks.sandbox import Sandbox
from migration_locks.sqltext import split
from statements import (
    ACCESS,
    ADD_KEY,
    CLAIMS,
    EXPLANATIONS,
    ROWS,
    SCHEMA,
    SHARE,
    SHARE_ROW,
    VERSIONS,
    Claim,
)

TIMES = 3  # that every statement is watched

_HERE = Path(__file__).parent
_BLOCKS_WRITES = {SHARE, SHARE_ROW, "EXCLUSIVE", ACCESS}
_SINCE = {claim.sql: claim.since for claim in CLAIMS}
_WORTH_KNOWING = MODES.index("SHARE UPDATE EXCLUSIVE")  # weaker ones disturb nobody


@dataclass(frozen=True)
class Observation:
    """What was seen while a statement ran once."""

    locks: Mapping[str, str]  # the strongest by relation
    tables: frozenset[str]  # those of the relations that hold rows
    waits: Mapping[str, tuple[str, ...]]  # kinds of queries that had to wait, by table
    reasons: Mapping[str, tuple[str, ...]]  # what they waited for, if not for the table


type _Rows = Mapping[tuple[str, str, str], Counter[int]]
type _Observed = Mapping[int, Mapping[str, Sequence[Observation]]]  # by version and statement


def main() -> int:
    servers: dict[int, str] = {}
    observed: dict[int, dict[str, list[Observation]]] = {}
    for version in VERSIONS:
        with Sandbox(version, print) as sandbox, Observer(sandbox) as observer:
            with sandbox.connect() as connection:
                [servers[version]] = connection.execute("SHOW server_version").fetchone() or [""]
            scene = _prepare(sandbox)
            observed[version] = {
                claim.sql: [_watch(observer, scene, claim) for _ in range(TIMES)]
                for claim in {claim.sql: claim for claim in CLAIMS}.values()
                if version >= claim.since
            }
    differences = _find_differences(observed)
    _write(servers, observed, differences)
    unexplained = [key for key in differences if key not in EXPLANATIONS]
    outdated = [key for key in EXPLANATIONS if key not in differences]
    for key in unexplained:
        print(f"Not explained: {key}")
    for key in outdated:
        print(f"Explained, but there is no such difference: {key}")
    return 1 if unexplained or outdated else 0


def _prepare(sandbox: Sandbox) -> Scene:
    sandbox.create("empty")
    with sandbox.connect("empty") as connection:
        connection.execute(SCHEMA)
        tables = read_tables(connection)
    with sandbox.copy("empty") as copy, sandbox.connect(copy) as connection:
        needs = find_needs(connection, split(ADD_KEY), together=False)
    rows = {oid: ROWS for oid, table in tables.items() if table.root is None}
    sample = prepare(sandbox, "empty", "filled", rows, needs.demands)
    with sandbox.connect("filled") as connection:
        connection.execute("REFRESH MATERIALIZED VIEW totals")
    return Scene(sample.database, frozenset(tables), sample.spares)


def _watch(observer: Observer, scene: Scene, claim: Claim) -> Observation:
    script = split("; ".join(text for text in (claim.before, claim.sql) if text))
    sandbox = observer.sandbox
    with sandbox.copy(scene.database) as copy, sandbox.connect(copy) as connection:
        migration, failure = rehearse(connection, script, False)
    if failure:
        raise RuntimeError(f"{claim.sql}: {failure.message}")
    *_, evidence = observer.repeat_if_doubtful(
        lambda: observe(observer, scene, migration, lambda step: None)
    )
    assert evidence is not None
    return _summarize(evidence)


def _summarize(evidence: Evidence) -> Observation:
    waits: dict[str, list[str]] = {}
    reasons: dict[str, set[str]] = {}
    for effect in evidence.effects:
        if effect.outcome in (Outcome.WAITS, Outcome.BRIEFLY):
            waits.setdefault(effect.table, []).append(effect.action)
            if effect.waits_for:
                reasons.setdefault(effect.table, set()).add(effect.waits_for)
    return Observation(
        locks={lock.relation: lock.mode for lock in reversed(evidence.locks)},
        tables=frozenset(
            lock.relation for lock in evidence.locks if lock.kind not in ("index", "sequence")
        ),
        waits={table: tuple(actions) for table, actions in waits.items()},
        reasons={table: tuple(sorted(found)) for table, found in reasons.items()},
    )


def _find_differences(observed: _Observed) -> dict[tuple[str, str], dict[int, str]]:
    """Return what was observed instead, by claim and version."""
    found: dict[tuple[str, str], dict[int, str]] = {}
    for claim in CLAIMS:
        for version in VERSIONS:
            if version >= claim.since:
                runs = observed[version][claim.sql]
                modes = {run.locks.get(claim.relation, "no lock") for run in runs}
                if modes != {claim.mode}:
                    key = (claim.sql, claim.relation)
                    found.setdefault(key, {})[version] = " or ".join(sorted(modes))
    return found


def _find_unmentioned(observed: _Observed) -> _Rows:
    """Return locks on other tables that none of the quoted sentences mentions."""
    claimed = {(claim.sql, claim.relation) for claim in CLAIMS}
    return _count(
        (version, (sql, relation, run.locks[relation]))
        for version, sql, run in _all_runs(observed)
        for relation in sorted(run.tables)
        if (sql, relation) not in claimed and MODES.index(run.locks[relation]) >= _WORTH_KNOWING
    )


def _find_surprises(run: Observation) -> list[tuple[str, str]]:
    """Return queries that waited although the lock on their own table lets them through."""
    found = []
    for table, actions in run.waits.items():
        mode = run.locks.get(table, "")
        expected = {"SELECT"} if mode == ACCESS else set()
        expected |= {"INSERT", "UPDATE"} if mode in _BLOCKS_WRITES else set()
        if extra := [action for action in actions if action not in expected]:
            reason = ", ".join(run.reasons.get(table, ()))
            found.append((f"{', '.join(extra)} on {table}", reason))
    return found


def _all_runs(observed: _Observed) -> Iterator[tuple[int, str, Observation]]:
    for version, by_statement in observed.items():
        for sql, runs in by_statement.items():
            for run in runs:
                yield version, sql, run


def _count(found: Iterable[tuple[int, tuple[str, str, str]]]) -> _Rows:
    """Count in how many runs of each version a row was seen."""
    rows: dict[tuple[str, str, str], Counter[int]] = {}
    for version, row in found:
        rows.setdefault(row, Counter())[version] += 1
    return rows


def _write(
    servers: Mapping[int, str],
    observed: _Observed,
    differences: Mapping[tuple[str, str], Mapping[int, str]],
) -> None:
    count = len(list(_all_runs(observed)))
    checked = sum(version >= claim.since for claim in CLAIMS for version in VERSIONS)
    wrong = sum(len(by_version) for by_version in differences.values())
    statements = len({claim.sql for claim in CLAIMS})
    lines = [
        "# Lock levels: documentation and observation",
        "",
        f"{statements} statements with {len(CLAIMS)} documented locks, observed on Postgres "
        f"{' and '.join(servers.values())} with {ROWS:,} generated rows for each table.",
        f"Each statement was watched {TIMES} times on each version, in {count} runs. Of "
        f"{checked} comparisons {checked - wrong} agree in every run, and {wrong} differ.",
        "",
        "Written by `measurements/locks.py`. The sentences of the documentation that the",
        "comparison rests on are in `measurements/statements.py`.",
        "",
        "| Statement | Relation | Documented | " + " | ".join(map(str, VERSIONS)) + " |",
        "| --- | --- | --- |" + " --- |" * len(VERSIONS),
    ]
    for claim in CLAIMS:
        cells = []
        for version in VERSIONS:
            if version < claim.since:
                cells.append("does not exist")
                continue
            other = differences.get((claim.sql, claim.relation), {}).get(version)
            cells.append(f"**{other}**" if other else "same")
        link = f"[{claim.mode}](https://www.postgresql.org/docs/{VERSIONS[-1]}/{claim.page}.html)"
        lines.append(f"| `{claim.sql}` | {claim.relation} | {link} | {' | '.join(cells)} |")
    lines += ["", "## Differences", ""]
    for (sql, relation), by_version in differences.items():
        modes = " and ".join(sorted(set(by_version.values())))
        explanation = EXPLANATIONS.get((sql, relation), "Not explained yet.")
        lines.append(f"- `{sql}`, observed on {relation}: {modes}. {explanation}")
    surprises = _count(
        (version, (sql, *surprise))
        for version, sql, run in _all_runs(observed)
        for surprise in _find_surprises(run)
    )
    surprising = {sql for sql, *_ in surprises}
    always = surprising - {sql for _, sql, run in _all_runs(observed) if not _find_surprises(run)}
    how_often = (
        f"in every run with {len(always)} of the {statements} statements, and in some runs with "
        f"{len(surprising - always)} more"
    )
    lines += [
        "",
        "## Other tables that a statement locks",
        "",
        "Found by observation. None of the quoted sentences mentions them.",
        "",
        *_table(("Statement", "Also locks", "Level"), _find_unmentioned(observed)),
        "",
        "## Queries that wait although the lock on their table lets them through",
        "",
        f"This happened {how_often}. The lock on a table isn't enough to predict it.",
        "If it happened only in some runs, the lock was so short that a query met it by chance.",
        "",
        *_table(("Statement", "Waiting", "What for"), surprises),
        "",
    ]
    (_HERE / "locks.md").write_text("\n".join(lines), encoding="utf-8", newline="\n")
    content = {
        servers[version]: {
            sql: [
                {"locks": dict(o.locks), "waits": dict(o.waits), "reasons": dict(o.reasons)}
                for o in runs
            ]
            for sql, runs in by_statement.items()
        }
        for version, by_statement in observed.items()
    }
    text = json.dumps(content, indent=1, ensure_ascii=False) + "\n"
    (_HERE / "locks.json").write_text(text, encoding="utf-8", newline="\n")
    print(lines[3])
    print(f"Queries waited for something else {how_often}.")


def _table(head: tuple[str, ...], rows: _Rows) -> list[str]:
    lines = [
        f"| {' | '.join([*head, *(f'{version}, runs' for version in VERSIONS)])} |",
        "|" + " --- |" * (len(head) + len(VERSIONS)),
    ]
    for (sql, what, why), runs in rows.items():
        cells = [
            f"{runs[version]} of {TIMES}" if version >= _SINCE[sql] else "does not exist"
            for version in VERSIONS
        ]
        lines.append(f"| {' | '.join([f'`{sql}`', what, why, *cells])} |")
    return lines


if __name__ == "__main__":
    sys.exit(main())
