"""The page: form, progress, report and what it refuses. The check itself is replaced."""

import re
import time
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from migration_locks import jobs
from migration_locks.check import Request
from migration_locks.errors import InputError
from migration_locks.examples import EXAMPLES
from migration_locks.migration import Failure
from migration_locks.report import SaferWay
from migration_locks.sqltext import created_tables, split
from migration_locks.web import create_app
from stand_in import SLOW, FakeCheck, FakeSandbox, report, step


@pytest.fixture
def check(monkeypatch: pytest.MonkeyPatch) -> FakeCheck:
    check = FakeCheck()
    monkeypatch.setattr(jobs, "Sandbox", FakeSandbox)
    monkeypatch.setattr(jobs, "run_check", check)
    return check


@pytest.fixture
def client(check: FakeCheck) -> Iterator[TestClient]:
    with TestClient(create_app(), base_url="http://127.0.0.1:8500") as client:
        yield client


FORM = {"schema": "CREATE TABLE orders (id int);", "migration": "DROP TABLE orders;"}


def start(client: TestClient, **changes: str) -> str:
    """Submit the form and return the address of the check."""
    response = client.post("/checks", data=FORM | changes, follow_redirects=False)
    assert response.status_code == 303
    return str(response.headers["location"])


def wait_for_end(client: TestClient, address: str) -> str:
    for _ in range(500):
        if "HX-Refresh" in client.get(f"{address}/progress").headers:
            return str(client.get(address).text)
        time.sleep(0.01)
    raise AssertionError("The check doesn't end.")


def visible(html: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda example: example.key)
def test_every_example_fills_the_form(client: TestClient, example: object) -> None:
    known = next(e for e in EXAMPLES if e == example)
    page = client.get(f"/?example={known.key}").text
    assert split(known.migration)
    assert set(known.sizes) == set(created_tables(known.schema))
    assert page.count("selected") == len(known.sizes)
    assert ('name="together" checked' in page) == known.in_one_transaction


def test_an_empty_form_explains_itself(client: TestClient) -> None:
    page = client.get("/").text
    assert "The tables appear here as soon as the schema has a" in page


def test_tables_appear_while_the_schema_is_typed(client: TestClient) -> None:
    data = {"schema": "CREATE TABLE a (id int); CREATE TABLE b (id int);", "table": "b"}
    page = client.post("/sizes", data=data | {"rows": "10000000"}).text
    assert re.findall(r'name="table" value="(\w+)"', page) == ["a", "b"]
    assert re.findall(r"selected>([\w ]+)<", page) == ["1 million rows", "10 million rows"]


def test_unfinished_sql_keeps_the_sizes(client: TestClient) -> None:
    data = {"schema": "CREATE TABLE b (c text DEFAULT 'x", "table": "b", "rows": "10000"}
    page = client.post("/sizes", data=data).text
    assert "selected>10,000 rows<" in page


def test_a_check_from_the_form_to_the_report(client: TestClient, check: FakeCheck) -> None:
    way = SaferWay(1, "Build it without blocking", "It takes longer.", (step(1),))
    check.result = report(step(1, SLOW), step(2), safer=(way,))
    data = {"version": "15", "together": "on", "table": "orders", "rows": "100000000"}
    address = start(client, **data)
    page = visible(wait_for_end(client, address))

    assert check.requests == [
        Request(FORM["schema"], FORM["migration"], 15, {"orders": 100_000_000}, True)
    ]
    assert "Statement 1 blocks other queries, and the larger the table, the longer." in page
    assert "waited 60 ms" in page
    assert "about 28 s with your size" in page
    assert "Build it without blocking" in page
    assert client.get(f"{address}.json").json()["verdict"] == "blocks for long"


def test_pasted_text_is_never_run_as_html(client: TestClient, check: FakeCheck) -> None:
    evil = "SELECT '<script>alert(1)</script></textarea><img src=x onerror=alert(1)>';"
    check.result = InputError(evil)
    page = wait_for_end(client, start(client, migration=evil))
    again = client.get("/?again=" + page.split("/?again=")[1].split('"')[0]).text
    for html in (page, again):
        assert "&lt;script&gt;alert(1)" in html
        assert "<script>alert" not in html
        assert "<img" not in html
    assert "script-src 'self'" in client.get("/").headers["content-security-policy"]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"migration": "  "}, "Paste a migration first."),
        ({"migration": "-- nothing"}, "There is no statement in the migration."),
        ({"migration": "\nSELECT 'x"}, "Line 2: a quote is opened here and never closed."),
        ({"schema": "/* x"}, "The schema can't be read. Line 1: a comment is opened"),
    ],
)
def test_wrong_input_comes_back_with_a_message(
    client: TestClient, check: FakeCheck, changes: dict[str, str], message: str
) -> None:
    response = client.post("/checks", data=FORM | changes)
    assert response.status_code == 422
    assert message in response.text.replace("&#39;", "'")
    assert (FORM | changes)["schema"] in response.text
    assert check.requests == []


def test_shows_progress_and_can_be_stopped(client: TestClient, check: FakeCheck) -> None:
    check.may_end.clear()
    address = start(client)
    check.began.acquire(timeout=5)
    page = visible(client.get(f"{address}/progress").text)
    assert page.index("Running the migration") < page.index("Starting Postgres 19")

    client.post(f"{address}/stop")
    assert "The check was stopped" in wait_for_end(client, address)


def test_a_second_check_waits_for_the_first(client: TestClient, check: FakeCheck) -> None:
    check.may_end.clear()
    first, second = start(client), start(client)
    check.began.acquire(timeout=5)
    assert "Waiting for another check" in client.get(second).text

    client.post(f"{second}/stop")
    assert "The check was stopped" in client.get(second).text
    check.may_end.set()
    wait_for_end(client, first)
    assert len(check.requests) == 1


def test_a_check_that_takes_too_long_is_ended(
    client: TestClient, check: FakeCheck, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(jobs, "LIMIT_SECONDS", 0.05)
    check.may_end.clear()
    assert "because it took longer than" in wait_for_end(client, start(client))


def test_an_unexpected_error_is_logged_and_not_shown(
    client: TestClient, check: FakeCheck, caplog: pytest.LogCaptureFixture
) -> None:
    check.result = KeyError("internal detail")
    page = wait_for_end(client, start(client))
    assert "Something unexpected happened" in page
    assert "internal detail" not in page
    assert "internal detail" in caplog.text


def test_a_failing_migration_shows_the_message_of_postgres(
    client: TestClient, check: FakeCheck
) -> None:
    failure = Failure(2, "23502", 'column "a" contains null values', "", "", "", 1, ())
    check.result = report(step(1), step(2, failure=failure))
    page = visible(wait_for_end(client, start(client)))
    assert "Statement 2 fails." in page
    assert "contains null values" in page
    assert "Statement 1 stays applied." in page


def test_other_sites_can_not_use_it(client: TestClient, check: FakeCheck) -> None:
    foreign = client.post("/checks", data=FORM, headers={"origin": "https://example.com"})
    assert foreign.status_code == 403
    assert client.get("/", headers={"host": "example.com"}).status_code == 400
    assert client.post("/checks", data=FORM | {"schema": "x" * 1_000_001}).status_code == 413
    assert check.requests == []


def test_an_unknown_check_has_a_page(client: TestClient) -> None:
    response = client.get("/checks/unknown")
    assert response.status_code == 404
    assert "Checks are kept in memory" in response.text
