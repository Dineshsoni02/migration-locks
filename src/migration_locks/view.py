"""Prepares what the page draws: which tables to show, and where the marks go."""

from dataclasses import dataclass
from statistics import median

from migration_locks.report import Effect, Outcome, Report, SaferWay, StepReport, Verdict
from migration_locks.wording import blocked_ms, duration, waited_ms

# In percent of the width, so that a dot at either end isn't cut off.
_LEFT, _RIGHT = 1.5, 98.5

_KINDS = {
    Verdict.CLEAR: "clear",
    Verdict.BRIEF: "brief",
    Verdict.LONG: "long",
    Verdict.FAILED: "fails",
}


@dataclass(frozen=True)
class Strip:
    """The runs with one table size, as dots on a line."""

    label: str
    dots: tuple[tuple[float, str], ...]  # position and time
    middle: float
    median: str


@dataclass(frozen=True)
class Bar:
    label: str
    kind: str
    width: float
    value: str


@dataclass(frozen=True)
class Cell:
    action: str
    kind: str
    text: str


def kind_of(verdict: Verdict) -> str:
    """Return the name of the icon and the colour of a verdict."""
    return _KINDS[verdict]


def tables_of(step: StepReport) -> list[tuple[str, list[Cell]]]:
    """Return what happened to queries on the tables that the statement had to do with."""
    if not step.evidence:
        return []
    concerned = {lock.relation for lock in step.evidence.locks} | step.blocked().keys()
    rows: dict[str, list[Cell]] = {}
    for effect in step.evidence.effects:
        if effect.table in concerned:
            rows.setdefault(effect.table, []).append(_cell(step, effect))
    return list(rows.items())


def count_others(step: StepReport) -> int:
    """Count the tables on which nothing had to wait and that aren't shown."""
    tables = {effect.table for effect in step.evidence.effects} if step.evidence else set()
    return len(tables) - len(tables_of(step))


def strips(step: StepReport, report: Report) -> list[Strip]:
    """Put the runs with few and with many rows on the same scale."""
    timing = step.timing
    if timing is None:
        return []
    small = max((size.small for size in report.sizes), default=0)
    large = max((size.large for size in report.sizes), default=0)
    scale = max(*timing.small_ms, *timing.large_ms)
    return [
        Strip(
            label=f"{rows:,} rows",
            dots=tuple((_position(ms, scale), duration(ms)) for ms in sorted(times)),
            middle=_position(median(times), scale),
            median=duration(median(times)),
        )
        for rows, times in ((small, timing.small_ms), (large, timing.large_ms))
    ]


def comparison(step: StepReport, way: SaferWay) -> list[Bar]:
    """Compare the longest wait of another query, as written and with the safer way."""
    before = blocked_ms(step)
    after = max((blocked_ms(other) for other in way.steps), default=0)
    worst = max((other.verdict for other in way.steps), key=list(Verdict).index)
    scale = max(before, after)
    return [
        Bar("As written", kind_of(step.verdict), before / scale * 100, duration(before)),
        Bar(
            "Safer way",
            kind_of(worst),
            after / scale * 100,
            duration(after) if after else "nothing waited",
        ),
    ]


def _cell(step: StepReport, effect: Effect) -> Cell:
    if effect.outcome == Outcome.UNKNOWN:
        return Cell(effect.action, "unknown", "not tried")
    if effect.outcome == Outcome.PASSES:
        return Cell(effect.action, "clear", "passed")
    if effect.outcome == Outcome.WOULD_WAIT:
        return Cell(effect.action, "brief", f"would wait {duration(waited_ms(step, effect))}")
    kind = "long" if step.verdict == Verdict.LONG and effect.outcome == Outcome.WAITS else "brief"
    return Cell(effect.action, kind, f"waited {duration(waited_ms(step, effect))}")


def _position(ms: float, scale: float) -> float:
    return round(_LEFT + ms / scale * (_RIGHT - _LEFT), 2)
