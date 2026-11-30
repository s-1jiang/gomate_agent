import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.runtime.context import validated_usage
from app.runtime.progress import ProgressGuard
from app.runtime.repository import price


def test_price_uses_exact_integer_math_and_does_not_double_count_reasoning():
    assert price(100, 50, {"input": 2000000, "output": 4000000, "hit": 200000}, 60) == 292
    assert price(1, 0, {"input": 1, "output": 1, "hit": 0}) == 1
    assert price(10, 10, {"input": 0, "output": 0, "hit": 0}) is None


@pytest.mark.parametrize(
    "usage",
    [
        None,
        {},
        {"prompt_tokens": True, "completion_tokens": 1},
        {"prompt_tokens": 1, "completion_tokens": -1},
    ],
)
def test_missing_or_invalid_usage_stays_unknown(usage):
    assert validated_usage(usage) is None


def test_usage_breakdown_does_not_allow_negative_or_duplicate_tokens():
    result = validated_usage(
        {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "prompt_cache_hit_tokens": 1000,
            "completion_tokens_details": {"reasoning_tokens": 200},
        }
    )
    assert result["cache_hit_tokens"] == 0 and result["cache_miss_tokens"] == 100
    assert result["reasoning_tokens"] is None


def test_money_budget_requires_explicit_versioned_model_prices():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_url="", model_user_daily_cost_limit=1)


def test_stagnation_detector_ignores_timestamps_and_versions_but_keeps_facts():
    progress = ProgressGuard()
    assert progress.changed(
        {"task_version": 1, "fetched_at": "old", "places": ["A"], "feedback": "too far"}
    )
    assert not progress.changed(
        {"task_version": 2, "fetched_at": "new", "places": ["A"], "feedback": "too far"}
    )
    assert progress.changed({"task_version": 3, "places": ["B"], "feedback": "too far"})
