"""Opt-in regression for a public travel question after unrelated synthetic history."""

import argparse
import json
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.integrations.deepseek import DeepSeekClient
from app.main import create_app
from app.schemas.maps import MapPlace, MapSearchResult


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    outputs = []

    class CapturedModel(DeepSeekClient):
        async def complete(self, *model_args, **model_kwargs):
            result = await super().complete(*model_args, **model_kwargs)
            outputs.append(result)
            return result

    with tempfile.TemporaryDirectory(prefix="gomate-confirmation-") as directory:
        config = Settings(
            database_url="", database_path=Path(directory) / "test.db", task_execution_mode="inline"
        )
        if not (
            config.deepseek_api_key.get_secret_value()
            and config.amap_web_service_key.get_secret_value()
        ):
            raise SystemExit("Missing configured model or map credentials")
        app = create_app(config)
        app.state.chat.model = CapturedModel(config)
        with TestClient(app) as client:
            credentials = {"username": "confirmation_smoke", "password": "local-test-only-123"}
            client.post("/api/v1/auth/register", json=credentials).raise_for_status()
            token = client.post("/api/v1/auth/login", json=credentials).json()["access_token"]
            headers = {"Authorization": "Bearer " + token}
            session = client.post("/api/v1/conversations", json={}, headers=headers).json()["id"]
            path = f"/api/v1/conversations/{session}/messages"
            now = datetime.now(UTC)
            # Deliberately synthetic older state: it must never become this turn's evidence.
            old_result = MapSearchResult(
                city="大连市",
                status="approved",
                review_rounds=0,
                searched_at=now,
                places=[
                    MapPlace(
                        provider="amap",
                        poi_id="synthetic-old-wanda",
                        name="高新万达旧密室推荐（测试数据）",
                        city="大连市",
                        city_code="0411",
                        address="历史测试地址",
                        category="娱乐",
                        district="",
                        location={
                            "longitude": 121.53,
                            "latitude": 38.86,
                            "coordinate_system": "GCJ02",
                        },
                        source_ref="amap:poi:synthetic-old-wanda",
                        fetched_at=now,
                        label="M1",
                        task_id="task-1",
                        agent="places",
                        purpose="activity",
                    )
                ],
            )
            history = [
                ("user", "高新万达有什么密室逃脱，多推荐几家", None),
                ("assistant", "高新万达的旧密室推荐。", old_result.model_dump_json()),
                ("user", "大连理工大学到大连交通大学怎么玩", None),
                (
                    "assistant",
                    "你问的是大连理工大学到大连交通大学一路怎么玩吧？可以安排半天到一天，"
                    "请告诉我出发时间、是否当天返回大连理工大学，再给你安排。",
                    None,
                ),
            ]
            with app.state.database.connect(write=True) as connection:
                user_id = connection.execute(
                    "SELECT user_id FROM conversations WHERE id = ?", (session,)
                ).fetchone()["user_id"]
                for index, (role, content, map_json) in enumerate(history):
                    connection.execute(
                        "INSERT INTO messages "
                        "(id, user_id, session_id, role, content, created_at, map_result_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            str(uuid4()),
                            user_id,
                            session,
                            role,
                            content,
                            (now - timedelta(seconds=10 - index)).isoformat(),
                            map_json,
                        ),
                    )
            accepted = client.post(
                path, headers=headers, json={"content": "对", "client_message_id": "confirmation"}
            )
            accepted.raise_for_status()
            run = client.get("/api/v1/runs/" + accepted.json()["id"], headers=headers).json()
            messages = client.get(path, headers=headers).json()
            message = messages[-1]
            args.output.write_text(
                json.dumps(
                    {"run": run, "message": message, "public_example_outputs": outputs},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            result = message.get("map_result") or {}
            if run["status"] != "succeeded" or not result.get("outline"):
                raise SystemExit(
                    "Confirmation did not produce a successful outline; inspect report"
                )
            if result["outline"]["candidate_only"]:
                raise SystemExit("Confirmation only produced partial candidates")
            if "万达" in message["content"] or "交通大学" not in message["content"]:
                raise SystemExit("Confirmation drifted from the current university itinerary")
            print(
                json.dumps(
                    {
                        "status": run["status"],
                        "llm_calls": run["llm_calls"],
                        "tool_calls": run["tool_calls"],
                        "result": result["status"],
                    }
                )
            )
    print("PASS: live confirmation follows the latest topic; isolated test database")


if __name__ == "__main__":
    main()
