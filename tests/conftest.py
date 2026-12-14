"""Shared fixtures: the real API on a per-test SQLite file, and the bot's API client wired to it in-process."""

import shutil
from typing import TYPE_CHECKING

import pytest
from advanced_alchemy.base import UUIDAuditBase
from litestar.testing import AsyncTestClient
from sqlalchemy import create_engine

import sidequest_common.models  # noqa: F401  # register tables on UUIDAuditBase.metadata
from sidequest_api.app import create_app
from sidequest_bot.api_client import API_KEY_HEADER, SideQuestAPI
from sidequest_common.settings import APISettings, DatabaseSettings, WebSettings

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from litestar import Litestar

TEST_API_KEY = "test-api-key"


@pytest.fixture(scope="session")
def schema_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """An empty SQLite database with the full schema, built once per test process and copied for each test."""
    path = tmp_path_factory.mktemp("schema") / "template.db"
    engine = create_engine(f"sqlite:///{path}")
    UUIDAuditBase.metadata.create_all(engine)
    engine.dispose()
    return path


@pytest.fixture
def database_url(tmp_path: Path, schema_template: Path) -> str:
    """SQLite database file with the full schema, fresh per test (a copy of ``schema_template``)."""
    path = tmp_path / "test.db"
    shutil.copyfile(schema_template, path)
    return f"sqlite+aiosqlite:///{path}"


@pytest.fixture
def api_app(database_url: str) -> Litestar:
    """Fresh app on the per-test database. Web settings ignore the developer's ``.env`` (Discord/Battle.net unset)."""
    return create_app(DatabaseSettings(URL=database_url), APISettings(KEY=TEST_API_KEY), WebSettings(_env_file=None))


@pytest.fixture
async def client(api_app: Litestar) -> AsyncIterator[AsyncTestClient[Litestar]]:
    """HTTP client for the API, already authenticated."""
    async with AsyncTestClient(app=api_app) as test_client:
        test_client.headers[API_KEY_HEADER] = TEST_API_KEY
        yield test_client


@pytest.fixture
async def api(client: AsyncTestClient[Litestar]) -> SideQuestAPI:
    """The bot's API client, talking to the in-process API."""
    return SideQuestAPI(str(client.base_url), TEST_API_KEY, client=client)
