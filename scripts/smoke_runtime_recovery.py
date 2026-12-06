"""Hard-kill worker tests on isolated PostgreSQL + a TEST RabbitMQ; no paid providers."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.db.database import Database
from app.db.repositories import RunRepository
from app.jobs.broker import RabbitBroker
from app.main import create_app
from app.observability.provider import observe_provider, record_usage
from app.services.chat import ChatService
from app.worker import QueueWorker
from eval.database import evaluation_database


def config(directory, queue):
    return Settings(
        _env_file=None,
        database_path=Path(directory) / "unused.db",
        database_url=os.environ["GOMATE_QUEUE_TEST_DATABASE_URL"],
        task_execution_mode="queue",
        rabbitmq_queue=queue,
        deepseek_api_key="",
        amap_web_service_key="",
        tavily_api_key="",
        run_timeout_seconds=120,
        worker_stale_seconds=15,
        worker_concurrency=1,
    )


async def worker(directory, queue, mode):
    settings = config(directory, queue)
    database = Database.from_settings(settings)
    database.migrate()
    folder = Path(directory)

    class Model:
        @observe_provider("deepseek", "completion")
        async def complete(self, prompt, budget, **kwargs):
            await budget.reserve("llm")
            await budget.reserve("external")
            with (folder / "executions").open("a") as output:
                output.write("generation\n")
            if mode == "unknown":
                (folder / "ready").touch()
                while True:
                    await asyncio.sleep(0.05)
            record_usage({"prompt_tokens": 10, "completion_tokens": 5})
            return json.dumps({"kind": "answer", "answer": "RECOVERED_RESULT", "tasks": []})

    if mode == "checkpoint":

        def hold(*args, **kwargs):
            (folder / "ready").touch()
            while True:
                time.sleep(0.05)

        RunRepository.finish = hold
    queue_worker = QueueWorker(database, settings, service=ChatService(database, settings, Model()))
    try:
        await queue_worker.run()
    finally:
        database.close()


def wait_until(check, seconds=55):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.1)
    raise AssertionError("Recovery smoke timed out")


def run_case(mode):
    queue = "gomate.runtime.smoke." + uuid4().hex
    children = []
    environment = os.environ.copy()
    environment["PYTHONPATH"] = (
        str(Path(__file__).resolve().parents[1]) + os.pathsep + environment.get("PYTHONPATH", "")
    )
    with tempfile.TemporaryDirectory(prefix="gomate-runtime-") as directory:
        settings = config(directory, queue)
        app = create_app(settings)
        try:
            with TestClient(app) as client:
                credentials = {
                    "username": "smoke_" + uuid4().hex[:12],
                    "password": "synthetic-test-password",
                }
                assert client.post("/api/v1/auth/register", json=credentials).status_code == 201
                headers = {
                    "Authorization": "Bearer "
                    + client.post("/api/v1/auth/login", json=credentials).json()["access_token"]
                }
                session = client.post("/api/v1/conversations", headers=headers, json={}).json()[
                    "id"
                ]
                accepted = client.post(
                    f"/api/v1/conversations/{session}/messages",
                    headers=headers,
                    json={"content": "Public recovery test", "client_message_id": "one"},
                )
                assert accepted.status_code == 202
                run_id = accepted.json()["id"]
                child = subprocess.Popen(
                    [sys.executable, __file__, "worker", directory, queue, mode], env=environment
                )
                children.append(child)
                wait_until(lambda: Path(directory, "ready").exists())
                child.kill()
                child.wait(timeout=10)
                print("KILLED_WORKER mode=" + mode, flush=True)
                replacement = subprocess.Popen(
                    [sys.executable, __file__, "worker", directory, queue, "normal"],
                    env=environment,
                )
                children.append(replacement)
                path = "/api/v1/runs/" + run_id
                expected = "succeeded"
                wait_until(lambda: client.get(path, headers=headers).json()["status"] == expected)
                run = client.get(path, headers=headers).json()
                details = client.get(path + "/execution", headers=headers).json()
                attempts = 1 if mode == "checkpoint" else 2
                assert (
                    Path(directory, "executions").read_text().splitlines()
                    == ["generation"] * attempts
                )
                assert run["llm_calls"] == attempts and len(details["model_calls"]) == attempts
                assert details["recovery_count"] == 1
                if mode == "checkpoint":
                    assert any(step["reuse_count"] for step in details["steps"])
                    assert details["model_calls"][0]["state"] == "settled"
                else:
                    unknown = next(
                        call for call in details["model_calls"] if call["state"] == "unknown"
                    )
                    assert sum(call["state"] == "settled" for call in details["model_calls"]) == 1
                    assert (
                        client.get("/api/v1/usage/budget", headers=headers).json()[
                            "allocated_tokens"
                        ]
                        == unknown["reserved_tokens"] + 15
                    )
                messages = client.get(
                    f"/api/v1/conversations/{session}/messages", headers=headers
                ).json()
                assert messages[-1]["content"] == "RECOVERED_RESULT" and len(messages) == 2
                print(
                    "PASS: hard worker kill "
                    + mode
                    + "; bounded generation, fenced state and retained accounting",
                    flush=True,
                )
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=10)

            async def cleanup():
                broker = RabbitBroker(settings)
                try:
                    await broker.connect()
                    await broker.queue.delete(if_unused=False, if_empty=False)
                finally:
                    await broker.close()

            asyncio.run(cleanup())


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "worker":
        asyncio.run(worker(*sys.argv[2:5]))
        return
    with evaluation_database(Settings(_env_file=None, database_url=""), "postgresql") as scoped:
        os.environ["GOMATE_QUEUE_TEST_DATABASE_URL"] = scoped.database_url.get_secret_value()
        for mode in ("checkpoint", "unknown"):
            run_case(mode)


if __name__ == "__main__":
    main()
