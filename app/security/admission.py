"""Atomic fixed-window request quotas in the shared application database."""

import hashlib
import logging
import math
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

from app.core.errors import AppError
from app.db.postgres import Connection, lock_resource

logger = logging.getLogger("gomate.security")


@dataclass(frozen=True)
class Rule:
    policy: str
    subject: str
    limit: int
    seconds: int


@contextmanager
def admission_transaction(database, settings):
    try:
        with database.connect(
            write=True, timeout=settings.admission_db_timeout_seconds
        ) as connection:
            yield connection
    except AppError as exc:
        if exc.code != "DATABASE_UNAVAILABLE":
            raise
        raise AppError(
            "ADMISSION_UNAVAILABLE", "当前请求较多，请稍后重试", 503, retry_after=1
        ) from exc
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 255 not in {
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        }:
            raise
        raise AppError(
            "ADMISSION_UNAVAILABLE", "当前请求较多，请稍后重试", 503, retry_after=1
        ) from exc


def reserve_rules(connection, rules, *, now=None):
    now = time.time() if now is None else now
    keys = [
        (hashlib.sha256((rule.policy + "\0" + rule.subject).encode()).hexdigest(), rule)
        for rule in rules
    ]
    for key, _ in sorted(keys):
        lock_resource(connection, "quota:" + key)
    if not isinstance(connection, Connection):
        connection.execute("DELETE FROM admission_limits WHERE expires_at<=?", (now,))
    pending = []
    for key, rule in keys:
        connection.execute("DELETE FROM admission_limits WHERE key=? AND expires_at<=?", (key, now))
        expires = (math.floor(now / rule.seconds) + 1) * rule.seconds
        row = connection.execute("SELECT hits FROM admission_limits WHERE key=?", (key,)).fetchone()
        if row and row["hits"] >= rule.limit:
            logger.warning("admission_denied policy=%s reason=rate", rule.policy)
            raise AppError(
                "RATE_LIMITED",
                "请求过于频繁，请稍后重试",
                429,
                retry_after=max(1, math.ceil(expires - now)),
            )
        pending.append((key, expires))
    for key, expires in pending:
        connection.execute(
            "INSERT INTO admission_limits(key,hits,expires_at) VALUES (?,1,?) "
            "ON CONFLICT(key) DO UPDATE SET hits=admission_limits.hits+1",
            (key, expires),
        )


class AdmissionLimiter:
    def __init__(self, database, settings):
        self.database, self.settings = database, settings

    def reserve(self, action, *, address=None, user_id=None):
        settings = self.settings
        if action == "register":
            rules = [
                Rule(
                    "register_ip",
                    address or "unknown",
                    settings.register_requests_per_ip,
                    settings.register_window_seconds,
                ),
                Rule(
                    "register_global",
                    "global",
                    settings.register_requests_global,
                    settings.register_window_seconds,
                ),
            ]
        elif action == "login":
            rules = [Rule("login_global", "global", settings.login_requests_global, 60)]
        elif action == "knowledge" and user_id:
            rules = [Rule("knowledge_user", user_id, settings.knowledge_requests_per_user, 60)]
        elif action == "knowledge_parse" and user_id:
            rules = [
                Rule("knowledge_parse_user", user_id, settings.knowledge_requests_per_user, 60)
            ]
        elif action == "retrieval" and user_id:
            rules = [Rule("retrieval_user", user_id, settings.rag_search_requests_per_user, 60)]
        else:
            raise ValueError("Unknown admission action")
        with admission_transaction(self.database, settings) as connection:
            reserve_rules(connection, rules)

    @staticmethod
    def reserve_run(connection, settings, user_id, address, *, now):
        active = connection.execute(
            "SELECT COUNT(*) FROM runs WHERE status IN ('queued','running') AND deadline>?", (now,)
        ).fetchone()[0]
        if active >= settings.global_max_active_runs:
            logger.warning("admission_denied policy=run_global reason=capacity")
            raise AppError("SYSTEM_CAPACITY", "当前请求较多，请稍后重试", 503, retry_after=5)
        rules = [
            Rule("run_user", user_id, settings.run_requests_per_user, settings.run_rate_seconds)
        ]
        if address is not None:
            rules.append(
                Rule("run_ip", address, settings.run_requests_per_ip, settings.run_rate_seconds)
            )
        reserve_rules(connection, rules, now=now)


class PasswordWorkLimiter:
    """Bound Argon2 memory work per API process; do not wait in an unbounded local queue."""

    def __init__(self, capacity):
        self.slots = threading.BoundedSemaphore(capacity)

    @contextmanager
    def reserve(self):
        if not self.slots.acquire(blocking=False):
            raise AppError("AUTH_BUSY", "登录或注册请求较多，请稍后重试", 503, retry_after=1)
        try:
            yield
        finally:
            self.slots.release()
