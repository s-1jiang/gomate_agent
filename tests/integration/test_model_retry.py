import asyncio
import json
import time

import httpx
import pytest

from app.core.errors import AppError
from app.db.repositories import ConversationRepository, RunRepository
from app.integrations.deepseek import DeepSeekClient
from app.jobs.repository import QueueRepository
from app.runtime.context import Node, validated_usage
from app.runtime.execution import AgentRuntime, ModelGateway
from app.runtime.repository import execution_summary
from tests.integration.test_agent_runtime import PROMPT, Model, claimed


class UncertainModel(Model):
    def __init__(self, failures=1, code="LLM_TIMEOUT", on_failure=None):
        super().__init__()
        self.failures, self.code, self.on_failure = failures, code, on_failure

    async def complete(self, messages, budget, **kwargs):
        self.error = (
            AppError(self.code, "test uncertainty", 504) if self.calls < self.failures else None
        )
        try:
            return await super().complete(messages, budget, **kwargs)
        except AppError:
            if self.on_failure:
                self.on_failure()
            raise


def details(runtime, auth):
    return execution_summary(runtime.repository.database, auth, runtime.run["id"])


@pytest.mark.parametrize("code", ["LLM_TIMEOUT", "PROVIDER_UNAVAILABLE"])
def test_unknown_retry_keeps_original_allocation_and_reuses_success(client, settings, code):
    runtime, budget, auth, _ = claimed(client.app.state.database, settings)
    model = UncertainModel(code=code)

    async def execute():
        gateway = ModelGateway(model, runtime)
        result = await gateway.complete(PROMPT, budget)
        assert await gateway.complete(PROMPT, budget) == result

    asyncio.run(execute())
    info = details(runtime, auth)
    old = next(call for call in info["model_calls"] if call["state"] == "unknown")
    new = next(call for call in info["model_calls"] if call["state"] == "settled")
    assert old["id"] != new["id"] and old["step_id"] == new["step_id"]
    assert model.calls == budget.counts["llm"] == budget.counts["external"] == 2
    assert info["steps"][0]["attempt"] == 2 and info["steps"][0]["reuse_count"] == 1
    with runtime.repository.database.connect() as connection:
        accounts = connection.execute("SELECT tokens FROM model_accounts").fetchall()
        assert all(row[0] == old["reserved_tokens"] + 150 for row in accounts)
    # Late usage settles only the original call, exactly once, without changing the new output.
    usage = validated_usage({"prompt_tokens": 40, "completion_tokens": 10})
    runtime.repository.settle(old["id"], usage)
    runtime.repository.settle(old["id"], usage)
    with runtime.repository.database.connect() as connection:
        assert all(row[0] == 200 for row in connection.execute("SELECT tokens FROM model_accounts"))


@pytest.mark.parametrize("retries", [0, 1, 2])
def test_unknown_retry_limit_survives_new_gateway_and_late_settlement(client, settings, retries):
    settings.model_unknown_max_retries = retries
    settings.model_circuit_enabled = False
    runtime, budget, auth, _ = claimed(client.app.state.database, settings)
    model = UncertainModel(failures=10)
    with pytest.raises(AppError, match="test uncertainty"):
        asyncio.run(ModelGateway(model, runtime).complete(PROMPT, budget))
    info = details(runtime, auth)
    assert model.calls == len(info["model_calls"]) == retries + 1
    for call in info["model_calls"]:
        runtime.repository.settle(
            call["id"], validated_usage({"prompt_tokens": 40, "completion_tokens": 10})
        )
    with pytest.raises(AppError) as error:
        asyncio.run(ModelGateway(model, runtime).complete(PROMPT, budget))
    assert error.value.code == "MODEL_RESULT_UNKNOWN" and model.calls == retries + 1


@pytest.mark.parametrize("limit", ["tokens", "cost", "llm", "external", "deadline", "cancel"])
def test_unknown_retry_obeys_original_limits(client, settings, limit):
    settings.model_input_miss_price = settings.model_output_price = 1000000
    settings.model_price_version = "retry-test"
    runtime, budget, auth, _ = claimed(client.app.state.database, settings)

    def constrain():
        if limit in {"tokens", "cost"}:
            call = details(runtime, auth)["model_calls"][0]
            if limit == "tokens":
                runtime.settings.model_run_token_limit = call["reserved_tokens"]
            else:
                runtime.settings.model_user_daily_cost_limit = call["reserved_cost"]
        elif limit in {"llm", "external"}:
            budget.limits[limit] = 1
        elif limit == "deadline":
            with runtime.repository.database.connect(write=True) as connection:
                connection.execute(
                    "UPDATE runs SET deadline=? WHERE id=?", (time.time() + 1, runtime.run["id"])
                )
        else:
            RunRepository(runtime.repository.database, auth).cancel(runtime.run["id"])

    model = UncertainModel(on_failure=constrain)
    with pytest.raises(AppError) as error:
        asyncio.run(ModelGateway(model, runtime).complete(PROMPT, budget))
    expected = {
        "tokens": "TOKEN_BUDGET_EXCEEDED",
        "cost": "COST_BUDGET_EXCEEDED",
        "llm": "BUDGET_EXCEEDED",
        "external": "BUDGET_EXCEEDED",
        "deadline": "LLM_TIMEOUT",
        "cancel": "CANCELLED",
    }
    assert error.value.code == expected[limit] and model.calls == 1
    calls = details(runtime, auth)["model_calls"]
    unknown = [call for call in calls if call["state"] == "unknown"]
    assert len(unknown) == 1 and unknown[0]["reserved_tokens"] > 0
    with runtime.repository.database.connect() as connection:
        assert (
            connection.execute(
                "SELECT tokens FROM model_accounts WHERE account_key='global'"
            ).fetchone()[0]
            == unknown[0]["reserved_tokens"]
        )


@pytest.mark.parametrize(
    "code",
    ["PROVIDER_AUTH_FAILED", "PROVIDER_BALANCE_LOW", "PROVIDER_BAD_REQUEST", "MODEL_REFUSED"],
)
def test_explicit_provider_failure_is_not_unknown_transport_retry(client, settings, code):
    runtime, budget, auth, _ = claimed(client.app.state.database, settings)
    model = UncertainModel(code=code)
    with pytest.raises(AppError) as error:
        asyncio.run(ModelGateway(model, runtime).complete(PROMPT, budget))
    assert error.value.code == code and model.calls == 1
    assert len(details(runtime, auth)["model_calls"]) == 1


def test_worker_recovery_retries_unknown_call_and_fences_late_output(client, settings):
    database = client.app.state.database
    runtime, _, auth, _ = claimed(database, settings)
    asyncio.run(runtime.bind({"context": "unchanged"}))
    node = Node("supervisor", "routing")
    old_step, _ = runtime.repository.begin("test", "hash", node, "model")
    old_call = runtime.repository.reserve_model(old_step, 100, 100)
    runtime.repository.sent(old_call, old_step)
    original_deadline = runtime.run["deadline"]
    with database.connect(write=True) as connection:
        connection.execute(
            "UPDATE run_jobs SET heartbeat_at=1 WHERE run_id=?", (runtime.run["id"],)
        )
    QueueRepository(database, settings).maintain(30)
    run = RunRepository(database, auth).start(runtime.run["id"], "replacement")
    assert run["recovery_count"] == 1 and run["deadline"] == original_deadline
    replacement = AgentRuntime(database, auth, run, settings)
    asyncio.run(replacement.bind({"context": "unchanged"}))
    new_step, reused = replacement.repository.begin("test", "hash", node, "model")
    assert not reused and new_step["attempt"] == 2
    new_call = replacement.repository.reserve_model(new_step, 100, 100)
    replacement.repository.sent(new_call, new_step)
    usage = validated_usage({"prompt_tokens": 80, "completion_tokens": 20})
    replacement.repository.finish_model(new_call, new_step, usage, "replacement output")
    with pytest.raises(AppError) as error:
        runtime.repository.finish_model(old_call, old_step, usage, "stale output")
    assert error.value.code == "CANCELLED"
    saved, reused = replacement.repository.begin("test", "hash", node, "model")
    assert reused and json.loads(saved["output_json"]) == "replacement output"
    with database.connect() as connection:
        assert (
            connection.execute(
                "SELECT tokens FROM model_accounts WHERE account_key='global'"
            ).fetchone()[0]
            == 200
        )


def test_retry_recovers_full_chat_without_duplicate_reply(client, settings):
    database = client.app.state.database
    runtime, _, auth, session = claimed(database, settings)
    with database.connect(write=True) as connection:
        connection.execute("UPDATE runs SET status='queued' WHERE id=?", (runtime.run["id"],))
        connection.execute(
            "UPDATE run_jobs SET worker_id=NULL WHERE run_id=?", (runtime.run["id"],)
        )
    service = client.app.state.chat
    service.model = UncertainModel()
    asyncio.run(service.run(auth, runtime.run["id"], worker_id="retry-worker"))
    asyncio.run(service.run(auth, runtime.run["id"], worker_id="duplicate-worker"))
    assert RunRepository(database, auth).get(runtime.run["id"])["status"] == "succeeded"
    assert service.model.calls == 2
    assert len(ConversationRepository(database, auth).messages(session, 100, None)) == 2


def test_same_worker_late_attempt_cannot_replace_retry_output(client, settings):
    runtime, _, auth, _ = claimed(client.app.state.database, settings)
    node = Node("supervisor", "routing")
    old_step, _ = runtime.repository.begin("test", "hash", node, "model")
    old_call = runtime.repository.reserve_model(old_step, 100, 100)
    runtime.repository.sent(old_call, old_step)
    with pytest.raises(AppError) as busy:
        runtime.repository.begin("test", "hash", node, "model")
    assert busy.value.code == "STEP_BUSY"
    runtime.repository.settle(old_call)
    runtime.repository.fail_step(old_step, "LLM_TIMEOUT", unknown=True)
    new_step, _ = runtime.repository.begin("test", "hash", node, "model")
    new_call = runtime.repository.reserve_model(new_step, 100, 100)
    runtime.repository.sent(new_call, new_step)
    usage = validated_usage({"prompt_tokens": 80, "completion_tokens": 20})
    runtime.repository.finish_model(new_call, new_step, usage, "current")
    with pytest.raises(AppError) as stale:
        runtime.repository.finish_model(old_call, old_step, usage, "late")
    assert stale.value.code == "CANCELLED"
    step, reused = runtime.repository.begin("test", "hash", node, "model")
    assert reused and json.loads(step["output_json"]) == "current"
    assert all(call["state"] == "settled" for call in details(runtime, auth)["model_calls"])


def test_coroutine_cancellation_never_starts_an_unknown_retry(client, settings):
    runtime, budget, auth, _ = claimed(client.app.state.database, settings)
    model = Model(error=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(ModelGateway(model, runtime).complete(PROMPT, budget))
    assert model.calls == 1 and details(runtime, auth)["model_calls"][0]["state"] == "unknown"


def test_real_adapter_timeout_retries_with_new_call_record(client, settings):
    runtime, budget, auth, _ = claimed(client.app.state.database, settings)
    runtime.settings.deepseek_api_key = "test-key"
    calls = []

    async def transport(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ReadTimeout("lost response")
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": "recovered"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            },
        )

    model = DeepSeekClient(runtime.settings, transport=httpx.MockTransport(transport))
    assert asyncio.run(ModelGateway(model, runtime).complete(PROMPT, budget)) == "recovered"
    assert len(calls) == 2 and len(details(runtime, auth)["model_calls"]) == 2
