import asyncio
import json

import httpx

from app.core.identity import AuthContext
from app.db.repositories import RunRepository
from app.integrations.deepseek import DeepSeekClient
from app.observability.repository import ObservationRepository
from app.services.chat import ChatService


def observed_run(client, headers, *, status=200, outcome="answer"):
    settings = client.app.state.settings
    settings.deepseek_api_key = "SECRET_PROVIDER_KEY_CANARY"

    async def provider(request):
        return httpx.Response(
            status,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "kind": outcome,
                                    "answer": "公开测试回答",
                                    "tasks": [],
                                }
                            )
                        },
                    }
                ],
                "usage": {"prompt_tokens": 17, "completion_tokens": 9},
            },
        )

    client.app.state.chat.model = DeepSeekClient(settings, transport=httpx.MockTransport(provider))
    session = client.post("/api/v1/conversations", headers=headers, json={}).json()["id"]
    response = client.post(
        f"/api/v1/conversations/{session}/messages",
        headers=headers,
        json={"content": "PRIVATE_PROMPT_CANARY", "client_message_id": "one"},
    )
    assert response.status_code == 202
    return session, response.json()["id"]


def test_persisted_run_diagnostics_and_summary_are_owner_scoped(client, login):
    alice, bob = login("alice"), login("bob")
    session, run_id = observed_run(client, alice)
    diagnostics = client.get(f"/api/v1/runs/{run_id}/diagnostics", headers=alice).json()
    assert diagnostics["business_outcome"] == "answer"
    assert diagnostics["timings"]["queue_ms"] >= 0
    assert diagnostics["timings"]["execution_ms"] >= 0
    assert len(diagnostics["provider_operations"]) == 1
    assert diagnostics["provider_operations"][0]["input_tokens"] == 17
    assert client.get(f"/api/v1/runs/{run_id}/diagnostics", headers=bob).status_code == 404
    summary = client.get("/api/v1/observability/summary", headers=alice).json()
    assert summary["runs"] == {"succeeded": 1}
    assert summary["token_usage"]["input_tokens"] == 17
    assert client.get("/api/v1/observability/summary", headers=bob).json()["runs"] == {}
    assert "PRIVATE_PROMPT_CANARY" not in json.dumps(diagnostics)
    assert "SECRET_PROVIDER_KEY_CANARY" not in json.dumps(diagnostics)
    client.delete("/api/v1/conversations/" + session, headers=alice)
    with client.app.state.database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM provider_observations").fetchone()[0] == 0


def test_provider_failure_is_classified_without_becoming_an_empty_business_result(client, login):
    headers = login()
    _, run_id = observed_run(client, headers, status=503)
    run = client.get("/api/v1/runs/" + run_id, headers=headers).json()
    assert run["status"] == "failed" and run["error_category"] == "provider_unavailable"
    diagnostics = client.get(f"/api/v1/runs/{run_id}/diagnostics", headers=headers).json()
    assert diagnostics["business_outcome"] is None
    summary = client.get("/api/v1/observability/summary", headers=headers).json()
    assert summary["errors"] == [
        {"category": "provider_unavailable", "origin": "provider", "count": 1}
    ]
    assert summary["provider_errors"][0]["category"] == "provider_unavailable"
    assert summary["token_usage"]["observed_operations"] == 0


def test_metrics_require_a_separate_secret_and_do_not_export_identity_labels(client, login):
    assert client.get("/internal/metrics").status_code == 404
    headers = login()
    _, run_id = observed_run(client, headers)
    client.app.state.settings.observability_token = "test-private-metrics-secret"
    assert client.get("/internal/metrics", headers=headers).status_code == 401
    response = client.get(
        "/internal/metrics", headers={"Authorization": "Bearer test-private-metrics-secret"}
    )
    assert response.status_code == 200
    assert "# TYPE gomate_runs gauge" in response.text
    assert 'gomate_runs{status="succeeded"} 1' in response.text
    assert run_id not in response.text and "PRIVATE_PROMPT_CANARY" not in response.text
    assert "user_id" not in response.text and "SECRET_PROVIDER_KEY_CANARY" not in response.text


def test_observation_storage_failure_cannot_replace_a_valid_answer(
    client, login, monkeypatch, caplog
):
    def unavailable(*args):
        raise RuntimeError("PRIVATE_DATABASE_ERROR_CANARY")

    monkeypatch.setattr(ObservationRepository, "record_provider", unavailable)
    headers = login()
    _, run_id = observed_run(client, headers)
    assert client.get("/api/v1/runs/" + run_id, headers=headers).json()["status"] == "succeeded"
    assert "provider_observation_write_failed" in caplog.text
    assert "PRIVATE_DATABASE_ERROR_CANARY" not in caplog.text


def test_http_errors_include_bounded_classification_and_no_private_inputs(client):
    response = client.post(
        "/api/v1/auth/login", json={"username": "nobody", "password": "invalid-password"}
    )
    assert response.status_code == 401
    assert response.json()["error"]["category"] == "authentication"
    assert "invalid-password" not in response.text


def test_independent_worker_service_persists_observations_for_the_api(client, login):
    headers = login()
    me = client.get("/api/v1/me", headers=headers).json()
    auth = AuthContext(me["id"], me["username"])
    session = client.post("/api/v1/conversations", headers=headers, json={}).json()["id"]
    settings = client.app.state.settings.model_copy(update={"task_execution_mode": "queue"})
    settings.deepseek_api_key = "fake"
    run, _ = RunRepository(client.app.state.database, auth).accept(
        session, "queued", "你好", settings
    )

    async def provider(request):
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "kind": "answer",
                                    "answer": "你好",
                                    "tasks": [],
                                }
                            )
                        }
                    }
                ]
            },
        )

    worker = ChatService(
        client.app.state.database,
        settings,
        DeepSeekClient(settings, transport=httpx.MockTransport(provider)),
    )
    asyncio.run(worker.run(auth, run["id"], worker_id="independent-worker"))
    response = client.get(f"/api/v1/runs/{run['id']}/diagnostics", headers=headers)
    assert response.json()["status"] == "succeeded"
    assert len(response.json()["provider_operations"]) == 1
    assert response.json()["provider_operations"][0]["input_tokens"] is None
