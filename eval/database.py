"""Explicit, isolated PostgreSQL schemas for public evaluations; never reuse application URL."""

import os
from contextlib import contextmanager
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import psycopg
from psycopg import sql
from pydantic import SecretStr


@contextmanager
def evaluation_database(config, backend):
    if backend == "sqlite":
        yield config
        return
    if backend != "postgresql":
        raise ValueError("Unknown evaluation database")
    url = os.environ.get("GOMATE_EVAL_POSTGRES_URL", "")
    if not url:
        raise ValueError("Set GOMATE_EVAL_POSTGRES_URL to a dedicated test database")
    schema = "eval_" + uuid4().hex
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            parts = urlsplit(url)
            query = [item for item in parse_qsl(parts.query) if item[0] != "options"]
            query.append(("options", "-csearch_path=" + schema))
            scoped = urlunsplit((*parts[:3], urlencode(query), ""))
            yield config.model_copy(update={"database_url": SecretStr(scoped)})
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
