import asyncio
import json
from dataclasses import dataclass, field

import httpx
import pytest

from app.integrations.amap import AMapClient
from app.integrations.deepseek import DeepSeekClient
from app.integrations.tavily import TavilyClient
from eval.expert_fixtures import expert_reply


@dataclass
class Scenario:
    web: bool = False
    long_first: bool = False
    revise_first: bool = False
    soft_review: bool = False
    always_conflict: bool = False
    forged_source: bool = False
    forged_place: bool = False
    stale_review: bool = False
    no_origin: bool = False
    ambiguous_origin: bool = False
    prefixed_origin: bool = False
    route_failure: bool = False
    transit_gap: bool = False
    long_walk: bool = False
    walk_limit: int | None = None
    route_replan: bool = False
    route_auth_failure: bool = False
    route_transient_failure: bool = False
    web_failure: bool = False
    research_first: bool = False
    research_from_planner: bool = False
    corrupt_research: bool = False
    calls: list = field(default_factory=list)
    drafts: list = field(default_factory=list)
    reviews: list = field(default_factory=list)
    routes: list = field(default_factory=list)
    queries: list = field(default_factory=list)


def poi(poi_id, name, lon=120.15):
    return {
        "id": poi_id,
        "name": name,
        "location": f"{lon},30.25",
        "citycode": "0571",
        "cityname": "杭州市",
        "address": "测试地址",
        "type": "风景名胜",
    }


@pytest.fixture
def itinerary_scenario(client, settings):
    scenario = Scenario()
    settings.deepseek_api_key = "fake-deepseek"
    settings.amap_web_service_key = "fake-amap"

    async def model(request):
        body = json.loads(request.content)
        system = body["messages"][0]["content"]
        data = body["messages"][-1]["content"]
        scenario.calls.append(body)
        if "搜索实际地点" in system:
            answer = {
                "kind": "plan",
                "city": "杭州市",
                "tasks": [
                    {
                        "agent": "places",
                        "purpose": "activity",
                        "keyword": "公园",
                        "instruction": "安排轻松游玩",
                    }
                ],
                "trip": {
                    "days": [
                        {
                            "start_at": "2026-11-25T09:00:00+08:00",
                            "end_at": "2026-11-25T13:00:00+08:00",
                        }
                    ],
                    "origin_name": ""
                    if scenario.no_origin
                    else ("杭州市杭州东站" if scenario.prefixed_origin else "杭州东站"),
                    "return_to_origin": not scenario.no_origin,
                    "mode": "transit",
                    "party_size": 2,
                    "max_walking_meters": scenario.walk_limit,
                },
            }
        elif "只负责自己的任务" in system:
            revised = (scenario.research_first or scenario.research_from_planner) and json.loads(
                data
            ).get("revision_feedback")
            answer = {"keyword": "博物馆" if revised else "公园", "city": "杭州市", "limit": 5}
        elif (reply := expert_reply(system, json.loads(data))) is not None:
            answer = reply
            if scenario.corrupt_research and "整理检索资料" in system:
                answer["findings"][0]["evidence_ids"] = ["W2"]
        elif "你是方案组合 Agent" in system:
            payload = json.loads(data)
            scenario.drafts.append(payload)
            first = len(scenario.drafts) == 1
            long = scenario.always_conflict or (first and scenario.long_first)
            sources = payload["web_sources"]
            stops = []
            choices = (
                [item["poi_id"] for item in payload["places"]]
                if scenario.research_first or scenario.research_from_planner
                else ("A", "B")
            )
            for index, name in enumerate(choices):
                if name == "B" and scenario.route_replan and payload["unavailable_legs"]:
                    continue
                ids = [source["label"] for source in sources if source["poi_id"] == name]
                if scenario.forged_source:
                    ids = ["W999"]
                stops.append(
                    {
                        "poi_id": "FAKE" if scenario.forged_place else name,
                        "duration_minutes": 240 if long else (75 if index == 0 else 60),
                        "reason": "安排轻松散步与休息",
                        "activities": [{"text": "沿步道慢走拍照", "evidence_ids": ids}],
                        "practical_info": [{"text": "出发前确认预约", "evidence_ids": []}],
                    }
                )
            answer = {
                "title": "杭州半日游",
                "summary": "两站慢游，含返程；费用未核验。",
                "days": [{"window_index": 0, "stops": stops}],
            }
            if scenario.research_from_planner and first:
                answer.update(
                    decision="research",
                    feedback="补充博物馆和附近步道，保留出行时间和返程",
                    days=[],
                )
        elif "审查完整游玩行程" in system:
            payload = json.loads(data)
            scenario.reviews.append(payload)
            revise = scenario.revise_first and len(scenario.reviews) == 1
            answer = {
                "task_version": 99 if scenario.stale_review else payload["task_version"],
                "decision": "revise" if revise or scenario.soft_review else "approve",
                "feedback": "请保留第一站并增加休息安排" if revise else "",
                "answer": "行程已审查",
                "blocking_issues": [
                    {
                        "kind": "unsupported_claim",
                        "quote": "沿步道慢走拍照",
                        "message": "请保留第一站并增加休息安排",
                    }
                ]
                if revise
                else [],
                "suggestions": ["餐厅资料不足，步行还可以更少"] if scenario.soft_review else [],
            }
            if scenario.research_first and len(scenario.reviews) == 1:
                answer.update(
                    decision="research", feedback="补充博物馆和附近步道，保留原出行时间和返程要求"
                )
        else:
            payload = json.loads(data)
            answer = {
                "decision": "approve",
                "answer": "候选地点已核对",
                "selected_ids": [row["evidence_id"] for row in payload["candidates"]],
            }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})

    async def maps(request):
        if request.url.path == "/v5/place/text":
            if request.url.params["keywords"] in {"杭州东站", "杭州市杭州东站"}:
                rows = [poi("O", "杭州东站", 120.1)]
                if scenario.prefixed_origin:
                    rows.append(poi("O2", "杭州东站北广场", 120.11))
                if scenario.ambiguous_origin:
                    rows = [poi("O", "东站北广场"), poi("O2", "东站南广场")]
            elif request.url.params["keywords"] == "博物馆":
                rows = [poi("C", "城市博物馆"), poi("D", "滨河步道", 120.2)]
            else:
                rows = [poi("A", "湖畔公园"), poi("B", "文化公园", 120.2)]
            return httpx.Response(200, json={"status": "1", "pois": rows})
        if request.url.path == "/v5/direction/walking":
            scenario.routes.append({"mode": "walking", **dict(request.url.params)})
            if scenario.route_failure:
                return httpx.Response(200, json={"status": "1", "route": {"paths": []}})
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "route": {
                        "paths": [
                            {
                                "distance": "2500" if scenario.long_walk else "1418",
                                "cost": {"duration": "1134"},
                                "steps": [
                                    {
                                        "instruction": "沿步道走到下一站",
                                        "polyline": "120.15,30.25;120.2,30.25",
                                    }
                                ],
                            }
                        ]
                    },
                },
            )
        assert request.url.path == "/v5/direction/transit/integrated"
        assert request.url.params["city1"] == request.url.params["city2"] == "0571"
        assert request.url.params["date"] == "2026-11-25"
        assert request.url.params["show_fields"] == "cost,polyline"
        scenario.routes.append(dict(request.url.params))
        if scenario.route_auth_failure:
            return httpx.Response(200, json={"status": "0", "infocode": "10012"})
        if scenario.route_transient_failure and len(scenario.routes) == 1:
            return httpx.Response(503)
        middle_leg = request.url.params["origin"].startswith("120.150000") and request.url.params[
            "destination"
        ].startswith("120.200000")
        if scenario.route_failure or (
            (scenario.transit_gap or scenario.route_replan) and middle_leg
        ):
            return httpx.Response(200, json={"status": "1", "route": {"transits": []}})
        return httpx.Response(
            200,
            json={
                "status": "1",
                "route": {
                    "transits": [
                        {
                            "distance": "2000",
                            "cost": {"duration": "1200"},
                            "segments": [
                                {
                                    "walking": {"distance": "100", "steps": []},
                                    "bus": {
                                        "buslines": [
                                            {
                                                "name": "地铁1号线",
                                                "polyline": "120.1,30.25;120.2,30.25",
                                            }
                                        ]
                                    },
                                }
                            ],
                        }
                    ]
                },
            },
        )

    async def web(request):
        body = json.loads(request.content)
        assert request.url == "https://api.tavily.com/search"
        assert request.headers["authorization"] == "Bearer fake-tavily"
        assert body["include_answer"] is False and body["search_depth"] == "basic"
        assert "PRIVATE_CANARY" not in body["query"]
        scenario.queries.append(body["query"])
        if scenario.web_failure:
            return httpx.Response(401)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "公园介绍",
                        "url": "https://parks.example.org/" + str(len(scenario.queries)),
                        "content": "园内有步道，适合慢走。",
                    },
                    {"title": "bad", "url": "javascript:alert(1)", "content": "bad"},
                    {"title": "private", "url": "https://127.0.0.1/admin", "content": "bad"},
                ]
            },
        )

    service = client.app.state.chat
    service.model = DeepSeekClient(settings, transport=httpx.MockTransport(model))
    service.map_provider = AMapClient(settings, transport=httpx.MockTransport(maps))
    service.web_provider = TavilyClient(settings, transport=httpx.MockTransport(web))
    return scenario


def execute(client, headers):
    session = client.post("/api/v1/conversations", headers=headers, json={}).json()["id"]
    path = f"/api/v1/conversations/{session}/messages"
    body = {
        "content": "明天杭州东站9点出发，13点前返回，安排轻松的游玩。PRIVATE_CANARY",
        "client_message_id": "trip",
    }
    response = client.post(path, headers=headers, json=body)
    assert response.status_code == 202
    run = client.get("/api/v1/runs/" + response.json()["id"], headers=headers).json()
    return run, client.get(path, headers=headers).json(), path, body


def test_full_itinerary_uses_route_time_and_persists_replay_without_extra_calls(
    client, login, itinerary_scenario
):
    scenario = itinerary_scenario
    headers = login()
    run, messages, path, body = execute(client, headers)
    assert run["status"] == "succeeded", run
    result = messages[-1]["map_result"]
    plan = result["itinerary"]
    day = plan["days"][0]
    assert day["stops"][0]["arrival_at"] == "2026-11-25T09:30:00+08:00"
    assert day["stops"][0]["departure_at"] == "2026-11-25T10:45:00+08:00"
    assert day["finish_at"] == "2026-11-25T12:45:00+08:00"
    assert day["spare_minutes"] == 15 and len(day["legs"]) == 3
    assert day["legs"][-1]["destination_poi_id"] == "O"
    assert day["legs"][0]["paths"] == [[[120.1, 30.25], [120.2, 30.25]]]
    assert plan["origin"]["poi_id"] == "O"
    assert plan["warnings"] == ["出发前请确认开放和预约信息。"]
    assert result["events"] == run["workflow_events"]
    assert (run["llm_calls"], run["external_requests"], run["tool_calls"]) == (7, 12, 5)
    assert client.post(path, headers=headers, json=body).json()["id"] == run["id"]
    assert len(scenario.calls) == 7 and len(scenario.routes) == 3
    assert client.get(path, headers=login("other")).status_code == 404


def test_supervisor_can_return_from_itinerary_review_to_candidate_search(
    client, login, itinerary_scenario
):
    scenario = itinerary_scenario
    scenario.research_first = True
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "succeeded", run
    result = messages[-1]["map_result"]
    assert {place["poi_id"] for place in result["places"]} == {"C", "D"}
    assert len(scenario.drafts) == 2 and len(scenario.reviews) == 2
    assert scenario.drafts[0]["request"] == scenario.drafts[1]["request"]
    assert any(event["summary"] == "返回候选搜索阶段补充地点" for event in run["workflow_events"])


def test_time_conflict_returns_to_planner_without_repeating_research(
    client, login, itinerary_scenario
):
    scenario = itinerary_scenario
    scenario.long_first = True
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "succeeded", run
    assert len(scenario.drafts) == 2
    assert "超出截止时间" in scenario.drafts[-1]["feedback"]
    assert scenario.drafts[-1]["previous_draft"]["days"][0]["stops"][0]["duration_minutes"] == 240
    assert messages[-1]["map_result"]["itinerary"]["revision_count"] == 1
    assert len(scenario.reviews) == 1


def test_supervisor_can_send_only_itinerary_back_for_semantic_revision(
    client, login, itinerary_scenario
):
    scenario = itinerary_scenario
    scenario.revise_first = True
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "succeeded", run
    assert scenario.drafts[-1]["feedback"] == "请保留第一站并增加休息安排"
    assert messages[-1]["map_result"]["itinerary"]["revision_count"] == 1
    assert len(scenario.routes) == 3  # same departure times reuse only this run's observations


@pytest.mark.parametrize("invalid", ["always_conflict", "forged_source", "forged_place"])
def test_conflicting_or_unobserved_plan_never_published(
    client, login, itinerary_scenario, invalid, settings
):
    setattr(itinerary_scenario, invalid, True)
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "partial", run
    result = messages[-1]["map_result"]
    assert result["status"] == "partial"
    assert result["itinerary"] is None and result["outline"]["candidate_only"]
    assert {p["poi_id"] for p in result["places"]} == {"A", "B"}
    assert len(itinerary_scenario.drafts) == settings.max_review_rounds + 1
    assert "FAKE" not in messages[-1]["content"] and "W999" not in messages[-1]["content"]
    assert "完整安排尚未完成" in messages[-1]["content"]


def test_web_sources_bound_to_place_and_private_context_not_sent(
    client, login, settings, itinerary_scenario
):
    settings.tavily_api_key = "fake-tavily"
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "succeeded", run
    plan = messages[-1]["map_result"]["itinerary"]
    assert [row["label"] for row in plan["web_sources"]] == ["W1", "W2"]
    assert plan["days"][0]["stops"][0]["activities"][0]["evidence_ids"] == ["W1"]
    assert all(row["url"].startswith("https://parks.example.org/") for row in plan["web_sources"])
    assert len(itinerary_scenario.queries) == 2 and run["tool_calls"] == 7
    assert "fake-tavily" not in json.dumps(messages)


def test_web_failure_keeps_replies_useful_without_provider_diagnostics(
    client, login, settings, itinerary_scenario, caplog
):
    settings.tavily_api_key = "fake-tavily"
    itinerary_scenario.web_failure = True
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "succeeded", run
    plan = messages[-1]["map_result"]["itinerary"]
    assert not plan["web_sources"]
    assert plan["warnings"] == ["出发前请确认开放和预约信息。"]
    assert "鉴权失败" not in json.dumps(messages, ensure_ascii=False)
    assert "Optional research unavailable" in caplog.text


@pytest.mark.parametrize("case", ["ambiguous_origin", "route_failure"])
def test_unknown_origin_or_route_clarifies_without_fabricated_times(
    client, login, itinerary_scenario, case
):
    setattr(itinerary_scenario, case, True)
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "succeeded", run
    result = messages[-1]["map_result"]
    assert result["status"] == "needs_clarification" and result["itinerary"] is None


def test_no_origin_does_not_invent_outbound_or_return_travel(client, login, itinerary_scenario):
    itinerary_scenario.no_origin = True
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "succeeded", run
    plan = messages[-1]["map_result"]["itinerary"]
    assert plan["origin"] is None and len(plan["days"][0]["legs"]) == 1
    assert "开始游玩" in messages[-1]["content"]
    assert "未提供出发点" not in messages[-1]["content"]


def test_city_prefix_in_origin_does_not_force_an_unnecessary_clarification(
    client, login, itinerary_scenario
):
    itinerary_scenario.prefixed_origin = True
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "succeeded", run
    plan = messages[-1]["map_result"]["itinerary"]
    assert plan["origin"]["poi_id"] == "O" and plan["origin"]["name"] == "杭州东站"


def test_public_transit_gap_uses_real_walk_and_supervisor_reviews_complete_schedule(
    client, login, itinerary_scenario
):
    scenario = itinerary_scenario
    scenario.transit_gap = True
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "succeeded", run
    day = messages[-1]["map_result"]["itinerary"]["days"][0]
    assert [leg["mode"] for leg in day["legs"]] == ["transit", "walking", "transit"]
    walking = day["legs"][1]
    assert (walking["distance_meters"], walking["duration_minutes"]) == (1418, 19)
    assert walking["paths"] == [[[120.15, 30.25], [120.2, 30.25]]]
    assert walking["source_ref"] == "amap:route:walking:A:B"
    assert day["finish_at"] == "2026-11-25T12:44:00+08:00"
    assert day["total_walking_meters"] == 1618
    assert scenario.reviews[-1]["schedule"][0]["legs"][1]["mode"] == "walking"
    assert len(scenario.drafts) == 1 and len(scenario.routes) == 4
    assert "ROUTE_NOT_FOUND" not in messages[-1]["content"]


def test_unusable_leg_is_sent_back_to_planner_without_repeating_missing_routes(
    client, login, itinerary_scenario
):
    scenario = itinerary_scenario
    scenario.route_replan, scenario.long_walk = True, True
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "succeeded", run
    plan = messages[-1]["map_result"]["itinerary"]
    assert [stop["poi_id"] for stop in plan["days"][0]["stops"]] == ["A"]
    assert plan["revision_count"] == 1 and len(scenario.reviews) == 1
    constraint = scenario.drafts[-1]["unavailable_legs"][0]
    assert (constraint["origin_poi_id"], constraint["destination_poi_id"]) == ("A", "B")
    assert "2500米" in scenario.drafts[-1]["feedback"]
    assert any(event["stage"] == "revise" for event in run["workflow_events"])
    assert scenario.drafts[-1]["request"] == scenario.drafts[0]["request"]


def test_supervisor_can_revise_mixed_plan_without_repeating_route_observations(
    client, login, itinerary_scenario
):
    scenario = itinerary_scenario
    scenario.transit_gap, scenario.revise_first = True, True
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "succeeded", run
    assert messages[-1]["map_result"]["itinerary"]["revision_count"] == 1
    assert len(scenario.drafts) == 2 and len(scenario.reviews) == 2
    assert len(scenario.routes) == 4
    assert scenario.drafts[-1]["feedback"] == "请保留第一站并增加休息安排"


@pytest.mark.parametrize("limit", [0, 1000])
def test_infeasible_walk_limit_returns_specific_question_after_bounded_replanning(
    client, login, itinerary_scenario, limit, settings
):
    scenario = itinerary_scenario
    scenario.transit_gap, scenario.walk_limit = True, limit
    run, messages, _, _ = execute(client, login())
    result = messages[-1]["map_result"]
    assert result["status"] == "needs_clarification" and result["itinerary"] is None
    assert "湖畔公园 → 文化公园" in messages[-1]["content"]
    assert len(scenario.drafts) == settings.max_review_rounds + 1
    assert all(draft["request"]["max_walking_meters"] == limit for draft in scenario.drafts)
    # An unchanged infeasible draft reuses the same absence, not paid API requests.
    assert len(scenario.routes) == (2 if limit == 0 else 3)


def test_mixed_itinerary_still_enforces_total_walking_limit(
    client, login, itinerary_scenario, settings
):
    scenario = itinerary_scenario
    scenario.transit_gap, scenario.walk_limit = True, 1500
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "partial", run
    assert messages[-1]["map_result"]["itinerary"] is None
    assert "步行距离超过用户上限" in scenario.drafts[-1]["feedback"]
    assert len(scenario.drafts) == settings.max_review_rounds + 1 and len(scenario.routes) == 4


def test_route_service_failure_is_not_claimed_as_a_missing_route(client, login, itinerary_scenario):
    scenario = itinerary_scenario
    scenario.route_auth_failure = True
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "failed" and run["error_code"] == "ROUTE_AUTH_FAILED"
    assert len(messages) == 1 and len(scenario.drafts) == 1 and len(scenario.routes) == 1
    assert any("ROUTE_AUTH_FAILED" in event["summary"] for event in run["workflow_events"])


def test_temporary_route_failure_recovers_without_new_planning_round(
    client, login, itinerary_scenario
):
    scenario = itinerary_scenario
    scenario.route_transient_failure = True
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "succeeded" and messages[-1]["map_result"]["itinerary"]
    assert len(scenario.drafts) == 1 and len(scenario.routes) == 4


def test_stale_plan_review_fails_without_answer(client, login, itinerary_scenario):
    itinerary_scenario.stale_review = True
    run, messages, _, _ = execute(client, login())
    assert run["error_code"] == "STALE_REVIEW" and len(messages) == 1


def test_itinerary_keeps_original_run_budget(client, login, settings, itinerary_scenario):
    settings.max_llm_calls_per_run = 3
    run, messages, _, _ = execute(client, login())
    assert run["error_code"] == "BUDGET_EXCEEDED"
    assert run["llm_calls"] == 3 and len(messages) == 1


def test_planner_can_request_more_candidates_without_relaxing_constraints(
    client, login, itinerary_scenario
):
    itinerary_scenario.research_from_planner = True
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "succeeded", run
    assert {place["poi_id"] for place in messages[-1]["map_result"]["places"]} == {"C", "D"}
    assert itinerary_scenario.drafts[0]["request"] == itinerary_scenario.drafts[1]["request"]
    assert len(itinerary_scenario.reviews) == 1


def test_full_itinerary_recovers_all_saved_nodes_without_repeating_providers(
    client, login, settings, itinerary_scenario, monkeypatch
):
    from app.core.identity import AuthContext
    from app.db.repositories import RunRepository
    from app.jobs.repository import QueueRepository

    class Crash(BaseException):
        pass

    headers = login()
    owner = client.get("/api/v1/me", headers=headers).json()
    auth = AuthContext(owner["id"], owner["username"])
    session = client.post("/api/v1/conversations", headers=headers, json={}).json()["id"]
    database = client.app.state.database
    run, _ = RunRepository(database, auth).accept(
        session,
        "crash-test",
        "杭州半日游",
        settings.model_copy(update={"task_execution_mode": "queue"}),
    )
    service = client.app.state.chat
    original = RunRepository.finish

    def crash(*args, **kwargs):
        raise Crash()

    monkeypatch.setattr(RunRepository, "finish", crash)
    with pytest.raises(Crash):
        asyncio.run(service.run(auth, run["id"], worker_id="crashed"))
    monkeypatch.setattr(RunRepository, "finish", original)
    counts = (len(itinerary_scenario.calls), len(itinerary_scenario.routes))
    with database.connect(write=True) as connection:
        connection.execute("UPDATE run_jobs SET heartbeat_at=1 WHERE run_id=?", (run["id"],))
    QueueRepository(database, settings).maintain(30)
    asyncio.run(service.run(auth, run["id"], worker_id="recovered"))
    finished = RunRepository(database, auth).get(run["id"])
    assert finished["status"] == "succeeded", finished
    assert finished["recovery_count"] == 1
    assert counts == (len(itinerary_scenario.calls), len(itinerary_scenario.routes))


def test_four_experts_have_separate_persisted_nodes_before_supervisor_approval(
    client,
    login,
    settings,
    itinerary_scenario,
):
    settings.tavily_api_key = "fake-tavily"
    headers = login()
    run, messages, _, _ = execute(client, headers)
    assert run["status"] == "succeeded", run
    info = client.get(f"/api/v1/runs/{run['id']}/execution", headers=headers).json()
    assert {step["agent"] for step in info["steps"]} == {
        "supervisor",
        "places",
        "research",
        "transport",
        "itinerary",
    }
    assert any(
        step["agent"] == "supervisor" and step["stage"] == "resolve" for step in info["steps"]
    )
    assert all(
        step["agent"] == "transport"
        for step in info["steps"]
        if step["kind"] == "tool" and step["stage"] == "route"
    )
    assert messages[-1]["map_result"]["itinerary"]["web_sources"]
    assert itinerary_scenario.drafts[-1]["research_report"]["findings"]
    assert itinerary_scenario.reviews[-1]["transport_strategy"]["mode"] == "transit"


def test_missing_origin_and_one_bad_research_citation_still_produce_an_approved_itinerary(
    client,
    login,
    settings,
    itinerary_scenario,
):
    settings.tavily_api_key = "fake-tavily"
    itinerary_scenario.no_origin = True
    itinerary_scenario.corrupt_research = True
    run, messages, _, _ = execute(client, login())
    assert run["status"] == "succeeded", run
    plan = messages[-1]["map_result"]["itinerary"]
    assert plan["origin"] is None and not plan["request"]["return_to_origin"]
    assert len(plan["days"][0]["legs"]) == 1
    assert plan["days"][0]["legs"][0]["origin_poi_id"] == "A"
    report = itinerary_scenario.drafts[-1]["research_report"]
    assert len(report["findings"]) == 1 and report["findings"][0]["poi_id"] == "B"
    assert report["unknowns"] and itinerary_scenario.reviews
