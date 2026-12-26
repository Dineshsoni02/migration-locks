"""The command line: check a migration, or start the web page."""

import argparse
import json
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from migration_locks.check import CheckError, Request, run_check
from migration_locks.docker import DockerMissingError
from migration_locks.report import Report, Verdict
from migration_locks.samples import UnknownTableError
from migration_locks.sandbox import VERSIONS, Sandbox, SandboxError
from migration_locks.schema import SchemaError
from migration_locks.sqltext import SqlTextError
from migration_locks.text import as_json, as_text

OK, BLOCKS, WRONG_INPUT, FAILS, NOT_POSSIBLE, STOPPED = 0, 1, 2, 3, 4, 130

_SUFFIXES = {"": 1, "K": 1000, "M": 1_000_000, "B": 1_000_000_000}
_EXIT_CODES = """
exit codes:
  0  no statement blocks other queries for long
  1  a statement blocks reading or writing, longer the larger the table is
  2  the input is wrong, for example a schema that can't be loaded
  3  a statement of the migration fails
  4  the check wasn't possible, for example because Docker isn't running
"""


def main(arguments: Sequence[str] | None = None) -> int:
    options = _parser().parse_args(arguments)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):  # a Windows console may use another encoding
            stream.reconfigure(encoding="utf-8")
    try:
        code: int = options.run(options)
    except KeyboardInterrupt:
        _say("Stopped.")
        return STOPPED
    except (SchemaError, SqlTextError, UnknownTableError, OSError) as error:
        _say(str(error))
        return WRONG_INPUT
    except (CheckError, SandboxError, DockerMissingError) as error:
        _say(str(error))
        return NOT_POSSIBLE
    return code


def _check(options: argparse.Namespace) -> int:
    request = Request(
        schema=options.schema.read_text(encoding="utf-8-sig"),
        migration=options.migration.read_text(encoding="utf-8-sig"),
        version=options.postgres,
        sizes=dict(options.rows),
        in_one_transaction=options.single_transaction,
    )
    with Sandbox(request.version, _say) as sandbox:
        report = run_check(request, sandbox, _say)
    code = _exit_code(report)
    colored = sys.stdout.isatty() and "NO_COLOR" not in os.environ
    print(as_text(report, colored))
    print(f"Exit code {code}")
    if options.json:
        text = json.dumps(as_json(report), indent=2, ensure_ascii=False)
        options.json.write_text(text + "\n", encoding="utf-8", newline="\n")
    return code


def _serve(options: argparse.Namespace) -> int:
    import uvicorn  # noqa: PLC0415 (the check itself starts faster without it)

    from migration_locks.web import create_app  # noqa: PLC0415

    uvicorn.run(create_app(options.port), host="127.0.0.1", port=options.port, log_level="warning")
    return OK


def _exit_code(report: Report) -> int:
    return {Verdict.FAILED: FAILS, Verdict.LONG: BLOCKS}.get(report.verdict, OK)


def _say(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="migration-locks",
        description="Runs a Postgres migration in a throwaway database and shows what it blocks.",
    )
    commands = parser.add_subparsers(required=True, metavar="COMMAND")
    check = commands.add_parser(
        "check",
        help="check a migration",
        epilog=_EXIT_CODES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    check.set_defaults(run=_check)
    check.add_argument("schema", type=Path, help="SQL file with the schema before the migration")
    check.add_argument("migration", type=Path, help="SQL file with the migration")
    check.add_argument(
        "--postgres", type=int, choices=VERSIONS, default=VERSIONS[0], help="version to test with"
    )
    check.add_argument(
        "--rows",
        type=_table_size,
        action="append",
        default=[],
        metavar="TABLE=ROWS",
        help="rough size of a real table, such as orders=50M (can be repeated, usually 1M)",
    )
    check.add_argument(
        "--single-transaction",
        action="store_true",
        help="run the whole file in one transaction, as many migration tools do",
    )
    check.add_argument("--json", type=Path, metavar="FILE", help="also write the report as JSON")
    serve = commands.add_parser("serve", help="start the web page on this computer")
    serve.set_defaults(run=_serve)
    serve.add_argument("--port", type=int, default=8500)
    return parser


def _table_size(text: str) -> tuple[str, int]:
    match = re.fullmatch(r"(.+)=(\d+(?:\.\d+)?)([KMB]?)", text.strip(), re.IGNORECASE)
    if match is None:
        raise argparse.ArgumentTypeError(f"{text!r} doesn't look like orders=50M")
    name, number, suffix = match.groups()
    return name, int(float(number) * _SUFFIXES[suffix.upper()])


if __name__ == "__main__":
    sys.exit(main())
