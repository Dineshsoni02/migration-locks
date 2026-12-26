"""Writes a report as text for a terminal or a CI log, and as JSON."""

import textwrap
from dataclasses import asdict
from typing import Any

from migration_locks.report import Report, SaferWay, StepReport, Verdict
from migration_locks.wording import (
    describe_blocking,
    describe_failure,
    describe_queue,
    describe_time,
    describe_transactions,
    listed,
    rows,
    summarize,
)

_WIDTH = 100
_COLORS = {Verdict.LONG: "31", Verdict.FAILED: "31", Verdict.BRIEF: "33", Verdict.CLEAR: "32"}


def as_json(report: Report) -> dict[str, Any]:
    """Return the report with its conclusions, ready for json.dumps."""
    found = asdict(report)
    found["verdict"] = report.verdict
    for step, content in zip(report.steps, found["steps"], strict=True):
        content["verdict"] = step.verdict
    for way, content in zip(report.safer, found["safer"], strict=True):
        for step, inner in zip(way.steps, content["steps"], strict=True):
            inner["verdict"] = step.verdict
    return found


def as_text(report: Report, colored: bool = False) -> str:
    lines = [f"Postgres {report.postgres}. {describe_transactions(report)}"]
    if sizes := [f"{s.label} {s.large:,} (yours: {rows(s.yours)})" for s in report.sizes]:
        lines += _wrap(f"Generated rows: {', '.join(sizes)}.", "")
    safer = {way.number: way for way in report.safer}
    for step in report.steps:
        lines += ["", *_describe_step(report, step, colored)]
        if step.number in safer:
            lines += _describe_way(report, safer[step.number], colored)
    lines += ["", *_wrap(summarize(report), "")]
    if report.safer and not report.has_same_result:
        lines += _wrap("The safer statements don't end with exactly the same schema.", "")
    for note in report.notes:
        lines += _wrap(f"Note: {note}", "")
    lines += _wrap(
        "The times are from this computer, with generated rows in memory and no other load.", ""
    )
    return "\n".join(lines)


def _describe_step(report: Report, step: StepReport, colored: bool) -> list[str]:
    first, *rest = step.sql.splitlines()
    lines = [f"{step.number:>2}  {first}", *(f"    {line}" for line in rest)]
    if not step.has_run:
        return [*lines, "    not run, because a statement before it fails"]
    if step.is_setting:
        return lines
    lines.append(f"    {_verdict(step, colored)}")
    if step.failure:
        lines += _wrap(step.failure.message)
        lines += _wrap(step.failure.detail) if step.failure.detail else []
        return lines + _wrap(describe_failure(report))
    return lines + _describe_evidence(report, step)


def _describe_evidence(report: Report, step: StepReport) -> list[str]:
    lines: list[str] = []
    evidence, timing, queue = step.evidence, step.timing, step.queue
    if evidence:
        locks = [
            f"{lock.mode} on {lock.relation}"
            + (f" (since statement {lock.taken_by})" if lock.taken_by != step.number else "")
            for lock in evidence.locks
            if lock.kind != "index"
        ]
        lines += _wrap(f"Locks: {', '.join(locks)}") if locks else []
        if evidence.rewritten:
            lines += _wrap(f"Written anew: {listed(evidence.rewritten)}")
        if evidence.emptied:
            lines += _wrap(f"Emptied: {listed(evidence.emptied)}")
    if timing:
        lines += _wrap(describe_time(timing, report.sizes))
    if queue and (sentence := describe_queue(queue)):
        lines += _wrap(sentence)
    return lines


def _describe_way(report: Report, way: SaferWay, colored: bool) -> list[str]:
    lines = [f"    Safer: {way.title}", *_wrap(way.cost, "      ")]
    if way.problem:
        lines += _wrap(f"It doesn't work here: {way.problem}", "      ")
    for step in way.steps:
        lines += [f"      {line}" for line in f"{step.sql};".splitlines()]
        lines.append(f"        {_verdict(step, colored)}")
        if step.timing:
            lines += _wrap(describe_time(step.timing, report.sizes), "        ")
    return lines


def _verdict(step: StepReport, colored: bool) -> str:
    text = step.verdict.upper()
    if colored:
        text = f"\x1b[1;{_COLORS[step.verdict]}m{text}\x1b[0m"
    blocked = describe_blocking(step)
    return f"{text}: {blocked}" if blocked else text


def _wrap(text: str, indent: str = "    ") -> list[str]:
    return textwrap.wrap(text, _WIDTH, initial_indent=indent, subsequent_indent=indent)
