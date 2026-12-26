from collections.abc import Iterator

import pytest

from migration_locks.sandbox import Sandbox

OLDEST, NEWEST = 15, 19


@pytest.fixture(scope="session", params=[OLDEST, NEWEST], ids=["pg15", "pg19"])
def sandbox(request: pytest.FixtureRequest) -> Iterator[Sandbox]:
    """One running Postgres per version for all tests that need one."""
    with Sandbox(request.param) as box:
        yield box
