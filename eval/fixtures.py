"""Deterministic substitutes for external APIs, independent of scoring expectations.

They test orchestration contracts, NOT real model decision quality or POI accuracy.
"""

import json
from datetime import datetime, timedelta, timezone

import httpx

from app.integrations.amap import AMapClient
from app.integrations.deepseek import DeepSeekClient
from app.integrations.tavily import TavilyClient
from eval.expert_fixtures import expert_reply, knowledge_reply

FIXTURE_VERSION = "public-synthetic-v1"


class FixtureProviders:
    def __init__(self):
        self.case, self.turn = None, 0
        self.review_rounds = {}

    def activate(self, case, turn):
        self.case, self.turn = case, turn
        self.review_rounds = {}

    @property
    def spec(self):
        return self.case.fixture[self.turn]

    def install(self, app, settings):
        app.state.chat.model = DeepSeekClient(settings, transport=httpx.MockTransport(self.model))
        app.state.chat.map_provider = AMapClient(settings, transport=httpx.MockTransport(self.maps))
        app.state.chat.web_provider = TavilyClient(
            settings, transport=httpx.MockTransport(self.web)
        )

    async def model(self, request):
        body = json.loads(request.content)
        system = body["messages"][0]["content"]
        if self.case.fault == "model_timeout":
            raise httpx.ReadTimeout("synthetic timeout")
        if self.case.fault == "model_unavailable":
            return httpx.Response(503)
        if self.case.fault in {"model_json", "model_empty"}:
            raw = '{"unexpected":true}' if self.case.fault == "model_json" else "   "
        else:
            raw = json.dumps(self.model_reply(system, body["messages"]), ensure_ascii=False)
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": raw}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            },
        )

    def model_reply(self, system, messages):
        spec = self.spec
        if (decision := knowledge_reply(messages)) is not None:
            return decision
        if "搜索实际地点" in system:
            if spec.kind in {"answer", "clarify"}:
                answer = (
                    "请告诉我所在城市或附近地标。"
                    if spec.kind == "clarify"
                    else "可以根据目标安排活动。"
                )
                if self.case.knowledge:
                    rows = []
                    for message in reversed(messages[:-1]):
                        try:
                            evidence = json.loads(message["content"])
                        except ValueError:
                            continue
                        if (
                            isinstance(evidence, dict)
                            and evidence.get("_data_context", {}).get("type") == "retrieval_sources"
                        ):
                            rows = evidence["sources"]
                            break
                    answer = rows[0]["text"] + " [R1]" if rows else "暂未找到相关资料。"
                return {"kind": spec.kind, "answer": answer, "tasks": []}
            tasks = [
                {
                    "agent": "places",
                    "purpose": spec.agent if spec.agent in ("dining", "activity") else "general",
                    "keyword": spec.keyword,
                    "instruction": "按当前用户需求查找合适地点",
                }
            ]
            if spec.kind == "nearby" and spec.combine:
                tasks.append({"agent": "activity", "keyword": "公园", "instruction": "附近散步"})
            result = {
                "kind": spec.kind,
                "city": self.case.city,
                "tasks": tasks,
                "anchor_name": spec.anchor,
                "area_limit": spec.area_count,
                "recommendation_count": spec.quantity,
                "nearby_mode": "combine" if spec.combine else "alternatives",
                "more_options": spec.more,
            }
            if spec.kind == "plan":
                start = (datetime.now(timezone(timedelta(hours=8))) + timedelta(days=1)).replace(
                    hour=9, minute=0, second=0, microsecond=0
                )
                result["trip"] = {
                    "days": [
                        {
                            "start_at": start.isoformat(),
                            "end_at": (start + timedelta(hours=8)).isoformat(),
                        }
                    ],
                    "mode": spec.mode,
                    "origin_name": "评测车站" if spec.return_trip else "",
                    "return_to_origin": spec.return_trip,
                }
            return result
        data = json.loads(messages[-1]["content"])
        if "选择推荐区域" in system:
            return {"area_ids": [row["poi_id"] for row in data["areas"]][: spec.area_count]}
        if "只负责自己的任务" in system:
            goal = data.get("recommendation_request") or {}
            amount = goal.get("requested_count") or 8
            if goal.get("more_options"):
                amount += len(goal.get("previous_places", []))
            return {"keyword": data["assignment"]["keyword"], "city": data["city"], "limit": amount}
        if (reply := expert_reply(system, data)) is not None:
            return reply
        if "你是方案组合 Agent" in system:
            return {
                "title": "公开样例行程",
                "summary": "在同城轻松游览。",
                "days": [
                    {
                        "window_index": 0,
                        "stops": [
                            {
                                "poi_id": row["poi_id"],
                                "duration_minutes": 45,
                                "kind": "visit",
                                "reason": "适合顺路游览",
                                "activities": [{"text": "慢走并留时间休息", "evidence_ids": []}],
                                "practical_info": [],
                            }
                            for row in data["places"][:2]
                        ],
                    }
                ],
            }
        if "审查完整游玩行程" in system:
            return {
                "decision": "approve",
                "task_version": data["task_version"],
                "answer": "安排可行。",
            }
        candidates = data["candidates"]
        goal = data.get("recommendation_request") or {}
        if goal.get("more_options"):
            previous = {row["poi_id"] for row in goal.get("previous_places", [])}
            candidates = [row for row in candidates if row["poi_id"] not in previous]
        if (
            goal.get("mode") == "alternatives"
            or goal.get("selection_scope") == "primary_destination"
        ):
            candidates = candidates[: goal.get("requested_count") or spec.quantity]
        elif spec.kind == "plan":
            candidates = candidates[:2]
        else:
            candidates = [
                next(row for row in candidates if row["task_id"] == task["task_id"])
                for task in data["tasks"]
                if any(row["task_id"] == task["task_id"] for row in candidates)
            ]
        return {
            "decision": "approve",
            "answer": "可以参考这些地点。" if candidates else "暂未找到合适地点。",
            "selected_ids": [row["evidence_id"] for row in candidates],
        }

    async def maps(self, request):
        fault = self.case.fault
        direction = "/direction/" in request.url.path
        if fault == "map_timeout" and not direction:
            raise httpx.ReadTimeout("synthetic timeout")
        if fault in {"map_auth", "map_rate"} and not direction:
            return httpx.Response(
                200, json={"status": "0", "infocode": "10001" if fault == "map_auth" else "10003"}
            )
        if fault == "map_unavailable" and not direction:
            return httpx.Response(503)
        if direction:
            if fault == "route_auth":
                return httpx.Response(403)
            if fault == "route_unavailable":
                return httpx.Response(503)
            transit = request.url.path.endswith("transit/integrated")
            paths = (
                []
                if fault == "no_route"
                else [{"distance": "500", "cost": {"duration": "600"}, "segments": [], "steps": []}]
            )
            return httpx.Response(
                200, json={"status": "1", "route": {"transits" if transit else "paths": paths}}
            )
        keyword = request.url.params["keywords"]
        page, size = int(request.url.params["page_num"]), int(request.url.params["page_size"])
        if fault == "no_results":
            rows = []
        elif keyword == "评测车站":
            rows = [self.poi("ORIGIN", "评测车站", 0)]
        elif self.spec.anchor and keyword == self.spec.anchor:
            if "校区" in keyword:
                rows = [self.poi("CAMPUS1", keyword, 0)]
            else:
                rows = [
                    self.poi("CAMPUS1", keyword + "(凌水校区)", 0),
                    self.poi("CAMPUS2", keyword + "(一二九校区)", 1),
                ]
        else:
            prefix = "COFFEE" if "咖啡" in keyword else "PLACE" + str(sum(map(ord, keyword)))
            rows = [
                self.poi(f"{prefix}{index:02}", f"评测{keyword}{index + 1:02}", index)
                for index in range(40)
            ]
        return httpx.Response(
            200, json={"status": "1", "pois": rows[(page - 1) * size : page * size]}
        )

    def poi(self, key, name, index):
        return {
            "id": key,
            "name": name,
            "location": f"121.54,{38.88 + index * 0.0001}",
            "citycode": "0411",
            "cityname": self.case.city,
            "address": "公开虚构样例路",
            "type": "评测样例",
        }

    async def web(self, request):
        return httpx.Response(200, json={"results": []})
