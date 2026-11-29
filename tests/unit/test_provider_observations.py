import asyncio

import pytest

from app.observability.provider import observe_provider, record_run, record_usage


class Recorder:
    def __init__(self):
        self.rows = []

    def record_provider(self, row):
        self.rows.append(dict(row))


def test_parallel_runs_keep_their_usage_and_identity_separate():
    recorder = Recorder()

    @observe_provider("deepseek", "completion")
    async def call(value):
        await asyncio.sleep(0)
        record_usage({"prompt_tokens": value, "completion_tokens": 2})
        return value

    async def scenario():
        async def one(run, value):
            with record_run(recorder, run):
                return await call(value)

        assert await asyncio.gather(one("run-a", 11), one("run-b", 22)) == [11, 22]

    asyncio.run(scenario())
    assert {row["run_id"]: row["input_tokens"] for row in recorder.rows} == {
        "run-a": 11,
        "run-b": 22,
    }
    assert all(row["status"] == "succeeded" for row in recorder.rows)


def test_cancellation_is_observed_and_propagated():
    recorder = Recorder()

    @observe_provider("amap", "places")
    async def wait(entered):
        entered.set()
        await asyncio.Event().wait()

    async def scenario():
        entered = asyncio.Event()
        with record_run(recorder, "cancel-run"):
            task = asyncio.create_task(wait(entered))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert len(recorder.rows) == 1 and recorder.rows[0]["status"] == "cancelled"


def test_missing_or_malformed_token_usage_remains_unknown():
    recorder = Recorder()

    @observe_provider("deepseek", "completion")
    async def call():
        record_usage({"prompt_tokens": True, "completion_tokens": -1})

    async def scenario():
        with record_run(recorder, "usage-run"):
            await call()

    asyncio.run(scenario())
    assert recorder.rows[0]["input_tokens"] is None
    assert recorder.rows[0]["output_tokens"] is None
