import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.core.errors import AppError
from app.core.identity import AuthContext
from app.db.database import Database
from app.db.repositories import AuthRepository, ConversationRepository, RunRepository
from app.jobs.repository import QueueRepository
from app.runtime.context import Node
from app.runtime.execution import AgentRuntime


def active(database, settings, name):
    user = AuthRepository(database).register(name, "test-hash")
    auth = AuthContext(user["id"], name)
    session = ConversationRepository(database, auth).create("public")["id"]
    config = settings.model_copy(update={"task_execution_mode": "queue"})
    run, _ = RunRepository(database, auth).accept(session, "one", "public", config)
    run = RunRepository(database, auth).start(run["id"], "worker-one")
    runtime = AgentRuntime(database, auth, run, config)
    asyncio.run(runtime.bind({"test": "public"}))
    return runtime, auth


def test_postgres_model_admission_is_atomic_across_connection_pools(pg_database, pg_settings):
    config = pg_settings.model_copy(update={"model_global_concurrency": 3})
    owners = [active(pg_database, config, "owner" + str(i)) for i in range(9)]

    def reserve(item):
        runtime, auth = item
        database = Database.from_settings(config)
        try:
            independent = AgentRuntime(database, auth, runtime.run, config)
            step, _ = independent.repository.begin(
                "test", "hash", Node("supervisor", "routing"), "model"
            )
            try:
                independent.repository.reserve_model(step, 100, 100)
                return "accepted"
            except AppError as error:
                return error.code
        finally:
            database.close()

    with ThreadPoolExecutor(max_workers=9) as pool:
        outcomes = list(pool.map(reserve, owners))
    assert outcomes.count("accepted") == 3 and outcomes.count("MODEL_CAPACITY") == 6
    with pg_database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0] == 3
        assert (
            connection.execute(
                "SELECT tokens FROM model_accounts WHERE account_key='global'"
            ).fetchone()[0]
            == 600
        )


def test_postgres_daily_budget_settlement_and_rejection_are_atomic(pg_database, pg_settings):
    config = pg_settings.model_copy(update={"model_user_daily_token_limit": 250})
    runtime, auth = active(pg_database, config, "owner")
    first, _ = runtime.repository.begin("one", "hash", Node("supervisor", "routing"), "model")
    call = runtime.repository.reserve_model(first, 100, 100)
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "cache_hit_tokens": 60,
        "cache_miss_tokens": 40,
        "reasoning_tokens": None,
    }
    runtime.repository.finish_model(call, first, usage, "public output")
    runtime.repository.settle(call, usage)
    second, _ = runtime.repository.begin("two", "hash", Node("supervisor", "routing"), "model")
    with pytest.raises(AppError) as error:
        runtime.repository.reserve_model(second, 100, 100)
    assert error.value.code == "TOKEN_BUDGET_EXCEEDED"
    with pg_database.connect() as connection:
        assert (
            connection.execute(
                "SELECT tokens FROM model_accounts WHERE account_key=?", ("user:" + auth.user_id,)
            ).fetchone()[0]
            == 150
        )
        assert connection.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0] == 1


def test_parallel_recovery_queues_a_checkpointed_run_only_once(pg_database, pg_settings):
    runtime, auth = active(pg_database, pg_settings, "owner")
    step, _ = runtime.repository.begin("tool", "hash", Node("places", "places"), "tool")
    runtime.repository.complete_step(step, ["public result"])
    RunRepository(pg_database, auth).fail(
        runtime.run["id"],
        runtime.run["fencing_token"],
        AppError("SERVICE_RESTARTED", "test", 503),
        {"llm": 0, "tool": 0, "external": 0},
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: QueueRepository(pg_database, pg_settings).maintain(30), range(2)))
    run = RunRepository(pg_database, auth).get(runtime.run["id"])
    assert run["status"] == "queued" and run["recovery_count"] == 1
    with pg_database.connect() as connection:
        assert (
            connection.execute(
                "SELECT fencing_token FROM session_leases WHERE run_id=?", (run["id"],)
            ).fetchone()[0]
            == runtime.run["fencing_token"] + 1
        )


def test_competing_unknown_retries_claim_one_new_attempt(pg_database, pg_settings):
    runtime, auth = active(pg_database, pg_settings, "owner")
    node = Node("supervisor", "routing")
    step, _ = runtime.repository.begin("model", "hash", node, "model")
    call = runtime.repository.reserve_model(step, 100, 100)
    runtime.repository.sent(call, step)
    runtime.repository.settle(call)
    runtime.repository.fail_step(step, "LLM_TIMEOUT", unknown=True)

    def retry(_):
        database = Database.from_settings(pg_settings)
        try:
            independent = AgentRuntime(database, auth, runtime.run, pg_settings)
            new_step, _ = independent.repository.begin("model", "hash", node, "model")
            new_call = independent.repository.reserve_model(new_step, 100, 100)
            independent.repository.sent(new_call, new_step)
            return "accepted"
        except AppError as exc:
            return exc.code
        finally:
            database.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(retry, range(8)))
    assert results.count("accepted") == 1 and results.count("STEP_BUSY") == 7
    with pg_database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0] == 2
        assert (
            connection.execute(
                "SELECT tokens FROM model_accounts WHERE account_key='global'"
            ).fetchone()[0]
            == 400
        )


@pytest.mark.parametrize("retries", [0, 1])
def test_uncertain_sent_call_recovers_with_limit_and_retains_debit(
    pg_database, pg_settings, retries
):
    pg_settings.model_unknown_max_retries = retries
    runtime, auth = active(pg_database, pg_settings, "owner")
    step, _ = runtime.repository.begin("model", "hash", Node("supervisor", "routing"), "model")
    call = runtime.repository.reserve_model(step, 100, 100)
    runtime.repository.sent(call, step)
    with pg_database.connect(write=True) as connection:
        connection.execute(
            "UPDATE run_jobs SET heartbeat_at=1 WHERE run_id=?", (runtime.run["id"],)
        )
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: QueueRepository(pg_database, pg_settings).maintain(30), range(2)))
    run = RunRepository(pg_database, auth).get(runtime.run["id"])
    if retries:
        assert run["status"] == "queued" and run["recovery_count"] == 1
        assert run["deadline"] == runtime.run["deadline"]
    else:
        assert run["status"] == "interrupted" and run["error_code"] == "MODEL_RESULT_UNKNOWN"
    with pg_database.connect() as connection:
        assert (
            connection.execute("SELECT state FROM model_calls WHERE id=?", (call,)).fetchone()[0]
            == "unknown"
        )
        assert (
            connection.execute(
                "SELECT tokens FROM model_accounts WHERE account_key=?", ("user:" + auth.user_id,)
            ).fetchone()[0]
            == 200
        )
    if retries:
        restored = RunRepository(pg_database, auth).start(run["id"], "replacement")
        replacement = AgentRuntime(pg_database, auth, restored, pg_settings)
        new_step, _ = replacement.repository.begin(
            "model", "hash", Node("supervisor", "routing"), "model"
        )
        new_call = replacement.repository.reserve_model(new_step, 100, 100)
        replacement.repository.sent(new_call, new_step)
        with pg_database.connect(write=True) as connection:
            connection.execute("UPDATE run_jobs SET heartbeat_at=1 WHERE run_id=?", (run["id"],))
        QueueRepository(pg_database, pg_settings).maintain(30)
        stopped = RunRepository(pg_database, auth).get(run["id"])
        assert stopped["error_code"] == "MODEL_RESULT_UNKNOWN" and stopped["recovery_count"] == 1
        with pg_database.connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0] == 2
            assert (
                connection.execute(
                    "SELECT tokens FROM model_accounts WHERE account_key='global'"
                ).fetchone()[0]
                == 400
            )
