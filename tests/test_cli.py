"""The command: what it accepts, prints and returns. The check itself is replaced."""

import argparse
import json
from pathlib import Path

import pytest

from migration_locks import cli
from migration_locks.check import Request
from migration_locks.errors import InputError, NotPossibleError
from migration_locks.migration import Failure
from migration_locks.report import Outcome, Report
from stand_in import SLOW, FakeCheck, FakeSandbox, report, step

FAILURE = Failure(1, "42P01", 'relation "a" does not exist', "", "", "", 0, ())


@pytest.fixture
def files(tmp_path: Path) -> list[str]:
    schema, migration = tmp_path / "schema.sql", tmp_path / "migration.sql"
    schema.write_text("CREATE TABLE orders (id int);", encoding="utf-8")
    migration.write_text("\ufeffDROP TABLE orders; -- ünïcode", encoding="utf-8")
    return [str(schema), str(migration)]


@pytest.fixture
def check(monkeypatch: pytest.MonkeyPatch) -> FakeCheck:
    check = FakeCheck()
    monkeypatch.setattr(cli, "Sandbox", FakeSandbox)
    monkeypatch.setattr(cli, "run_check", check)
    return check


@pytest.mark.parametrize(
    ("result", "code"),
    [
        (report(step(1, outcome=Outcome.PASSES), step(2)), 0),
        (report(step(1), step(2, SLOW)), 1),
        (InputError("The schema can't be loaded."), 2),
        (report(step(1, SLOW), step(2, failure=FAILURE)), 3),
        (NotPossibleError("Docker is not installed."), 4),
        (KeyboardInterrupt(), 130),
    ],
)
def test_the_exit_code_tells_what_happened(
    check: FakeCheck,
    capsys: pytest.CaptureFixture[str],
    files: list[str],
    result: Report | BaseException,
    code: int,
) -> None:
    check.result = result
    assert cli.main(["check", *files]) == code
    printed = capsys.readouterr()
    assert "Starting Postgres 19" in printed.err
    if isinstance(result, Report):
        assert f"Exit code {code}" in printed.out
    else:
        assert printed.out == ""
        assert (str(result) or "Stopped.") in printed.err


def test_passes_all_options_on(check: FakeCheck, files: list[str], tmp_path: Path) -> None:
    target = tmp_path / "report.json"
    options = ["--postgres", "15", "--rows", "orders=50M", "--rows", "a.b=1.5k"]
    cli.main(["check", *files, *options, "--single-transaction", "--json", str(target)])
    assert check.requests == [
        Request(
            schema="CREATE TABLE orders (id int);",
            migration="DROP TABLE orders; -- ünïcode",
            version=15,
            sizes={"orders": 50_000_000, "a.b": 1500},
            in_one_transaction=True,
        )
    ]
    assert json.loads(target.read_text(encoding="utf-8"))["verdict"] == "blocks for a moment"


def test_a_missing_file_is_wrong_input(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["check", "missing.sql", "missing.sql"]) == 2
    assert "missing.sql" in capsys.readouterr().err


@pytest.mark.parametrize("text", ["orders", "orders=", "orders=many", "=5", "orders=-5"])
def test_refuses_sizes_that_make_no_sense(text: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError, match="orders=50M"):
        cli._table_size(text)
