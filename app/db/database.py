import hashlib
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from app.core.errors import AppError
from app.db.postgres import Connection, Postgres, lock_resource


class Database:
    def __init__(self, path: Path, *, url="", pool_size=8, pool_waiting=16, pool_timeout=3):
        self.path = path
        self.postgres = (
            Postgres(url, size=pool_size, waiting=pool_waiting, timeout=pool_timeout)
            if url
            else None
        )
        self.dialect = "postgresql" if self.postgres else "sqlite"

    @classmethod
    def from_settings(cls, settings):
        return cls(
            settings.database_path,
            url=settings.database_url.get_secret_value(),
            pool_size=settings.database_pool_size,
            pool_waiting=settings.database_pool_max_waiting,
            pool_timeout=settings.database_pool_timeout_seconds,
        )

    def close(self):
        if self.postgres:
            self.postgres.close()

    @contextmanager
    def connect(
        self, *, write: bool = False, timeout: float = 5
    ) -> Iterator[sqlite3.Connection | Connection]:
        if self.postgres:
            with self.postgres.connect(write=write, timeout=timeout) as connection:
                yield connection
            return
        connection = sqlite3.connect(self.path, timeout=timeout, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(f"PRAGMA busy_timeout = {max(1, int(timeout * 1000))}")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def migrate(self) -> None:
        if self.postgres:
            self._migrate_postgres()
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
            )
            for migration in sorted(Path(__file__).with_name("migrations").glob("*.sql")):
                # executescript starts its own transaction; the version is committed with its DDL.
                if connection.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = ?", (migration.stem,)
                ).fetchone():
                    continue
                script = migration.read_text(encoding="utf-8")
                version = migration.stem.replace("'", "''")
                connection.executescript(
                    "BEGIN IMMEDIATE;\n"
                    + script
                    + f"\nINSERT INTO schema_migrations(version) VALUES ('{version}');\nCOMMIT;"
                )
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _migrate_postgres(self):
        with self.connect(write=True, timeout=30) as connection:
            lock_resource(connection, "gomate-schema-migrations")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version TEXT PRIMARY KEY, checksum TEXT NOT NULL, "
                "applied_at TEXT NOT NULL DEFAULT (CURRENT_TIMESTAMP::text))"
            )
            for migration in sorted(Path(__file__).with_name("postgres_migrations").glob("*.sql")):
                script = migration.read_text(encoding="utf-8")
                checksum = hashlib.sha256(script.encode()).hexdigest()
                previous = connection.execute(
                    "SELECT checksum FROM schema_migrations WHERE version=?", (migration.stem,)
                ).fetchone()
                if previous:
                    if previous["checksum"] != checksum:
                        raise AppError(
                            "MIGRATION_CHANGED", "数据库迁移文件发生变化，请检查部署", 500
                        )
                    continue
                connection.execute(script)
                connection.execute(
                    "INSERT INTO schema_migrations(version,checksum) VALUES (?,?)",
                    (migration.stem, checksum),
                )


if __name__ == "__main__":
    from app.core.config import Settings

    database = Database.from_settings(Settings())
    try:
        database.migrate()
        print(f"Migrations applied: {database.dialect}")
    finally:
        database.close()
