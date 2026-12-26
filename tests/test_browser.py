"""The main path in a real browser, with a real check behind it."""

import os
import subprocess
import threading
import time
from collections.abc import Iterator

import pytest
import uvicorn
from playwright.sync_api import Browser, Page, expect, sync_playwright

from migration_locks.web import create_app

pytestmark = [pytest.mark.docker, pytest.mark.browser]

PORT = 8500
A_CHECK_MS = 180_000


@pytest.fixture(scope="module")
def address() -> Iterator[str]:
    config = uvicorn.Config(create_app(), host="127.0.0.1", port=PORT, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run)
    thread.start()
    while not server.started:
        assert thread.is_alive(), f"Port {PORT} is in use. Is migration-locks running?"
        time.sleep(0.05)
    yield f"http://127.0.0.1:{PORT}"
    server.should_exit = True
    thread.join()


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with sync_playwright() as playwright:
        # CI installs Chromium. On a developer's computer the installed Chrome is enough.
        channel = None if os.environ.get("CI") else "chrome"
        browser = playwright.chromium.launch(channel=channel)
        yield browser
        browser.close()


@pytest.fixture
def page(browser: Browser) -> Iterator[Page]:
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    problems: list[str] = []
    page.on("pageerror", lambda error: problems.append(str(error)))
    page.on("console", lambda message: problems.append(message.text) if is_bad(message) else None)
    yield page
    page.close()
    assert problems == []


def is_bad(message: object) -> bool:
    return getattr(message, "type", "") in ("error", "warning")


def test_from_an_example_to_the_safer_way(page: Page, address: str) -> None:
    page.goto(address)
    page.get_by_role("link", name="Add a foreign key").click()
    expect(page.get_by_label("Migration", exact=True)).to_have_value(
        "ALTER TABLE orders\n"
        "    ADD CONSTRAINT orders_user_id_fkey\n"
        "    FOREIGN KEY (user_id) REFERENCES users;\n"
    )
    page.get_by_role("radio", name="15").check(force=True)
    page.get_by_role("button", name="Run the check").press("Enter")

    # The messages change without loading the page again.
    expect(page.get_by_role("heading", name="Checking the migration")).to_be_visible()
    page.evaluate("window.isSamePage = true")
    expect(page.get_by_role("status")).to_contain_text("Measuring the time", timeout=A_CHECK_MS)
    assert page.evaluate("window.isSamePage")

    expect(page.get_by_role("heading", level=1)).to_have_text(
        "Statement 1 blocks other queries, and the larger the table, the longer.",
        timeout=A_CHECK_MS,
    )
    statement = page.locator("#statement-1")
    for table in ("orders", "users"):
        row = statement.get_by_role("row", name=table)
        expect(row.get_by_role("cell").nth(0)).to_have_text("passed")
        expect(row.get_by_role("cell").nth(1)).to_contain_text("waited")
        expect(row.get_by_role("cell").nth(2)).to_contain_text("waited")
    safer = statement.locator(".safer")
    expect(safer).to_contain_text("REFERENCES users NOT VALID;")
    expect(safer).to_contain_text("VALIDATE CONSTRAINT orders_user_id_fkey;")
    expect(safer).to_contain_text("Blocks nothing")

    page.set_viewport_size({"width": 390, "height": 800})
    width = "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    assert page.evaluate(width) == 0

    page.get_by_role("link", name="Change the input").click()
    expect(page.get_by_role("radio", name="15")).to_be_checked()


def test_typing_a_schema_lists_its_tables(page: Page, address: str) -> None:
    page.goto(address)
    page.get_by_label("Schema before the migration").fill("CREATE TABLE parcels (id int);")
    expect(page.get_by_label("parcels")).to_have_value("1000000")


def test_stopping_a_check_removes_its_container(page: Page, address: str) -> None:
    page.goto(f"{address}/?example=index")
    before = containers()
    page.get_by_role("button", name="Run the check").click()
    while not (started := containers() - before):
        page.wait_for_timeout(200)
    page.get_by_role("button", name="Stop the check").click()
    expect(page.get_by_role("heading", level=1)).to_have_text("The check was stopped")
    assert not started & containers()


def containers() -> set[str]:
    names = ["docker", "ps", "--all", "--filter", "label=app=migration-locks", "--format"]
    output = subprocess.run([*names, "{{.Names}}"], capture_output=True, text=True, check=True)
    return set(output.stdout.split())
