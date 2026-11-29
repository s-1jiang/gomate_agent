import ast
from pathlib import Path

import pytest

from app.observability.errors import CLASSIFICATIONS, classify_error, safe_error_code
from app.observability.outcomes import business_outcome
from app.observability.repository import distribution


@pytest.mark.parametrize(
    "code,category,origin",
    [
        ("INVALID_CREDENTIALS", "authentication", "client"),
        ("ROUTE_NOT_FOUND", "business_constraint", "business"),
        ("MAP_UNAVAILABLE", "provider_unavailable", "provider"),
        ("MAP_AUTH_FAILED", "provider_auth", "provider"),
        ("PROVIDER_RATE_LIMITED", "provider_capacity", "provider"),
        ("INVALID_AGENT_OUTPUT", "model_output", "model"),
        ("LLM_TIMEOUT", "provider_timeout", "provider"),
        ("RUN_TIMEOUT", "timeout", "application"),
        ("WORKER_LOST", "interrupted", "application"),
        ("MAP_NOT_CONFIGURED", "configuration", "application"),
    ],
)
def test_errors_distinguish_dependency_failures_from_business_and_client_errors(
    code, category, origin
):
    result = classify_error(code)
    assert (result.category, result.origin) == (category, origin)


def test_every_static_application_error_has_an_explicit_classification():
    codes = set()
    for path in (Path(__file__).parents[2] / "app").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "AppError"
                and node.args
                and isinstance(node.args[0], ast.Constant)
            ):
                codes.add(node.args[0].value)
    assert codes <= CLASSIFICATIONS.keys()
    assert safe_error_code("USER_CONTROLLED_SECRET") == "INTERNAL_ERROR"


def test_successful_execution_is_not_automatically_a_recommendation():
    assert business_outcome({"status": "no_results"}, []) == "no_results"
    assert business_outcome({"status": "revision_limit"}, []) == "revision_limit"
    assert business_outcome(None, [{"stage": "clarify"}]) == "clarification"
    assert business_outcome({"status": "approved", "itinerary": {"days": [1]}}, []) == "itinerary"


def test_percentiles_do_not_turn_unknown_legacy_timings_into_zero():
    assert distribution([None])["p95_ms"] is None
    result = distribution([10, 20, None, 30, 40])
    assert result == {"samples": 4, "p50_ms": 20, "p95_ms": 40, "mean_ms": 25}
