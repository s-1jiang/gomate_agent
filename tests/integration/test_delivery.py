import pytest

from app.core.errors import AppError
from tests.integration.test_itinerary import execute
from tests.integration.test_itinerary import itinerary_scenario as base_scenario

itinerary_scenario = base_scenario


def test_optional_review_improvements_do_not_trigger_replanning(client, login, itinerary_scenario):
    itinerary_scenario.soft_review = True
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "succeeded"
    assert messages[-1]["map_result"]["itinerary"]
    assert len(itinerary_scenario.drafts) == len(itinerary_scenario.reviews) == 1


def test_general_day_out_uses_outline_without_web_or_routes(
    client, login, settings, itinerary_scenario
):
    settings.tavily_api_key = "fake-tavily"
    itinerary_scenario.no_origin = True
    headers = login()
    session = client.post("/api/v1/conversations", headers=headers, json={}).json()["id"]
    path = f"/api/v1/conversations/{session}/messages"
    accepted = client.post(
        path,
        headers=headers,
        json={
            "content": "杭州一日游应该怎么玩",
            "client_message_id": "outline",
        },
    ).json()
    run = client.get(f"/api/v1/runs/{accepted['id']}", headers=headers).json()
    assert run["status"] == "succeeded", run
    message = client.get(path, headers=headers).json()[-1]
    assert message["map_result"]["outline"] and message["map_result"]["itinerary"] is None
    assert not itinerary_scenario.routes and not itinerary_scenario.queries
    assert "09:00" not in message["content"] and "2026-11-25" not in message["content"]
    assert "具体到达时间与交通尚未计算" in message["content"]


@pytest.mark.parametrize("code", ["TOKEN_BUDGET_EXCEEDED", "INVALID_AGENT_OUTPUT", "LLM_TIMEOUT"])
def test_final_failure_preserves_approved_candidates_and_idempotency(
    client,
    login,
    itinerary_scenario,
    monkeypatch,
    code,
):
    import app.workflows.itinerary as workflow

    async def fail(*args, **kwargs):
        raise AppError(code, "internal diagnostic", 502)

    monkeypatch.setattr(workflow, "structured_complete", fail)
    headers = login()
    run, messages, path, body = execute(client, headers)
    assert run["status"] == "partial" and run["error_code"] == code
    result = messages[-1]["map_result"]
    assert result["outline"]["candidate_only"] and result["itinerary"] is None
    assert result["outline"]["days"][0]["stops"][0]["duration_minutes"] is None
    assert {p["poi_id"] for p in result["places"]} == {"A", "B"}
    assert "09:00" not in messages[-1]["content"]
    assert "internal diagnostic" not in messages[-1]["content"]
    counts = len(itinerary_scenario.calls), len(itinerary_scenario.routes)
    repeated = client.post(path, headers=headers, json=body).json()
    assert repeated["id"] == run["id"] and repeated["status"] == "partial"
    assert counts == (len(itinerary_scenario.calls), len(itinerary_scenario.routes))
    assert len(client.get(path, headers=headers).json()) == 2
    assert client.get(path, headers=login("another")).status_code == 404


@pytest.mark.parametrize("code", ["CANCELLED", "RUN_TIMEOUT", "TOOL_FORBIDDEN", "STALE_REVIEW"])
def test_partial_delivery_cannot_bypass_execution_guards(
    client,
    login,
    itinerary_scenario,
    monkeypatch,
    code,
):
    import app.workflows.itinerary as workflow

    async def fail(*args, **kwargs):
        raise AppError(code, "guard", 409)

    monkeypatch.setattr(workflow, "structured_complete", fail)
    run, messages, _, _ = execute(client, login())
    assert run["status"] != "partial" and len(messages) == 1
    assert run["error_code"] == code


def test_optional_research_keeps_capacity_for_delivery(client, login, settings, itinerary_scenario):
    settings.tavily_api_key = "fake-tavily"
    settings.max_llm_calls_per_run = 7
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "succeeded", run
    assert messages[-1]["map_result"]["itinerary"]
    assert run["llm_calls"] <= 7
    assert not itinerary_scenario.queries


def test_budget_after_candidate_approval_does_not_discard_places(
    client,
    login,
    settings,
    itinerary_scenario,
):
    settings.max_llm_calls_per_run = 4
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "partial" and run["llm_calls"] == 4
    assert messages[-1]["map_result"]["outline"]["candidate_only"]


def test_malformed_blocker_does_not_silently_approve_a_draft(
    client,
    login,
    itinerary_scenario,
    monkeypatch,
):
    import app.workflows.itinerary as workflow
    from app.schemas.itinerary import PlanReview

    async def review(*args, **kwargs):
        return PlanReview(
            task_version=1,
            decision="revise",
            feedback="顺序有问题",
            blocking_issues=[
                {"kind": "user_constraint", "constraint": "requirements", "message": "顺序不合理"}
            ],
        )

    monkeypatch.setattr(workflow, "structured_complete", review)
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "partial"
    assert messages[-1]["map_result"]["itinerary"] is None
    assert messages[-1]["map_result"]["outline"]["candidate_only"]
