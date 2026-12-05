import asyncio
import json
from datetime import UTC, datetime

import pytest

from app.core.config import Settings
from app.core.errors import AppError
from app.core.identity import AuthContext
from app.integrations.contracts import ChatMessage
from app.planning.candidates import planning_pool, validate_purposes
from app.planning.schedule import ScheduleConflict
from app.schemas.itinerary import ItineraryDraft, RouteObservation
from app.schemas.maps import MapPlace
from app.schemas.planning import Coordinates, Place
from app.security.prompting import data_message
from app.tools.budget import RunBudget
from app.workflows.supervisor import SupervisorWorkflow


def place(poi_id, purpose="general"):
    return MapPlace(
        poi_id=poi_id,
        name={"anchor": "万达广场(大连高新店)", "park": "街区公园", "meal": "附近餐厅"}.get(
            poi_id, poi_id
        ),
        city="大连市",
        city_code="0411",
        address="测试街道",
        location=Coordinates(longitude=121.5, latitude=38.8, coordinate_system="GCJ02"),
        source_ref=f"amap:poi:{poi_id}",
        fetched_at=datetime.now(UTC),
        label=poi_id,
        task_id="task",
        agent="places",
        purpose=purpose,
    )


class Provider:
    def __init__(self):
        self.calls = []

    async def search_places(self, *, keyword, city, limit, budget, center=None):
        await budget.reserve("external")
        self.calls.append((keyword, center.poi_id if center else None))
        row = place("anchor" if center is None else "meal" if keyword == "餐厅" else "park")
        return [Place(**row.model_dump(include=set(Place.model_fields)))]

    async def get_route(self, *, origin, destination, mode, departure_at, budget):
        await budget.reserve("external")
        return RouteObservation(
            origin_poi_id=origin.poi_id,
            destination_poi_id=destination.poi_id,
            mode=mode,
            distance_meters=300,
            walking_meters=300,
            duration_seconds=300,
            source_ref="amap:route:test",
            fetched_at=datetime.now(UTC),
        )


class Model:
    def __init__(
        self, *, locate=False, never_cover=False, bad_draft=False, forged=False, omit_anchor=False
    ):
        self.locate, self.never_cover = locate, never_cover
        self.bad_draft, self.forged = bad_draft, forged
        self.omit_anchor = omit_anchor
        self.reviews = self.drafts = 0
        self.calls = []

    async def complete(self, messages, budget, **kwargs):
        await budget.reserve("llm")
        await budget.reserve("external")
        system = messages[0].content
        self.calls.append(messages)
        if "搜索实际地点" in system:
            value = {
                "kind": "locate" if self.locate else "plan",
                "city": "大连市",
                "anchor_name": "高新万达广场",
                "tasks": [],
            }
            if not self.locate:
                value.update(
                    tasks=[
                        {"purpose": "activity", "keyword": "公园", "instruction": "附近游玩"},
                        {"purpose": "dining", "keyword": "餐厅", "instruction": "安排晚餐"},
                    ],
                    trip={
                        "days": [
                            {
                                "start_at": "2026-12-06T14:00:00+08:00",
                                "end_at": "2026-12-06T20:00:00+08:00",
                            }
                        ],
                        "mode": "walking",
                    },
                )
                if self.omit_anchor:
                    value.pop("anchor_name")
        elif "只确认搜索范围" in system:
            value = {"scope": "around", "anchor_name": "高新万达广场"}
        elif "只核对用户所指的地标" in system:
            value = {"poi_id": "forged" if self.forged else "anchor"}
        else:
            data = json.loads(messages[-1].content)
            if "只负责自己的任务" in system:
                assert data["search_area"]["poi_id"] == "anchor"
                value = {
                    "keyword": "餐厅" if data["assignment"]["purpose"] == "dining" else "公园",
                    "city": "大连市",
                    "limit": 5,
                }
            elif "审查地点研究 Agent" in system:
                self.reviews += 1
                value = {
                    "decision": "approve",
                    "answer": "附近地点",
                    "selected_ids": [
                        p["evidence_id"]
                        for p in data["candidates"]
                        if p["purpose"] == "dining" or (self.reviews > 1 and not self.never_cover)
                    ],
                }
            elif "你是 transport" in system:
                value = {"mode": "walking", "preference": "requested", "compare_short_walk": False}
            elif "你是方案组合 Agent" in system:
                self.drafts += 1
                assert len(data["user_context"]) == 1
                bad = self.bad_draft and self.drafts == 1
                value = {
                    "title": "午后安排",
                    "summary": "公园散步后吃晚餐。",
                    "days": [
                        {
                            "window_index": 0,
                            "stops": [
                                {
                                    "poi_id": "meal" if bad else "park",
                                    "kind": "visit",
                                    "duration_minutes": 180,
                                    "reason": "安排下午游玩",
                                    "activities": [{"text": "按自己的节奏逛逛"}],
                                },
                                {
                                    "poi_id": "meal",
                                    "kind": "meal",
                                    "duration_minutes": 60,
                                    "reason": "安排晚餐",
                                    "activities": [{"text": "在这里用晚餐"}],
                                },
                            ],
                        }
                    ],
                }
            elif "审查完整游玩行程" in system:
                assert "previous_draft" not in data
                assert "days" not in data["draft"]  # schedule already contains complete stops.
                value = {"task_version": data["task_version"], "decision": "approve"}
            else:
                raise AssertionError(system[:150])
        return json.dumps(value, ensure_ascii=False)


def execute(model, provider):
    events = []

    async def emit(event):
        events.append(event)

    budget = RunBudget.create(llm=16, tool=32, external=48)
    result = asyncio.run(
        SupervisorWorkflow(Settings(_env_file=None), model, provider).execute(
            prompt=[
                ChatMessage(role="system", content="你是出行助手。"),
                data_message("old_request", {"text": "旧行程只吃饭"}),
                ChatMessage(
                    role="user",
                    content="知道我说的是哪个高新万达吗"
                    if model.locate
                    else "高新万达附近，下午游玩加晚餐",
                ),
            ],
            auth=AuthContext("alice", "alice"),
            run={"id": "run", "session_id": "session"},
            budget=budget,
            emit=emit,
        )
    )
    return result, events, budget


@pytest.mark.parametrize("bad_draft", [False, True])
def test_missing_activity_returns_to_only_that_query_then_builds_valid_plan(bad_draft):
    model, provider = Model(bad_draft=bad_draft), Provider()
    (text, result), events, budget = execute(model, provider)
    assert result.itinerary is not None, text
    assert [(s.poi_id, s.kind) for s in result.itinerary.days[0].stops] == [
        ("park", "visit"),
        ("meal", "meal"),
    ]
    assert provider.calls.count(("公园", "anchor")) == 2
    assert provider.calls.count(("餐厅", "anchor")) == 1
    assert result.recommendation_context.destination.poi_id == "anchor"
    assert result.itinerary.request.origin_name == ""
    assert result.itinerary.origin.poi_id == "anchor" and result.itinerary.origin_basis == "area"
    assert any(event.task_id == "task-1" and event.stage == "revise" for event in events)
    assert budget.counts["llm"] <= 11


def test_missing_activity_is_bounded_and_never_reaches_combination():
    model, provider = Model(never_cover=True), Provider()
    with pytest.raises(AppError) as error:
        execute(model, provider)
    assert error.value.code == "NO_PROGRESS"
    assert model.drafts == 0 and model.reviews == 2
    assert provider.calls.count(("餐厅", "anchor")) == 1


def test_location_followup_only_resolves_landmark_without_replanning():
    model, provider = Model(locate=True), Provider()
    (text, result), _, budget = execute(model, provider)
    assert "万达广场(大连高新店)" in text and "测试街道" in text
    assert result.itinerary is None and result.places[0].poi_id == "anchor"
    assert provider.calls == [("高新万达广场", None)]
    assert model.reviews == model.drafts == 0 and budget.counts["llm"] == 2


def test_ranked_restaurants_cannot_squeeze_activity_out_of_bounded_pool():
    restaurants = [place(str(i), "dining") for i in range(9)]
    pool = planning_pool([*restaurants, place("park", "activity")])
    assert len(pool) == 6 and "park" in pool
    assert list(pool)[0] == "0"


def test_a_restaurant_cannot_be_labeled_as_a_sight_even_with_other_valid_stops():
    draft = ItineraryDraft(
        title="游玩",
        summary="公园与午餐",
        days=[
            {
                "window_index": 0,
                "stops": [
                    {
                        "poi_id": key,
                        "kind": kind,
                        "duration_minutes": 60,
                        "reason": "建议",
                        "activities": [{"text": "建议安排"}],
                    }
                    for key, kind in [("park", "visit"), ("meal", "meal"), ("cafe", "visit")]
                ],
            }
        ],
    )
    places = {
        "park": place("park", "activity"),
        "meal": place("meal", "dining"),
        "cafe": place("cafe", "dining"),
    }
    with pytest.raises(ScheduleConflict, match="不能作为游玩站"):
        validate_purposes(draft, places)
    draft.days[0].stops[-1].kind = "break"
    validate_purposes(draft, places)


def test_omitted_scope_is_recovered_before_any_candidate_search():
    (_, result), _, _ = execute(Model(omit_anchor=True), provider := Provider())
    assert result.itinerary is not None
    assert provider.calls[0] == ("高新万达广场", None)
    assert all(center == "anchor" for _, center in provider.calls[1:])


def test_alias_confirmation_rejects_unobserved_anchor():
    class AmbiguousProvider(Provider):
        async def search_places(self, **kwargs):
            return [place("one"), place("two")]

    with pytest.raises(AppError, match="未经查询"):
        execute(Model(locate=True, forged=True), AmbiguousProvider())
