import secrets
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response

from app.api.dependencies import CurrentUser, DatabaseDep
from app.core.errors import AppError
from app.observability.repository import ObservationRepository

router = APIRouter(tags=["observability"])


def prometheus_text(summary):
    """Window snapshots are gauges, never misleading lifetime/billing counters."""
    import json

    lines = []

    def metric(name, value, labels=None):
        if value is None:
            return
        suffix = (
            "{"
            + ",".join(f"{key}={json.dumps(str(item))}" for key, item in (labels or {}).items())
            + "}"
            if labels
            else ""
        )
        lines.append(f"{name}{suffix} {value}")

    for name, help_text in (
        ("gomate_runs", "Retained runs created in the observation window by status."),
        ("gomate_business_outcomes", "Retained completed business outcomes in the window."),
        ("gomate_errors", "Retained run errors in the window by bounded category."),
        ("gomate_provider_errors", "Retained adapter errors, including handled optional failures."),
        (
            "gomate_provider_operations",
            "Retained adapter operations in the window, not billed RPCs.",
        ),
        ("gomate_run_latency_seconds", "Latency quantiles from the newest bounded Run sample."),
        ("gomate_provider_latency_seconds", "Adapter latency quantiles from a bounded sample."),
        (
            "gomate_observation_sample_truncated",
            "Whether latency and token samples were truncated.",
        ),
    ):
        lines.extend((f"# HELP {name} {help_text}", f"# TYPE {name} gauge"))
    for status, count in sorted(summary["runs"].items()):
        metric("gomate_runs", count, {"status": status})
    for outcome, count in sorted(summary["business_outcomes"].items()):
        metric("gomate_business_outcomes", count, {"outcome": outcome})
    for row in summary["errors"]:
        metric(
            "gomate_errors", row["count"], {"category": row["category"], "origin": row["origin"]}
        )
    for row in summary["provider_operations"]:
        metric(
            "gomate_provider_operations",
            row["count"],
            {key: row[key] for key in ("provider", "operation", "status")},
        )
    for stage, values in summary["latency"].items():
        for label in ("p50_ms", "p95_ms"):
            value = values[label]
            metric(
                "gomate_run_latency_seconds",
                value / 1000 if value is not None else None,
                {"stage": stage.removesuffix("_ms"), "quantile": str(int(label[1:3]) / 100)},
            )
    for row in summary["provider_errors"]:
        metric(
            "gomate_provider_errors",
            row["count"],
            {key: row[key] for key in ("provider", "category", "origin")},
        )
    for provider, values in summary["provider_latency"].items():
        for label in ("p50_ms", "p95_ms"):
            value = values[label]
            metric(
                "gomate_provider_latency_seconds",
                value / 1000 if value is not None else None,
                {"provider": provider, "quantile": str(int(label[1:3]) / 100)},
            )
    for scope in ("runs", "operations"):
        metric(
            "gomate_observation_sample_truncated",
            int(summary["sampling"][scope + "_truncated"]),
            {"scope": scope},
        )
    return "\n".join(lines) + "\n"


@router.get("/api/v1/observability/summary")
def summary(
    database: DatabaseDep,
    user: CurrentUser,
    minutes: Annotated[int, Query(ge=1, le=10080)] = 1440,
):
    return ObservationRepository(database).summary(minutes=minutes, user_id=user.user_id)


@router.get("/api/v1/runs/{run_id}/diagnostics")
def diagnostics(run_id: str, database: DatabaseDep, user: CurrentUser):
    return ObservationRepository(database).diagnostics(user, run_id)


@router.get("/internal/metrics", include_in_schema=False)
def metrics(request: Request, database: DatabaseDep):
    token = request.app.state.settings.observability_token.get_secret_value()
    if not token:
        raise AppError("NOT_FOUND", "资源不存在", 404)
    if not secrets.compare_digest(
        request.headers.get("Authorization", "").encode(), ("Bearer " + token).encode()
    ):
        raise AppError("UNAUTHORIZED", "请先登录", 401)
    return Response(
        prometheus_text(ObservationRepository(database).summary()),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )
