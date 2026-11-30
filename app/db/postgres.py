"""PostgreSQL adapter for the repository's internal qmark SQL and SQLite-style rows."""

import hashlib
import re
import threading
from contextlib import contextmanager

import psycopg
from psycopg_pool import ConnectionPool, PoolClosed, PoolTimeout, TooManyRequests

from app.core.errors import AppError

# SQL is application-owned. Values remain driver parameters, never interpolated here.
TOKENS = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|--[^\n]*|/\*.*?\*/|\?", re.S)


def parameters(query):
    query = query.replace("%", "%%")
    return TOKENS.sub(lambda match: "%s" if match[0] == "?" else match[0], query)


class Record:
    def __init__(self, names, values):
        self.names, self.values = names, values

    def keys(self):
        return self.names

    def __getitem__(self, key):
        return self.values[key if isinstance(key, (int, slice)) else self.names.index(key)]

    def __iter__(self):
        return iter(self.values)

    def __len__(self):
        return len(self.values)


def record_factory(cursor):
    names = tuple(column.name for column in cursor.description) if cursor.description else ()
    return lambda values: Record(names, values)


class Connection:
    dialect = "postgresql"

    def __init__(self, raw):
        self.raw = raw

    def execute(self, query, params=None):
        return self.raw.execute(parameters(query) if params is not None else query, params)

    def executemany(self, query, rows):
        cursor = self.raw.cursor()
        cursor.executemany(parameters(query), rows)
        return cursor


def lock_resource(connection, key):
    """A transaction-scoped lock, including resources whose row does not exist yet."""
    if isinstance(connection, Connection):
        number = int.from_bytes(hashlib.blake2b(key.encode(), digest_size=8).digest(), signed=True)
        connection.execute("SELECT pg_advisory_xact_lock(?)", (number,))


def for_update(connection, query, *, of=None, skip_locked=False):
    if isinstance(connection, Connection):
        query += " FOR UPDATE" + (" OF " + of if of else "")
        if skip_locked:
            query += " SKIP LOCKED"
    return query


class Postgres:
    def __init__(self, url, *, size=8, waiting=16, timeout=3):
        self.url, self.size, self.waiting, self.timeout = url, size, waiting, timeout
        self.pool, self.guard, self.closed = None, threading.Lock(), False

    def open(self):
        with self.guard:
            if self.closed:
                raise AppError("DATABASE_UNAVAILABLE", "数据库暂时不可用，请稍后重试", 503)
            if self.pool is None:
                self.pool = ConnectionPool(
                    self.url,
                    min_size=0,
                    max_size=self.size,
                    max_waiting=self.waiting,
                    timeout=self.timeout,
                    name="gomate-db",
                    kwargs={
                        "autocommit": True,
                        "row_factory": record_factory,
                        "connect_timeout": 5,
                        "application_name": "gomate",
                    },
                    check=ConnectionPool.check_connection,
                    open=True,
                )
            return self.pool

    @contextmanager
    def connect(self, *, write=False, timeout=5):
        try:
            with self.open().connection(timeout=min(timeout, self.timeout)) as raw:
                with raw.transaction():
                    if not write:
                        raw.execute("SET TRANSACTION READ ONLY")
                    # SET LOCAL state is cleared on commit/rollback before pool reuse.
                    value = str(max(1, int(timeout * 1000)))
                    raw.execute("SELECT set_config('lock_timeout', %s, true)", (value,))
                    raw.execute("SELECT set_config('statement_timeout', %s, true)", (value,))
                    yield Connection(raw)
        except (PoolTimeout, TooManyRequests, PoolClosed, psycopg.OperationalError) as exc:
            raise AppError(
                "DATABASE_UNAVAILABLE", "数据库暂时繁忙或不可用，请稍后重试", 503, retry_after=1
            ) from exc

    def close(self):
        with self.guard:
            self.closed = True
            if self.pool:
                self.pool.close(timeout=5)
