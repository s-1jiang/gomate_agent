import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import TypeAdapter

from app.core.errors import AppError
from app.core.identity import AuthContext
from app.db.repositories import AuthRepository, ConversationRepository, RunRepository
from app.integrations.contracts import ChatMessage
from app.jobs.repository import QueueRepository
from app.observability.provider import record_usage
from app.runtime.context import Node
from app.runtime.execution import AgentRuntime, ModelGateway
from app.runtime.repository import execution_summary
from app.tools.budget import RunBudget


def claimed(database, settings, name="owner"):
    user = AuthRepository(database).register(name, "test-hash")
    auth = AuthContext(user["id"], name)
    session = ConversationRepository(database, auth).create("runtime")["id"]
    config = settings.model_copy(update={"task_execution_mode": "queue"})
    run, _ = RunRepository(database, auth).accept(session, "one", "public test", config)
    run = RunRepository(database, auth).start(run["id"], "worker-one")
    runtime = AgentRuntime(database, auth, run, config)
    budget = RunBudget.create()
    budget.counts.update(
        {"llm": run["llm_calls"], "external": run["external_requests"], "tool": run["tool_calls"]}
    )
    budget.durable_reserve = runtime.repository.reserve_count
    return runtime, budget, auth, session


class Model:
    def __init__(self, usage=True, error=None):
        self.calls, self.usage, self.error = 0, usage, error

    async def complete(self, messages, budget, **kwargs):
        await budget.reserve("llm")
        await budget.reserve("external")
        self.calls += 1
        if self.error:
            raise self.error
        if self.usage:
            record_usage(
                {
                    "prompt_tokens": 100,
                    "completion_tokens": 50,
                    "prompt_cache_hit_tokens": 60,
                    "completion_tokens_details": {"reasoning_tokens": 20},
                }
            )
        return '{"kind":"answer","answer":"public result","tasks":[]}'


PROMPT = [ChatMessage(role="user", content="public question")]


def test_completed_model_and_tool_steps_are_reused_without_paying_twice(client, settings):
    runtime, budget, auth, _ = claimed(client.app.state.database, settings)
    model = Model()
    calls = []

    async def scenario():
        await runtime.bind({"public": "context"})
        gateway = ModelGateway(model, runtime)
        assert await gateway.complete(PROMPT, budget) == await gateway.complete(PROMPT, budget)

        async def tool():
            calls.append(1)
            await budget.reserve("tool")
            return ["public data"]

        for _ in range(2):
            assert await runtime.tool(
                Node("places", "places"), {"query": "public"}, tool, TypeAdapter(list[str])
            ) == ["public data"]

    asyncio.run(scenario())
    assert model.calls == len(calls) == 1
    info = execution_summary(client.app.state.database, auth, runtime.run["id"])
    assert [row["reuse_count"] for row in info["steps"]] == [1, 1]
    assert info["model_calls"][0]["input_tokens"] == 100
    assert info["model_calls"][0]["cache_hit_tokens"] == 60
    assert "public question" not in json.dumps(info)


def test_token_limit_denies_before_provider_and_debits_nothing(client, settings):
    settings.model_run_token_limit = 1
    runtime, budget, _, _ = claimed(client.app.state.database, settings)
    model = Model()
    with pytest.raises(AppError) as error:
        asyncio.run(ModelGateway(model, runtime).complete(PROMPT, budget))
    assert error.value.code == "TOKEN_BUDGET_EXCEEDED" and model.calls == 0
    with client.app.state.database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM model_accounts").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0] == 0


def test_optional_token_reserve_is_atomic_and_released_for_final_delivery(client, settings):
    settings.model_run_token_limit = 20000
    runtime, budget, _, _ = claimed(client.app.state.database, settings)
    model = Model()

    async def scenario():
        gateway = ModelGateway(model, runtime)
        with budget.optional_work(tokens=18000):
            with pytest.raises(AppError) as error:
                await gateway.complete(PROMPT, budget)
            assert error.value.code == "DELIVERY_RESERVE" and model.calls == 0
        with client.app.state.database.connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0] == 0
        await gateway.complete(PROMPT, budget)

    asyncio.run(scenario())
    assert model.calls == 1 and budget.counts["llm"] == 1


def test_cache_pricing_and_actual_settlement_are_idempotent(client, settings):
    settings.model_input_miss_price = 2000000
    settings.model_input_hit_price = 200000
    settings.model_output_price = 4000000
    settings.model_price_version = "test-v1"
    runtime, budget, auth, session = claimed(client.app.state.database, settings)
    asyncio.run(ModelGateway(Model(), runtime).complete(PROMPT, budget))
    info = execution_summary(client.app.state.database, auth, runtime.run["id"])
    call = info["model_calls"][0]
    assert call["actual_cost"] == 292 and call["reasoning_tokens"] == 20
    with client.app.state.database.connect() as connection:
        account = connection.execute(
            "SELECT tokens,cost FROM model_accounts WHERE account_key=?", ("user:" + auth.user_id,)
        ).fetchone()
        assert tuple(account) == (150, 292)
    # Conversation deletion cannot reset a user's daily budget or erase accounting.
    ConversationRepository(client.app.state.database, auth).delete(session)
    with client.app.state.database.connect() as connection:
        assert (
            connection.execute(
                "SELECT tokens FROM model_accounts WHERE account_key=?", ("user:" + auth.user_id,)
            ).fetchone()[0]
            == 150
        )
        row = connection.execute("SELECT run_id,state FROM model_calls").fetchone()
        assert row[0] is None and row[1] == "settled"


def test_exhausted_unknown_retries_keep_usage_and_block_further_recovery(client, settings):
    runtime, budget, auth, _ = claimed(client.app.state.database, settings)
    asyncio.run(runtime.bind({"public": "context"}))
    model = Model(error=AppError("LLM_TIMEOUT", "test timeout", 504))
    with pytest.raises(AppError):
        asyncio.run(ModelGateway(model, runtime).complete(PROMPT, budget))
    RunRepository(client.app.state.database, auth).fail(
        runtime.run["id"],
        runtime.run["fencing_token"],
        AppError("SERVICE_RESTARTED", "test", 503),
        budget.counts,
    )
    QueueRepository(client.app.state.database, settings).maintain(30)
    run = RunRepository(client.app.state.database, auth).get(runtime.run["id"])
    assert run["status"] == "interrupted" and run["error_code"] == "MODEL_RESULT_UNKNOWN"
    with client.app.state.database.connect() as connection:
        rows = connection.execute("SELECT state,reserved_tokens FROM model_calls").fetchall()
        assert len(rows) == 2 and all(row[0] == "unknown" and row[1] > 0 for row in rows)
        assert connection.execute(
            "SELECT tokens FROM model_accounts WHERE account_key=?", ("user:" + auth.user_id,)
        ).fetchone()[0] == sum(row[1] for row in rows)
    assert model.calls == 2


def test_missing_usage_with_known_result_can_reuse_output_but_keeps_debit(client, settings):
    runtime, budget, auth, _ = claimed(client.app.state.database, settings)
    model = Model(usage=False)
    gateway = ModelGateway(model, runtime)
    asyncio.run(gateway.complete(PROMPT, budget))
    asyncio.run(gateway.complete(PROMPT, budget))
    info = execution_summary(client.app.state.database, auth, runtime.run["id"])
    assert model.calls == 1 and info["steps"][0]["state"] == "succeeded"
    assert info["model_calls"][0]["state"] == "unknown"


def test_safe_recovery_fences_old_worker_and_restores_cached_results(client, settings):
    database = client.app.state.database
    runtime, budget, auth, _ = claimed(database, settings)
    model = Model()

    async def first():
        await runtime.bind({"public": "context"})
        return await ModelGateway(model, runtime).complete(PROMPT, budget)

    first_result = asyncio.run(first())
    old_fence = runtime.run["fencing_token"]
    RunRepository(database, auth).fail(
        runtime.run["id"], old_fence, AppError("SERVICE_RESTARTED", "test", 503), budget.counts
    )
    QueueRepository(database, settings).maintain(30)
    run = RunRepository(database, auth).start(runtime.run["id"], "worker-two")
    assert run["fencing_token"] > old_fence and run["recovery_count"] == 1
    RunRepository(database, auth).fail(
        run["id"],
        old_fence,
        AppError("CANCELLED", "stale", 409),
        {"tool": 0, "llm": 0, "external": 0},
    )
    restored = AgentRuntime(database, auth, run, settings)

    async def second():
        await restored.bind({"public": "context"})
        return await ModelGateway(model, restored).complete(PROMPT, budget)

    assert asyncio.run(second()) == first_result and model.calls == 1
    assert RunRepository(database, auth).get(run["id"])["status"] == "running"
    assert RunRepository(database, auth).active(run["id"], run["fencing_token"])


def test_global_concurrency_is_shared_across_independent_runtimes(client, settings):
    settings.model_global_concurrency = 1
    database = client.app.state.database
    runtimes = [claimed(database, settings, "user" + str(index))[0] for index in range(6)]

    def reserve(runtime):
        step, _ = runtime.repository.begin("test", "hash", Node("supervisor", "routing"), "model")
        try:
            runtime.repository.reserve_model(step, 100, 100)
            return True
        except AppError as error:
            assert error.code == "MODEL_CAPACITY"
            return False

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert list(pool.map(reserve, runtimes)).count(True) == 1


def test_context_drift_blocks_recovery_instead_of_silently_replanning(client, settings):
    runtime, _, _, _ = claimed(client.app.state.database, settings)
    asyncio.run(runtime.bind({"source_hash": "v1"}))
    with pytest.raises(AppError) as error:
        asyncio.run(runtime.bind({"source_hash": "v2"}))
    assert error.value.code == "RUN_CONTEXT_CHANGED"


def test_execution_and_budget_endpoints_are_owner_scoped(client, login):
    alice, bob = login("alice"), login("bob")
    session = client.post("/api/v1/conversations", headers=alice, json={}).json()["id"]
    client.app.state.chat.model = Model()
    response = client.post(
        f"/api/v1/conversations/{session}/messages",
        headers=alice,
        json={"content": "public question", "client_message_id": "one"},
    )
    run_id = response.json()["id"]
    info = client.get(f"/api/v1/runs/{run_id}/execution", headers=alice).json()
    assert info["trace_id"] == response.headers["x-request-id"]
    assert info["model_calls"][0]["state"] == "settled"
    assert client.get(f"/api/v1/runs/{run_id}/execution", headers=bob).status_code == 404
    assert client.get("/api/v1/usage/budget", headers=bob).json()["allocated_tokens"] == 0
    capabilities = client.get("/api/v1/agents/capabilities", headers=alice).json()
    assert {agent["agent"] for agent in capabilities} == {
        "supervisor",
        "places",
        "research",
        "transport",
        "itinerary",
    }
    assert all(tool["implemented"] for agent in capabilities for tool in agent["tools"])
    assert all(agent["responsibility"] for agent in capabilities)


def test_entire_workflow_replays_saved_nodes_after_worker_crash(client, settings, monkeypatch):
    class Crash(BaseException):
        pass

    database = client.app.state.database
    runtime, _, auth, session = claimed(database, settings)
    # Requeue the claimed fixture before handing it to the real ChatService.
    with database.connect(write=True) as connection:
        connection.execute("UPDATE runs SET status='queued' WHERE id=?", (runtime.run["id"],))
        connection.execute(
            "UPDATE run_jobs SET worker_id=NULL,heartbeat_at=NULL WHERE run_id=?",
            (runtime.run["id"],),
        )
    service = client.app.state.chat
    model = Model()
    service.model = model
    original = RunRepository.finish

    def crash_before_commit(*args, **kwargs):
        raise Crash()

    monkeypatch.setattr(RunRepository, "finish", crash_before_commit)
    with pytest.raises(Crash):
        asyncio.run(service.run(auth, runtime.run["id"], worker_id="worker-crashed"))
    monkeypatch.setattr(RunRepository, "finish", original)
    with database.connect(write=True) as connection:
        connection.execute(
            "UPDATE run_jobs SET heartbeat_at=1 WHERE run_id=?", (runtime.run["id"],)
        )
    QueueRepository(database, settings).maintain(30)
    asyncio.run(service.run(auth, runtime.run["id"], worker_id="worker-recovered"))
    run = RunRepository(database, auth).get(runtime.run["id"])
    assert run["status"] == "succeeded" and run["recovery_count"] == 1
    assert model.calls == 1 and run["llm_calls"] == 1
    assert len(ConversationRepository(database, auth).messages(session, 100, None)) == 2


def test_unknown_usage_reconciliation_is_explicit_idempotent_and_auditable(client, settings):
    from app.runtime.reconcile import reconcile

    runtime, budget, auth, _ = claimed(client.app.state.database, settings)
    asyncio.run(ModelGateway(Model(usage=False), runtime).complete(PROMPT, budget))
    call = execution_summary(client.app.state.database, auth, runtime.run["id"])["model_calls"][0]
    usage = {"prompt_tokens": 100, "completion_tokens": 50}
    assert (
        reconcile(
            client.app.state.database, call["id"], usage, "provider-statement-123", "operator"
        )["status"]
        == "dry_run"
    )
    assert (
        execution_summary(client.app.state.database, auth, runtime.run["id"])["model_calls"][0][
            "state"
        ]
        == "unknown"
    )
    assert (
        reconcile(
            client.app.state.database,
            call["id"],
            usage,
            "provider-statement-123",
            "operator",
            apply=True,
        )["status"]
        == "settled"
    )
    assert (
        reconcile(
            client.app.state.database,
            call["id"],
            usage,
            "provider-statement-123",
            "operator",
            apply=True,
        )["status"]
        == "already_settled"
    )
    with pytest.raises(AppError):
        reconcile(
            client.app.state.database,
            call["id"],
            {"prompt_tokens": 1, "completion_tokens": 1},
            "other-evidence",
            "operator",
            apply=True,
        )


def test_provider_circuit_stops_further_requests_before_debit(client, settings):
    runtime, budget, auth, _ = claimed(client.app.state.database, settings)
    model = Model(error=AppError("PROVIDER_AUTH_FAILED", "test", 503))
    gateway = ModelGateway(model, runtime)
    with pytest.raises(AppError):
        asyncio.run(gateway.complete(PROMPT, budget))
    with pytest.raises(AppError) as error:
        asyncio.run(
            gateway.complete([ChatMessage(role="user", content="another question")], budget)
        )
    assert error.value.code == "MODEL_CIRCUIT_OPEN" and model.calls == 1
    assert (
        len(execution_summary(client.app.state.database, auth, runtime.run["id"])["model_calls"])
        == 1
    )


def test_pre_dispatch_failure_refunds_reservation(client, settings):
    runtime, budget, _, _ = claimed(client.app.state.database, settings)

    class NotSent:
        tracks_dispatch = True

        async def complete(self, *args, **kwargs):
            raise AppError("PROVIDER_NOT_CONFIGURED", "test", 503)

    with pytest.raises(AppError):
        asyncio.run(ModelGateway(NotSent(), runtime).complete(PROMPT, budget))
    with client.app.state.database.connect() as connection:
        assert connection.execute("SELECT state FROM model_calls").fetchone()[0] == "released"
        assert (
            connection.execute(
                "SELECT tokens FROM model_accounts WHERE account_key='global'"
            ).fetchone()[0]
            == 0
        )
