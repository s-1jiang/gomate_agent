"""Durable limits for repeating a model request whose output was not saved."""

UNKNOWN_RETRY_ERRORS = frozenset({"LLM_TIMEOUT", "PROVIDER_UNAVAILABLE"})


def dispatched_attempts(connection, step_id, run_id):
    # Count settled calls too: a late response/reconciliation must not reset the retry limit.
    return connection.execute(
        "SELECT COUNT(*) FROM model_calls WHERE run_id=? AND step_id=? "
        "AND state IN ('sent','unknown','settled')",
        (run_id, step_id),
    ).fetchone()[0]


def unknown_retry_available(connection, step, settings):
    if not settings.model_unknown_max_retries or step["state"] not in {"sent", "unknown"}:
        return False
    # A hard process exit leaves no error; graceful shutdown may record STEP_FAILED.
    # Explicit provider rejection, cancellation and invalid output are not transport uncertainty.
    if step["error_code"] not in UNKNOWN_RETRY_ERRORS | {None, "STEP_FAILED"}:
        return False
    return (
        dispatched_attempts(connection, step["id"], step["run_id"])
        <= settings.model_unknown_max_retries
    )
