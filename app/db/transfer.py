"""Offline SQLite snapshot import into an empty PostgreSQL database. No overwrite mode."""

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path

from psycopg.rows import tuple_row

from app.core.errors import AppError
from app.db.database import Database
from app.db.postgres import lock_resource
from app.db.repositories import now_iso

TABLES = (
    "users",
    "auth_tokens",
    "login_limits",
    "conversations",
    "messages",
    "runs",
    "session_leases",
    "knowledge_documents",
    "knowledge_chunks",
    "run_jobs",
    "provider_observations",
    "admission_limits",
    "workflow_steps",
    "model_calls",
    "model_accounts",
    "model_reconciliations",
    "provider_circuits",
    "knowledge_lexical_index",
    "knowledge_terms",
    "knowledge_embeddings",
    "knowledge_index_jobs",
    "retrieval_provider_calls",
)


def invalid(code="IMPORT_INVALID"):
    return AppError(code, "迁移校验未通过，请检查备份、目标空库和停服状态", 409)


def identifier(value):
    if not re.fullmatch(r"[a-z_][a-z_0-9]*", value):
        raise invalid()
    return '"' + value + '"'


def fingerprint(rows):
    checksum, count = hashlib.sha256(), 0
    for row in rows:
        checksum.update(json.dumps(list(row), ensure_ascii=False, separators=(",", ":")).encode())
        checksum.update(b"\n")
        count += 1
    return {"rows": count, "sha256": checksum.hexdigest()}


def batches(cursor):
    while rows := cursor.fetchmany(500):
        yield rows


def metadata(source):
    result = {}
    available = {
        row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    for table in TABLES:
        if table not in available and table not in TABLES[:12]:
            continue
        columns = list(source.execute("PRAGMA table_info(" + identifier(table) + ")"))
        if not columns or not any(row[5] for row in columns):
            raise invalid()
        names = [row[1] for row in columns]
        order = [row[1] for row in sorted(columns, key=lambda row: row[5]) if row[5]]
        result[table] = (
            names,
            "SELECT "
            + ",".join(map(identifier, names))
            + " FROM "
            + identifier(table)
            + " ORDER BY "
            + ",".join(map(identifier, order)),
        )
    return result


@contextmanager
def snapshot(path):
    path = Path(path).resolve(strict=True)
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        connection.execute("BEGIN")
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise invalid()
        if connection.execute("PRAGMA foreign_key_check").fetchone():
            raise invalid()
        versions = {row[0] for row in connection.execute("SELECT version FROM schema_migrations")}
        expected = {item.stem for item in Path(__file__).with_name("migrations").glob("*.sql")}
        compatible = [
            expected - removed
            for removed in (
                set(),
                {"0009_knowledge_summaries"},
                {"0008_hybrid_retrieval", "0009_knowledge_summaries"},
                {"0007_agent_runtime", "0008_hybrid_retrieval", "0009_knowledge_summaries"},
            )
        ]
        if versions not in compatible:
            raise invalid("IMPORT_SCHEMA_MISMATCH")
        if connection.execute(
            "SELECT 1 FROM runs WHERE status IN ('queued','running') LIMIT 1"
        ).fetchone():
            raise invalid("IMPORT_ACTIVE_RUNS")
        if (
            "0008_hybrid_retrieval" in versions
            and connection.execute(
                "SELECT 1 FROM knowledge_index_jobs WHERE state='running' LIMIT 1"
            ).fetchone()
        ):
            raise invalid("IMPORT_ACTIVE_RUNS")
        yield connection
    finally:
        connection.close()


def source_summary(source, meta):
    tables = {table: fingerprint(source.execute(query)) for table, (_, query) in meta.items()}
    checksum = hashlib.sha256(json.dumps(tables, sort_keys=True).encode()).hexdigest()
    return {"source_sha256": checksum, "tables": tables}


def verify_target(connection, meta, expected):
    for table, (_, query) in meta.items():
        with connection.raw.cursor(name="verify_" + table, row_factory=tuple_row) as cursor:
            cursor.execute(query)
            actual = fingerprint(row for batch in batches(cursor) for row in batch)
        if actual != expected["tables"][table]:
            raise invalid("IMPORT_CONTENT_MISMATCH")


def transfer(path, database=None, *, mode="check"):
    if mode not in {"check", "apply", "verify"}:
        raise ValueError("Unknown transfer mode")
    with snapshot(path) as source:
        meta = metadata(source)
        summary = source_summary(source, meta)
        if mode == "check":
            return {"status": "checked", **summary}
        if database is None or database.dialect != "postgresql":
            raise invalid("IMPORT_REQUIRES_POSTGRESQL")
        if mode == "apply":
            database.migrate()
        with database.connect(write=True, timeout=30) as connection:
            lock_resource(connection, "gomate-schema-migrations")
            connection.execute(
                "LOCK TABLE " + ",".join(map(identifier, TABLES)) + " IN ACCESS EXCLUSIVE MODE"
            )
            receipt = connection.execute(
                "SELECT 1 FROM data_imports WHERE source_sha256=?", (summary["source_sha256"],)
            ).fetchone()
            if mode == "verify" or receipt:
                if not receipt:
                    raise invalid("IMPORT_RECEIPT_MISSING")
                verify_target(connection, meta, summary)
                return {"status": "verified" if mode == "verify" else "already_imported", **summary}
            if any(
                connection.execute("SELECT 1 FROM " + identifier(table) + " LIMIT 1").fetchone()
                for table in TABLES
            ):
                raise invalid("IMPORT_TARGET_NOT_EMPTY")
            for table, (columns, query) in meta.items():
                target_columns = [
                    row[0]
                    for row in connection.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema=current_schema() AND table_name=? "
                        "ORDER BY ordinal_position",
                        (table,),
                    )
                ]
                if columns != [name for name in target_columns if name in columns]:
                    raise invalid("IMPORT_SCHEMA_MISMATCH")
                insert = (
                    "INSERT INTO " + identifier(table) + "(" + ",".join(map(identifier, columns))
                )
                insert += ") VALUES (" + ",".join("?" for _ in columns) + ")"
                for batch in batches(source.execute(query)):
                    connection.executemany(insert, batch)
            verify_target(connection, meta, summary)
            connection.execute(
                "INSERT INTO data_imports(source_sha256,counts_json,imported_at) VALUES (?,?,?)",
                (summary["source_sha256"], json.dumps(summary["tables"]), now_iso()),
            )
        return {"status": "imported", **summary}


def main():
    from app.core.config import Settings

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--apply", action="store_true")
    modes.add_argument("--verify", action="store_true")
    options = parser.parse_args()
    database = None
    try:
        if options.apply or options.verify:
            database = Database.from_settings(Settings())
        result = transfer(
            options.source,
            database,
            mode="apply" if options.apply else "verify" if options.verify else "check",
        )
        print(json.dumps(result))
        return 0
    except Exception as exc:
        # Never print SQL parameters, usernames, connection URLs or source rows.
        print(
            json.dumps({"error": exc.code if isinstance(exc, AppError) else "IMPORT_FAILED"}),
            file=sys.stderr,
        )
        return 1
    finally:
        if database:
            database.close()


if __name__ == "__main__":
    raise SystemExit(main())
