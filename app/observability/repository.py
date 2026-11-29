import json
import math
from collections import Counter
from datetime import UTC, datetime, timedelta

from app.core.errors import not_found
from app.db.repositories import now_iso
from app.observability.errors import classify_error

TERMINAL = {"succeeded", "failed", "cancelled", "timed_out", "interrupted", "partial"}
SAMPLE_LIMIT = 10_000


def elapsed_ms(start, end):
    if not start or not end:
        return None
    return max(
        0, (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() * 1000
    )


def timings(run):
    terminal = run["status"] in TERMINAL
    return {
        "queue_ms": elapsed_ms(run["created_at"], run["started_at"]),
        "execution_ms": elapsed_ms(run["started_at"], run["updated_at"]) if terminal else None,
        "total_ms": elapsed_ms(run["created_at"], run["updated_at"]) if terminal else None,
    }


def distribution(values):
    ordered = sorted(value for value in values if value is not None)

    def percentile(fraction):
        return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)] if ordered else None

    return {
        "samples": len(ordered),
        "p50_ms": percentile(0.5),
        "p95_ms": percentile(0.95),
        "mean_ms": sum(ordered) / len(ordered) if ordered else None,
    }


class ObservationRepository:
    def __init__(self, database):
        self.database = database

    def record_provider(self, observation):
        with self.database.connect(write=True, timeout=0.2) as connection:
            # Deletion/cancellation races must not resurrect a conversation or change Run state.
            connection.execute(
                "INSERT INTO provider_observations(id, run_id, provider, operation, status, "
                "error_code, duration_ms, input_tokens, output_tokens, created_at) "
                "SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM runs WHERE id=?)",
                (
                    *[
                        observation[key]
                        for key in (
                            "id",
                            "run_id",
                            "provider",
                            "operation",
                            "status",
                            "error_code",
                            "duration_ms",
                            "input_tokens",
                            "output_tokens",
                        )
                    ],
                    now_iso(),
                    observation["run_id"],
                ),
            )

    def diagnostics(self, auth, run_id):
        with self.database.connect() as connection:
            run = connection.execute(
                "SELECT * FROM runs WHERE id=? AND user_id=?", (run_id, auth.user_id)
            ).fetchone()
            if run is None:
                raise not_found()
            calls = [
                dict(row)
                for row in connection.execute(
                    "SELECT o.* FROM provider_observations o JOIN runs r ON r.id=o.run_id "
                    "WHERE r.id=? AND r.user_id=? ORDER BY o.created_at, o.id",
                    (run_id, auth.user_id),
                )
            ]
        error = classify_error(run["error_code"]) if run["error_code"] else None
        return {
            "run_id": run_id,
            "status": run["status"],
            "business_outcome": run["business_outcome"],
            "error_category": error.category if error else None,
            "error_origin": error.origin if error else None,
            "timings": timings(run),
            "provider_operations": calls,
            "review_revisions": sum(
                event.get("stage") == "revise" for event in json.loads(run["workflow_json"])
            ),
        }

    def summary(self, *, minutes=1440, user_id=None):
        cutoff = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()
        owner = " AND user_id=?" if user_id else ""
        params = (cutoff, user_id) if user_id else (cutoff,)
        with self.database.connect() as connection:
            statuses = dict(
                connection.execute(
                    "SELECT status, COUNT(*) FROM runs WHERE created_at>=?"
                    + owner
                    + " GROUP BY status",
                    params,
                ).fetchall()
            )
            outcomes = dict(
                connection.execute(
                    "SELECT business_outcome, COUNT(*) FROM runs WHERE created_at>=?"
                    + owner
                    + " AND business_outcome IS NOT NULL GROUP BY business_outcome",
                    params,
                ).fetchall()
            )
            errors = connection.execute(
                "SELECT error_code, COUNT(*) FROM runs WHERE created_at>=?"
                + owner
                + " AND error_code IS NOT NULL GROUP BY error_code",
                params,
            ).fetchall()
            rows = connection.execute(
                "SELECT created_at, started_at, updated_at, status FROM runs WHERE created_at>=?"
                + owner
                + " ORDER BY created_at DESC LIMIT ?",
                (*params, SAMPLE_LIMIT),
            ).fetchall()
            call_owner = " AND r.user_id=?" if user_id else ""
            call_counts = connection.execute(
                "SELECT o.provider, o.operation, o.status, COUNT(*) AS count "
                "FROM provider_observations o JOIN runs r ON r.id=o.run_id WHERE o.created_at>=?"
                + call_owner
                + " GROUP BY o.provider, o.operation, o.status",
                params,
            ).fetchall()
            call_errors = connection.execute(
                "SELECT o.provider, o.error_code, COUNT(*) FROM provider_observations o "
                "JOIN runs r ON r.id=o.run_id WHERE o.created_at>=?"
                + call_owner
                + " AND o.error_code IS NOT NULL GROUP BY o.provider, o.error_code",
                params,
            ).fetchall()
            calls = connection.execute(
                "SELECT o.provider, o.duration_ms, o.input_tokens, o.output_tokens "
                "FROM provider_observations o "
                "JOIN runs r ON r.id=o.run_id WHERE o.created_at>=?"
                + call_owner
                + " ORDER BY o.created_at DESC LIMIT ?",
                (*params, SAMPLE_LIMIT),
            ).fetchall()
        error_counts = Counter()
        for code, count in errors:
            classification = classify_error(code)
            error_counts[(classification.category, classification.origin)] += count
        measured = [timings(row) for row in rows]
        provider_errors = Counter()
        for provider, code, count in call_errors:
            classification = classify_error(code)
            provider_errors[(provider, classification.category, classification.origin)] += count
        llm_calls = [row for row in calls if row["provider"] == "deepseek"]
        return {
            "window_minutes": minutes,
            "scope": "user" if user_id else "global",
            "runs": statuses,
            "business_outcomes": outcomes,
            "errors": [
                {"category": category, "origin": origin, "count": count}
                for (category, origin), count in sorted(error_counts.items())
            ],
            "latency": {
                key: distribution([item[key] for item in measured])
                for key in ("queue_ms", "execution_ms", "total_ms")
            },
            "provider_operations": [dict(row) for row in call_counts],
            "provider_errors": [
                {"provider": provider, "category": category, "origin": origin, "count": count}
                for (provider, category, origin), count in sorted(provider_errors.items())
            ],
            "provider_latency": {
                provider: distribution(
                    [row["duration_ms"] for row in calls if row["provider"] == provider]
                )
                for provider in ("deepseek", "amap", "tavily")
            },
            "token_usage": {
                "llm_operations": len(llm_calls),
                "observed_operations": sum(
                    row["input_tokens"] is not None or row["output_tokens"] is not None
                    for row in llm_calls
                ),
                "input_tokens": sum(row["input_tokens"] or 0 for row in llm_calls),
                "output_tokens": sum(row["output_tokens"] or 0 for row in llm_calls),
            },
            "sampling": {
                "limit": SAMPLE_LIMIT,
                "runs_truncated": sum(statuses.values()) > SAMPLE_LIMIT,
                "operations_truncated": sum(row["count"] for row in call_counts) > SAMPLE_LIMIT,
            },
        }
