import hashlib
import math
import time

from app.core.errors import AppError


def identity(settings):
    return hashlib.sha256(
        (settings.deepseek_base_url + "\0" + settings.deepseek_api_key.get_secret_value()).encode()
    ).hexdigest()


def check(connection, settings):
    if not settings.model_circuit_enabled:
        return
    row = connection.execute(
        "SELECT open_until FROM provider_circuits WHERE key=?", (identity(settings),)
    ).fetchone()
    if row and row[0] > time.time():
        raise AppError(
            "MODEL_CIRCUIT_OPEN",
            "生成服务暂时不可用，请稍后重试",
            503,
            retry_after=max(1, math.ceil(row[0] - time.time())),
        )


def failure(connection, settings, code):
    if not settings.model_circuit_enabled:
        return
    configuration = {"PROVIDER_AUTH_FAILED", "PROVIDER_BALANCE_LOW", "PROVIDER_BAD_REQUEST"}
    transient = {"PROVIDER_UNAVAILABLE", "PROVIDER_RATE_LIMITED", "PROVIDER_BUSY", "LLM_TIMEOUT"}
    if code not in configuration | transient:
        return
    now, key = time.time(), identity(settings)
    row = connection.execute(
        "SELECT failures,updated_at FROM provider_circuits WHERE key=?", (key,)
    ).fetchone()
    count = (row[0] if row and now - row[1] < 60 else 0) + 1
    until = (
        now + 60
        if code in configuration
        else now + settings.model_circuit_cooldown_seconds
        if count >= settings.model_circuit_failure_threshold
        else 0
    )
    connection.execute(
        "INSERT INTO provider_circuits(key,failures,open_until,updated_at) VALUES (?,?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET failures=excluded.failures,open_until=excluded"
        ".open_until,updated_at=excluded.updated_at",
        (key, count, until, now),
    )


def success(connection, settings):
    if settings.model_circuit_enabled:
        connection.execute(
            "UPDATE provider_circuits SET failures=0,open_until=0,updated_at=? WHERE key=?",
            (time.time(), identity(settings)),
        )
