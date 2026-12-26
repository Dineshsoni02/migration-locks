"""Turns the results into sentences, for the command and the page alike."""

from collections.abc import Iterable, Sequence
from statistics import median

from migration_locks.report import (
    BLOCKED,
    LONG_MS,
    Effect,
    Growth,
    Queue,
    Report,
    StepReport,
    TableSize,
    Timing,
    Verdict,
)

_UNITS = ((3_600_000, "h"), (60_000, "min"), (1000, "s"))
_THOUSAND, _MILLION, _BILLION = 1000, 1_000_000, 1_000_000_000


def duration(ms: float) -> str:
    """Write a time with two digits that matter, such as 1.3 ms or 28 s."""
    size, unit = next(((size, unit) for size, unit in _UNITS if ms >= size), (1, "ms"))
    value = ms / size
    return f"{value:.1f} {unit}" if value < 10 else f"{value:,.0f} {unit}"  # noqa: PLR2004


def rows(count: int) -> str:
    for size, name in ((_BILLION, "billion"), (_MILLION, "million")):
        if count >= size:
            return f"{count / size:,.1f}".removesuffix(".0") + f" {name}"
    return f"{count:,}"


def listed(words: Iterable[str]) -> str:
    """Join words as in: SELECT, INSERT and UPDATE."""
    *most, last = list(words)
    return f"{', '.join(most)} and {last}" if most else last


def waited_ms(step: StepReport, effect: Effect) -> float:
    """Return how long a query had to wait on the larger tables.

    A lock that is held to the end of a transaction lasts as long as the statement itself.
    That time was measured without the sessions that watch and disturb it.
    """
    if effect.outcome not in BLOCKED:
        return 0
    if step.timing and not step.runs_alone:
        return median(step.timing.large_ms)
    return effect.longest_ms


def blocked_ms(step: StepReport) -> float:
    """Return the longest wait of any query."""
    effects = step.evidence.effects if step.evidence else ()
    return max((waited_ms(step, effect) for effect in effects), default=0)


def describe_blocking(step: StepReport) -> str:
    """Say which queries have to wait on which tables, and for what."""
    if not step.evidence:
        return ""
    reasons = {(e.table, e.action): e.waits_for for e in step.evidence.effects}
    tables: dict[tuple[str, str], list[str]] = {}
    for table, actions in step.blocked().items():
        others = {reasons[table, action] for action in actions} - {""}
        reason = f" (waiting for {listed(sorted(others))})" if others else ""
        tables.setdefault((listed(actions), reason), []).append(table)
    return "; ".join(
        f"{actions} on {listed(names)}{reason}" for (actions, reason), names in tables.items()
    )


def describe_locks(step: StepReport) -> list[str]:
    """Name each lock on a table, and the statement that took it if that was an earlier one."""
    tables: dict[tuple[str, int], list[str]] = {}
    for lock in step.evidence.locks if step.evidence else ():
        if lock.kind != "index":
            tables.setdefault((lock.mode, lock.taken_by), []).append(lock.relation)
    return [
        f"{mode} on {listed(sorted(names))}"
        + (f", held since statement {taken_by}" if taken_by != step.number else "")
        for (mode, taken_by), names in tables.items()
    ]


def describe_growth(timing: Timing) -> str:
    """Say whether the time grows with the table, and to what."""
    if timing.growth == Growth.CONSTANT:
        return "The time doesn't grow with the table."
    if timing.growth == Growth.UNCLEAR:
        spread = f"{duration(min(timing.large_ms))} to {duration(max(timing.large_ms))}"
        return f"The times scatter too much for a conclusion, from {spread} on the larger tables."
    expected = describe_expected(timing)
    return f"The time grows with the table{f': {expected}' if expected else ''}."


def describe_expected(timing: Timing) -> str:
    """Estimate the time on the real tables, unless they are about as small as the tested ones."""
    if timing.expected_ms is None or timing.expected_ms < max(timing.large_ms) * 2:
        return ""
    return f"about {duration(timing.expected_ms)} with your size"


def describe_time(timing: Timing, sizes: Sequence[TableSize]) -> str:
    small = max((size.small for size in sizes), default=0)
    large = max((size.large for size in sizes), default=0)
    fast, slow = duration(median(timing.small_ms)), duration(median(timing.large_ms))
    return f"{fast} with {small:,} rows, {slow} with {large:,}. {describe_growth(timing)}"


def describe_queue(queue: Queue) -> str:
    if not queue.waits:
        return ""
    if not queue.behind:
        return "It waits for transactions that are still open, but nobody has to wait behind it."
    tables: dict[str, list[str]] = {}
    for table, action in queue.behind:
        tables.setdefault(table, []).append(action)
    waiting = listed(f"{listed(actions)} on {table}" for table, actions in tables.items())
    sentence = (
        "If another transaction has changed the table and is still open, this statement waits "
        f"for it, and {waiting} queue behind it."
    )
    if queue.lock_timeout == "0":
        return f"{sentence} Set lock_timeout to limit that."
    return f"{sentence} Your lock_timeout ends that after {queue.lock_timeout}."


def describe_transactions(report: Report) -> str:
    if report.in_one_transaction:
        return "The whole migration ran in one transaction."
    return "Each statement ran in a transaction of its own, unless the file says otherwise."


def summarize(report: Report) -> str:
    """Say in one sentence how the migration went."""
    failed = [step for step in report.steps if step.failure]
    long = [step for step in report.steps if step.verdict == Verdict.LONG]
    if failed:
        return f"Statement {failed[0].number} fails."
    if long:
        subject = _statements([str(step.number) for step in long], "blocks", "block")
        grows = all(step.growth == Growth.GROWS for step in long)
        until = "and the larger the table, the longer" if grows else f"for over {LONG_MS} ms"
        return f"{subject} other queries, {until}."
    if report.verdict == Verdict.BRIEF:
        unclear = [str(step.number) for step in report.steps if step.growth == Growth.UNCLEAR]
        if unclear:
            subject = "statement" if len(unclear) == 1 else "statements"
            return (
                "Every lock was short here, but the times scatter too much to say whether that "
                f"also holds for larger tables ({subject} {listed(unclear)})."
            )
        return "Every lock is short, however large the tables are."
    return "Nothing blocks other queries."


def describe_failure(report: Report) -> str:
    """Say what is left behind when a statement fails."""
    [failed] = [step for step in report.steps if step.failure]
    assert failed.failure is not None
    kept = failed.failure.kept_until
    before = [step for step in report.steps if step.number < failed.number and not step.is_setting]
    stays = [str(step.number) for step in before if step.number <= kept]
    undone = [str(step.number) for step in before if step.number > kept]
    sentences = []
    if stays:
        sentences.append(f"{_statements(stays, 'stays', 'stay')} applied.")
    if undone:
        verb = _statements(undone, "is", "are")
        sentences.append(f"{verb} undone, because everything ran in the same transaction.")
    if not before:
        sentences.append("Nothing was changed before it.")
    if failed.failure.invalid_indexes:
        names = listed(failed.failure.invalid_indexes)
        sentences.append(f"It leaves an invalid index behind that has to be dropped: {names}.")
    return " ".join(sentences)


def _statements(numbers: Sequence[str], singular: str, plural: str) -> str:
    """Write 'Statement 1 stays' or 'Statements 1 and 2 stay'."""
    if len(numbers) == 1:
        return f"Statement {numbers[0]} {singular}"
    return f"Statements {listed(numbers)} {plural}"
