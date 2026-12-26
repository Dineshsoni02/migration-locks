import os
from collections.abc import Iterator

import pytest

from migration_locks.sandbox import Sandbox

# The oldest and the newest one. CI sets the variable to test the others as well.
VERSIONS = [int(version) for version in os.environ.get("POSTGRES_VERSIONS", "15 19").split()]


@pytest.fixture(scope="session", params=VERSIONS, ids=[f"pg{version}" for version in VERSIONS])
def sandbox(request: pytest.FixtureRequest) -> Iterator[Sandbox]:
    """One running Postgres per version for all tests that need one."""
    with Sandbox(request.param) as box:
        yield box
