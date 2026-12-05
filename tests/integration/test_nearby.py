import json
from dataclasses import dataclass, field

import httpx
import pytest

from app.integrations.amap import AMapClient
from app.integrations.deepseek import DeepSeekClient


@dataclass
class Scenario:
    calls: list = field(default_factory=list)
    searches: list = field(default_factory=list)
    reviews: list = field(default_factory=list)
    revise_first: bool = False
    route_missing: bool = False
    anchorless: bool = False
    single_destination: bool = False
    no_city: bool = False
    secondary_unavailable: bool = False
    area_limit: int = 2
    reverse_order: bool = False
    many_candidates: bool = False
    alternatives: bool = False
    requested_count: int | None = None
    three_campuses: bool = False


def poi(key, name, longitude, latitude=30.2):
    return {
        "id": key,
        "name": name,
        "location": f"{longitude},{latitude}",
        "citycode": "0571",
        "cityname": "杭州市",
        "address": "示例路",
        "type": "服务",
    }


@pytest.fixture
def nearby(client, settings):
    scenario = Scenario()
    settings.deepseek_api_key = "fake"
    settings.amap_web_service_key = "fake"

    async def model(request):
        body = json.loads(request.content)
        scenario.calls.append(body)
        system = body["messages"][0]["content"]
        if "搜索实际地点" in system:
            choice = "凌水校区" in body["messages"][-1]["content"]
            more = "多推荐" in body["messages"][-1]["content"]
            answer = {
                "kind": "nearby",
                "area_limit": scenario.area_limit,
                "recommendation_count": scenario.requested_count,
                "nearby_mode": "alternatives" if scenario.alternatives or more else "combine",
                "more_options": more,
                "city": "杭州市",
                "anchor_name": "示例大学(凌水校区)" if choice else "示例大学",
                "tasks": [
                    {
                        "agent": "places",
                        "purpose": "dining",
                        "keyword": "餐厅",
                        "instruction": "推荐吃饭地点",
                    },
                    {
                        "agent": "places",
                        "purpose": "activity",
                        "keyword": "台球",
                        "instruction": "饭后打台球，距离近",
                    },
                ],
            }
            if scenario.anchorless:
                answer.update(
                    anchor_name="",
                    city="" if scenario.no_city else "杭州市",
                    tasks=[
                        {
                            "agent": "places",
                            "purpose": "dining",
                            "keyword": "咖啡馆",
                            "instruction": "喝咖啡看书，优先安静的选择",
                        },
                        *(
                            []
                            if scenario.single_destination
                            else [
                                {
                                    "agent": "places",
                                    "purpose": "activity",
                                    "keyword": "公园",
                                    "instruction": "再逛逛咖啡馆周边",
                                }
                            ]
                        ),
                    ],
                )
                if scenario.reverse_order:
                    answer["tasks"].reverse()
            if more or scenario.alternatives:
                answer.update(
                    city="" if more else "杭州市",
                    anchor_name="" if scenario.anchorless else "示例大学(凌水校区)",
                    tasks=[
                        {
                            "agent": "places",
                            "purpose": "dining",
                            "keyword": "咖啡馆",
                            "instruction": "保持安静、适合看书的偏好，多给可比较的店铺",
                        }
                    ],
                )
        elif "选择推荐区域" in system:
            data = json.loads(body["messages"][-1]["content"])
            answer = {
                "area_ids": [area["poi_id"] for area in data["areas"]][
                    : data.get("area_count_hint") or len(data["areas"])
                ]
            }
        elif "只负责自己的任务" in system:
            task = json.loads(body["messages"][-1]["content"])
            goal = task.get("recommendation_request") or {}
            limit = (goal.get("requested_count") or 5) + (
                len(goal.get("previous_places", [])) if goal.get("more_options") else 0
            )
            answer = {
                "city": task["city"],
                "keyword": task["assignment"]["keyword"],
                "limit": limit,
            }
        else:
            data = json.loads(body["messages"][-1]["content"])
            scenario.reviews.append(data)
            if scenario.revise_first and len(scenario.reviews) == 1:
                answer = {
                    "decision": "revise",
                    "selected_ids": [],
                    "revisions": [
                        {"task_id": "task-1", "task_version": 1, "feedback": "选择更方便衔接的餐厅"}
                    ],
                }
            else:
                goal = data.get("recommendation_request") or {}
                if goal.get("mode") == "alternatives" or (
                    scenario.many_candidates and "先选择符合用户目标" in data.get("review_goal", "")
                ):
                    shown = (
                        {place["poi_id"] for place in goal.get("previous_places", [])}
                        if goal.get("more_options")
                        else set()
                    )
                    chosen = [
                        place for place in data["candidates"] if place["poi_id"] not in shown
                    ][: goal.get("requested_count") or len(data["candidates"])]
                else:
                    chosen = [
                        next(p for p in data["candidates"] if p["task_id"] == task["task_id"])
                        for task in data["tasks"]
                    ]
                answer = {
                    "decision": "approve",
                    "answer": "先吃饭，再去附近打台球。",
                    "selected_ids": [p["evidence_id"] for p in chosen],
                }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})

    async def maps(request):
        params = request.url.params
        scenario.searches.append(
            {
                "path": request.url.path,
                "params": {key: value for key, value in params.items() if key != "key"},
            }
        )
        if request.url.path == "/v5/place/text":
            if scenario.many_candidates and params["keywords"] == "咖啡馆":
                rows = [
                    poi(f"CAFE{i}", f"示例书咖{i}", 120.1 + i * 0.0001)
                    for i in range(int(params["page_size"]))
                ]
            elif scenario.anchorless:
                rows = (
                    [poi("PARK", "示例公园", 120.1)]
                    if params["keywords"] == "公园"
                    else [poi("CAFE", "示例书咖", 120.1)]
                )
            elif "凌水校区" in params["keywords"]:
                rows = [
                    poi("L", "示例大学(凌水校区)", 120.1),
                    poi("LC", "示例大学(凌水校区技术中心)", 120.101),
                    poi("LB", "示例大学凌水校区西区1号楼", 120.102),
                ]
            else:
                rows = [
                    poi("L", "示例大学(凌水校区)", 120.1),
                    poi("MED", "示例大学医学部", 120.12),
                    poi("Y", "示例大学一二九校区", 120.2),
                ]
                if scenario.three_campuses:
                    rows.append(poi("Z", "示例大学第三校区", 120.3))
            return httpx.Response(200, json={"status": "1", "pois": rows})
        if request.url.path == "/v5/place/around":
            if scenario.secondary_unavailable:
                return httpx.Response(503)
            assert params["radius"] == "2000" and params["city_limit"] == "true"
            longitude = float(params["location"].split(",")[0])
            area = "L" if longitude < 120.15 else "Y" if longitude < 120.25 else "Z"
            category = params["keywords"]
            rows = [
                poi(area + category, area + category, longitude + 0.001),
                poi("FAR", "远处的无关商家", 125.1),
            ]
            if scenario.many_candidates and category == "咖啡馆":
                rows = [
                    poi(f"{area}CAFE{i}", f"{area}周边书咖{i}", longitude + i * 0.0001)
                    for i in range(int(params["page_size"]))
                ]
            return httpx.Response(200, json={"status": "1", "pois": rows})
        assert request.url.path == "/v5/direction/walking"
        return httpx.Response(
            200,
            json={
                "status": "1",
                "route": {
                    "paths": []
                    if scenario.route_missing
                    else [
                        {
                            "distance": "700",
                            "cost": {"duration": "600"},
                            "steps": [
                                {
                                    "instruction": "沿路前往台球馆",
                                    "polyline": "120.1,30.2;120.101,30.2",
                                }
                            ],
                        }
                    ]
                },
            },
        )

    client.app.state.chat.model = DeepSeekClient(settings, transport=httpx.MockTransport(model))
    client.app.state.chat.map_provider = AMapClient(settings, transport=httpx.MockTransport(maps))
    return scenario


def send(client, headers, path, text, key):
    response = client.post(path, headers=headers, json={"content": text, "client_message_id": key})
    assert response.status_code == 202
    run = client.get("/api/v1/runs/" + response.json()["id"], headers=headers).json()
    messages = client.get(path, headers=headers).json()
    assert run["status"] == "succeeded", run
    return run, messages[-1]


def conversation(client, headers):
    session = client.post("/api/v1/conversations", headers=headers, json={}).json()["id"]
    return f"/api/v1/conversations/{session}/messages"


def test_ambiguous_university_returns_real_recommendations_by_campus(client, login, nearby):
    headers = login()
    path = conversation(client, headers)
    run, message = send(
        client, headers, path, "示例大学附近有什么好吃的，吃完想打台球，推荐距离近的方案", "first"
    )
    result = message["map_result"]
    groups = result["recommendation_groups"]
    assert result["status"] == "approved" and len(groups) == 2
    assert [group["area"]["poi_id"] for group in groups] == ["L", "Y"]
    assert [place["label"] for place in result["places"]] == ["M1", "M2", "M3", "M4"]
    assert [group["place_ids"] for group in groups] == [["L餐厅", "L台球"], ["Y餐厅", "Y台球"]]
    assert all(group["route"]["duration_seconds"] == 600 for group in groups)
    assert "请补充" not in message["content"] and "〔地图来源未核实〕" not in message["content"]
    assert "远处的无关商家" not in json.dumps(result, ensure_ascii=False)
    assert len(nearby.reviews) == 2 and all(review["search_area"] for review in nearby.reviews)
    assert run["llm_calls"] == 8
    assert all(row["path"] != "/v5/place/text" for row in nearby.searches[1:])


def test_short_campus_reply_reuses_original_request_and_does_not_ask_again(client, login, nearby):
    headers = login()
    path = conversation(client, headers)
    send(client, headers, path, "示例大学附近吃饭，吃完打台球", "first")
    _, message = send(client, headers, path, "凌水校区", "second")
    groups = message["map_result"]["recommendation_groups"]
    assert len(groups) == 1 and groups[0]["area"]["poi_id"] == "L"
    assert "请补充" not in message["content"]
    route_prompts = [
        call for call in nearby.calls if "搜索实际地点" in call["messages"][0]["content"]
    ]
    assert len(route_prompts) == 1  # A stored campus selection cannot be rerouted city-wide.
    assert "示例大学附近吃饭，吃完打台球" in json.dumps(route_prompts[-1], ensure_ascii=False)


def test_nearby_supervisor_revises_only_needed_agent_with_same_campus(client, login, nearby):
    nearby.revise_first = True
    headers = login()
    run, message = send(
        client, headers, conversation(client, headers), "凌水校区附近吃饭打台球", "first"
    )
    assert message["map_result"]["status"] == "approved"
    assert message["map_result"]["review_rounds"] == 1
    assert any(event["stage"] == "revise" for event in run["workflow_events"])
    assert [
        row["params"]["location"] for row in nearby.searches if row["path"].endswith("around")
    ] == ["120.100000,30.200000"] * 2


def test_optional_connection_failure_keeps_reviewed_recommendations(client, login, nearby):
    nearby.route_missing = True
    headers = login()
    _, message = send(
        client, headers, conversation(client, headers), "凌水校区附近吃饭打台球", "first"
    )
    result = message["map_result"]
    assert result["status"] == "approved" and len(result["places"]) == 2
    assert all(group["route"] is None for group in result["recommendation_groups"])


def test_more_shops_uses_same_session_context_and_keeps_the_full_model_selection(
    client, login, nearby
):
    nearby.anchorless, nearby.many_candidates = True, True
    headers = login()
    path = conversation(client, headers)
    _, first = send(client, headers, path, "找一家安静的咖啡馆，喝咖啡看书，再逛逛周边", "first")
    first_ids = {place["poi_id"] for place in first["map_result"]["places"]}
    nearby.requested_count = 6
    _, second = send(client, headers, path, "我需要多推荐几家", "more")
    result = second["map_result"]
    assert result["status"] == "approved" and len(result["places"]) == 6
    assert result["city"] == "杭州市"
    assert first_ids.isdisjoint({place["poi_id"] for place in result["places"]})
    assert "暂时没找到" not in second["content"]
    assert nearby.reviews[-1]["recommendation_request"]["requested_count"] == 6
    assert nearby.reviews[-1]["recommendation_request"]["previous_places"]
    assert int(nearby.searches[-1]["params"]["page_size"]) > 5


def test_twelve_approved_shop_alternatives_are_not_trimmed_to_two_or_ten(client, login, nearby):
    nearby.alternatives, nearby.many_candidates, nearby.requested_count = True, True, 12
    headers = login()
    _, message = send(
        client, headers, conversation(client, headers), "凌水校区给我推荐12家咖啡馆作比较", "twelve"
    )
    result = message["map_result"]
    assert len(result["places"]) == 12
    assert len(result["recommendation_groups"][0]["place_ids"]) == 12
    assert result["recommendation_groups"][0]["route"] is None
    assert "[M12]" in message["content"]


def test_model_can_return_three_area_groups_without_a_two_group_schema_cap(client, login, nearby):
    nearby.three_campuses, nearby.area_limit = True, 3
    headers = login()
    _, message = send(
        client, headers, conversation(client, headers), "三个校区分别推荐吃饭和台球", "three"
    )
    assert len(message["map_result"]["recommendation_groups"]) == 3


def test_model_can_choose_multiple_primary_destinations_for_competing_combinations(
    client, login, nearby
):
    nearby.anchorless, nearby.many_candidates, nearby.requested_count = True, True, 3
    headers = login()
    _, message = send(
        client, headers, conversation(client, headers), "推荐三套咖啡馆加散步的组合", "combinations"
    )
    groups = message["map_result"]["recommendation_groups"]
    assert len(groups) == 3
    assert {group["area"]["poi_id"] for group in groups} == {"CAFE0", "CAFE1", "CAFE2"}


def test_supervisor_can_choose_a_single_area_instead_of_a_fixed_two_area_flow(
    client, login, nearby
):
    nearby.area_limit = 1
    headers = login()
    _, message = send(
        client, headers, conversation(client, headers), "示例大学附近吃饭打台球", "one-area"
    )
    assert len(message["map_result"]["recommendation_groups"]) == 1
    assert len(nearby.reviews) == 1


def test_supervisor_task_order_controls_the_primary_destination_and_connection(
    client, login, nearby
):
    nearby.anchorless, nearby.reverse_order = True, True
    headers = login()
    _, message = send(
        client, headers, conversation(client, headers), "先逛公园，再去咖啡馆", "park-first"
    )
    result = message["map_result"]
    assert [place["poi_id"] for place in result["places"]] == ["PARK", "L咖啡馆"]
    route = result["recommendation_groups"][0]["route"]
    assert (route["origin_poi_id"], route["destination_poi_id"]) == ("PARK", "L咖啡馆")
    assert "请补充" not in message["content"]


def test_saved_campus_context_is_not_reused_in_another_conversation(client, login, nearby):
    headers = login()
    first = conversation(client, headers)
    send(client, headers, first, "示例大学附近吃饭打台球", "first")
    second = conversation(client, headers)
    _, message = send(client, headers, second, "凌水校区", "new")
    assert (
        len([call for call in nearby.calls if "搜索实际地点" in call["messages"][0]["content"]])
        == 2
    )
    assert message["map_result"]["recommendation_groups"][0]["area"]["poi_id"] == "L"
    assert len([search for search in nearby.searches if search["path"].endswith("text")]) == 2


def test_old_clarification_conversation_accepts_campus_choice_without_asking_again(
    client, login, nearby
):
    headers = login()
    path = conversation(client, headers)
    send(client, headers, path, "示例大学附近吃饭打台球", "first")
    session = path.split("/")[-2]
    old_result = {
        "status": "needs_clarification",
        "city": "杭州市",
        "places": [],
        "review_rounds": 0,
        "events": [],
        "searched_at": "2026-11-24T00:00:00Z",
    }
    with client.app.state.database.connect(write=True) as connection:
        connection.execute(
            "UPDATE messages SET content=?, map_result_json=? "
            "WHERE session_id=? AND role='assistant'",
            (
                "请补充出发点。候选：示例大学(凌水校区)、示例大学一二九校区。",
                json.dumps(old_result),
                session,
            ),
        )
    _, message = send(client, headers, path, "凌水校区", "second")
    groups = message["map_result"]["recommendation_groups"]
    assert len(groups) == 1 and groups[0]["area"]["poi_id"] == "L"
    assert "请补充" not in message["content"]


def test_cafe_then_surroundings_discovers_a_real_center_and_keeps_it_selected(
    client, login, nearby
):
    nearby.anchorless = True
    headers = login()
    path = conversation(client, headers)
    run, message = send(
        client, headers, path, "找一家安静的咖啡馆，喝咖啡、看书，再逛逛周边。", "cafe"
    )
    result = message["map_result"]
    assert result["status"] == "approved"
    assert [place["poi_id"] for place in result["places"]] == ["CAFE", "L公园"]
    assert result["recommendation_groups"][0]["area"]["poi_id"] == "CAFE"
    assert result["recommendation_context"]["destination"]["poi_id"] == "CAFE"
    assert nearby.reviews[0]["search_area"] is None and nearby.reviews[0]["review_goal"]
    assert nearby.reviews[1]["search_area"]["poi_id"] == "CAFE"
    assert run["llm_calls"] == 5
    assert "〔地图来源未核实〕" not in message["content"]
    _, followup = send(client, headers, path, "第一个", "keep-cafe")
    assert followup["map_result"]["recommendation_groups"][0]["area"]["poi_id"] == "CAFE"
    assert followup["map_result"]["places"][0]["poi_id"] == "CAFE"
    assert len([search for search in nearby.searches if search["path"].endswith("text")]) == 1


def test_default_city_is_used_for_destination_discovery(client, login, settings, nearby):
    nearby.anchorless, nearby.no_city = True, True
    settings.default_city = "杭州市"
    headers = login()
    _, message = send(
        client, headers, conversation(client, headers), "找咖啡馆然后逛周边", "default-city"
    )
    assert message["map_result"]["city"] == "杭州市"
    assert message["map_result"]["places"][0]["poi_id"] == "CAFE"


def test_no_location_returns_one_clear_question_without_schema_failure(client, login, nearby):
    nearby.anchorless, nearby.no_city = True, True
    headers = login()
    run, message = send(
        client, headers, conversation(client, headers), "找咖啡馆然后逛周边", "no-city"
    )
    assert message["map_result"]["status"] == "needs_clarification"
    assert "城市" in message["content"] and not nearby.searches
    assert run["llm_calls"] == 1


@pytest.mark.parametrize("single", [True, False])
def test_verified_cafe_remains_usable_without_a_secondary_destination(
    client, login, nearby, single
):
    nearby.anchorless, nearby.single_destination, nearby.secondary_unavailable = True, single, True
    headers = login()
    _, message = send(
        client, headers, conversation(client, headers), "找咖啡馆看书", "partial-cafe"
    )
    result = message["map_result"]
    assert result["status"] == "approved" and [place["poi_id"] for place in result["places"]] == [
        "CAFE"
    ]
    if single:
        assert not result["recommendation_groups"] and "[M1]" in message["content"]
    else:
        assert result["recommendation_groups"][0]["route"] is None
