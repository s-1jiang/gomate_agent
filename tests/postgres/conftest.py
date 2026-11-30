import os
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from app.core.config import Settings
from app.db.database import Database


@pytest.fixture
def pg_settings(tmp_path):
    url = os.environ.get("GOMATE_TEST_POSTGRES_URL", "")
    if not url:
        pytest.skip("GOMATE_TEST_POSTGRES_URL is required for real PostgreSQL tests")
    schema = "test_" + uuid4().hex
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        parts = urlsplit(url)
        query = [item for item in parse_qsl(parts.query) if item[0] != "options"]
        query.append(("options", "-csearch_path=" + schema))
        scoped = urlunsplit((*parts[:3], urlencode(query), ""))
        try:
            yield Settings(
                _env_file=None,
                database_url=scoped,
                database_path=tmp_path / "unused.db",
                deepseek_api_key="",
                amap_web_service_key="",
                tavily_api_key="",
                database_pool_size=4,
                register_requests_per_ip=100,
            )
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def pg_database(pg_settings):
    database = Database.from_settings(pg_settings)
    database.migrate()
    try:
        yield database
    finally:
        database.close()
