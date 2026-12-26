"""The sentences about the results. No database is needed here."""

from dataclasses import replace

import pytest

from migration_locks.migration import Failure
from migration_locks.report import (
    Effect,
    Growth,
    Outcome,
    Queue,
    SaferWay,
    StepReport,
    Timing,
    Verdict,
)
from migration_locks.text import as_json, as_text
from migration_locks.wording import (
    describe_blocking,
    describe_failure,
    describe_growth,
    describe_queue,
    describe_time,
    duration,
    rows,
    summarize,
)
from stand_in import QUICK, SIZES, SLOW, report, step


@pytest.mark.parametrize(
    ("ms", "text"),
    [(0.04, "0.0 ms"), (1.26, "1.3 ms"), (640, "640 ms"), (28_400, "28 s"), (5.4e6, "1.5 h")],
)
def test_writes_times_with_the_digits_that_matter(ms: float, text: str) -> None:
    assert duration(ms) == text


@pytest.mark.parametrize(
    ("count", "text"), [(10_000, "10,000"), (1_500_000, "1.5 million"), (2 * 10**9, "2 billion")]
)
def test_writes_large_numbers_of_rows_as_words(count: int, text: str) -> None:
    assert rows(count) == text


def test_the_verdict_depends_on_waiting_and_growing() -> None:
    assert step(1, SLOW).verdict == Verdict.LONG
    assert step(1, QUICK).verdict == Verdict.BRIEF
    assert step(1, SLOW, Outcome.BRIEFLY).verdict == Verdict.BRIEF
    assert step(1, SLOW, Outcome.WOULD_WAIT).verdict == Verdict.BRIEF
    assert step(1, SLOW, Outcome.PASSES).verdict == Verdict.CLEAR
    constant_but_long = replace(QUICK, large_ms=(1500.0,) * 5)
    assert step(1, constant_but_long).verdict == Verdict.LONG


def test_a_short_wait_counts_as_long_if_its_lock_grows_with_the_table() -> None:
    growing = replace(SLOW, lock_growth={"orders": Growth.GROWS})
    vacuum = replace(step(1, growing, Outcome.BRIEFLY), runs_alone=True)
    assert vacuum.verdict == Verdict.LONG
    assert summarize(report(vacuum)) == (
        "Statement 1 blocks other queries, and the larger the table, the longer."
    )
    elsewhere = replace(SLOW, lock_growth={"users": Growth.GROWS})
    assert step(1, elsewhere, Outcome.BRIEFLY).verdict == Verdict.BRIEF
    assert step(1, elsewhere, Outcome.BRIEFLY, waits_for="users").verdict == Verdict.LONG


def test_promises_nothing_about_larger_tables_if_the_times_scatter() -> None:
    unclear = step(1, replace(QUICK, growth=Growth.UNCLEAR))
    assert unclear.verdict == Verdict.BRIEF
    assert summarize(report(unclear, step(2))) == (
        "Every lock was short here, but the times scatter too much to say whether that also holds "
        "for larger tables (statement 1)."
    )


def test_says_which_queries_wait_and_for_what() -> None:
    assert describe_blocking(step(1)) == "INSERT and UPDATE on orders"
    assert describe_blocking(step(1, waits_for="users")) == (
        "INSERT and UPDATE on orders (waiting for users)"
    )


def test_joins_tables_that_are_blocked_in_the_same_way() -> None:
    both = step(1)
    assert both.evidence is not None
    others = tuple(replace(effect, table="users") for effect in both.evidence.effects)
    select = Effect("notes", "SELECT", Outcome.WAITS, 60.0, "")
    effects = (*both.evidence.effects, *others, select)
    found = replace(both, evidence=replace(both.evidence, effects=effects))
    assert describe_blocking(found) == "INSERT and UPDATE on orders and users; SELECT on notes"


def test_gives_an_estimate_only_if_the_time_grows() -> None:
    assert describe_time(SLOW, SIZES) == (
        "10 ms with 10,000 rows, 60 ms with 100,000. "
        "The time grows with the table: about 28 s with your size."
    )
    as_small_as_tested = replace(SLOW, expected_ms=60.0)
    assert describe_growth(as_small_as_tested) == "The time grows with the table."
    assert describe_growth(QUICK) == "The time doesn't grow with the table."


def test_says_how_far_the_times_scatter() -> None:
    scattered = Timing((5.0,) * 5, (4.0, 50.0, 50.0, 50.0, 90.0), 0, 0, Growth.UNCLEAR, None)
    assert describe_growth(scattered) == (
        "The times scatter too much for a conclusion, from 4.0 ms to 90 ms on the larger tables."
    )


def test_explains_the_queue_and_what_limits_it() -> None:
    behind = (("orders", "SELECT"), ("orders", "INSERT"))
    assert "SELECT and INSERT on orders queue behind it. Set lock_timeout" in describe_queue(
        Queue(True, "0", behind)
    )
    assert describe_queue(Queue(True, "2s", behind)).endswith(
        "Your lock_timeout ends that after 2s."
    )
    assert "nobody has to wait behind it" in describe_queue(Queue(True, "0", ()))
    assert describe_queue(Queue(False, "0", ())) == ""


def test_the_summary_names_the_statements() -> None:
    assert summarize(report(step(1, QUICK, Outcome.PASSES))) == "Nothing blocks other queries."
    assert summarize(report(step(1))) == "Every lock is short, however large the tables are."
    assert summarize(report(step(1, SLOW), step(2), step(3, SLOW))) == (
        "Statements 1 and 3 block other queries, and the larger the table, the longer."
    )


def failing(kept_until: int, invalid_indexes: tuple[str, ...] = ()) -> StepReport:
    failure = Failure(3, "23505", "could not create", "", "", "", kept_until, invalid_indexes)
    return step(3, failure=failure)


def test_a_failure_says_what_stays_and_what_was_undone() -> None:
    assert describe_failure(report(step(1), step(2), failing(2))) == (
        "Statements 1 and 2 stay applied."
    )
    assert describe_failure(report(step(1), step(2), failing(0))) == (
        "Statements 1 and 2 are undone, because everything ran in the same transaction."
    )
    assert describe_failure(report(step(1), step(2), failing(1, ("i3",)))) == (
        "Statement 1 stays applied. "
        "Statement 2 is undone, because everything ran in the same transaction. "
        "It leaves an invalid index behind that has to be dropped: i3."
    )
    assert describe_failure(report(failing(0))) == "Nothing was changed before it."


def test_the_text_report_shows_the_safer_way_under_its_statement() -> None:
    way = SaferWay(1, "Build it without blocking", "It takes longer.", (step(1),))
    text = as_text(report(step(1, SLOW), step(2), safer=(way,)))
    first, second = text.index("Safer: Build it"), text.index(" 2  CREATE INDEX i2")
    assert text.index("BLOCKS FOR LONG: INSERT and UPDATE on orders") < first < second
    assert "\x1b[" not in text
    assert "\x1b[1;31mBLOCKS FOR LONG\x1b[0m" in as_text(report(step(1, SLOW)), colored=True)


def test_json_contains_the_conclusions() -> None:
    found = as_json(report(step(1, SLOW)))
    assert found["verdict"] == found["steps"][0]["verdict"] == "blocks for long"
    assert found["steps"][0]["evidence"]["effects"][0]["outcome"] == "waits"
