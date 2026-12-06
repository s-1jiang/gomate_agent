import asyncio
from datetime import timedelta

import pytest

from app.planning.request_defaults import normalize_plan
from app.planning.schedule import ScheduleConflict, build_schedule
from app.schemas.itinerary import DayWindow, ItineraryDraft, TripRequest
from app.schemas.maps import Assignment, SupervisorDecision
from app.services.conversation_recall import recall_previous_request


def decision(**trip):
    return SupervisorDecision(
        kind="plan",
        city="大连市",
        tasks=[Assignment(purpose="dining", keyword="餐厅", instruction="继承之前的下午晚餐")],
        trip=TripRequest(
            days=[
                DayWindow(start_at="2026-12-06T13:00:00+08:00", end_at="2026-12-06T20:00:00+08:00")
            ],
            assumptions=["下午出发", "天气寒冷"],
            requirements=["下午出发", "安排晚餐"],
            **trip,
        ),
    )


def test_new_full_day_replaces_old_afternoon_and_uses_local_start():
    result = normalize_plan(
        decision(origin_name="旧的酒店", return_to_origin=True),
        "高新万达附近玩一天",
        ["下午出发，包含晚餐"],
    )
    assert result.trip.days[0].start_at.hour == 9 and result.trip.days[0].end_at.hour == 18
    assert result.trip.origin_name == "" and not result.trip.return_to_origin
    assert set(result.trip.inferred_fields) == {"origin", "mode", "time_window"}
    assert result.trip.requirements == ["高新万达附近玩一天"]
    assert "优先午餐" in result.tasks[0].instruction


@pytest.mark.parametrize(
    "text", ["明天下午13点出发，20点前结束", "玩一天，早上8点出发，下午5点前返回"]
)
def test_explicit_times_and_constraints_are_never_relaxed(text):
    original = decision(budget_fen=10000, max_walking_meters=0, inferred_fields=["time_window"])
    result = normalize_plan(original, text)
    assert result.trip.days == original.trip.days
    assert "time_window" not in result.trip.inferred_fields
    assert result.trip.budget_fen == 10000 and result.trip.max_walking_meters == 0


def test_explicit_origin_and_inherited_mobility_preference_survive():
    result = normalize_plan(
        decision(origin_name="大连站"), "从大连站去高新万达玩一天", ["少走路，坐公交"]
    )
    assert result.trip.origin_name == "大连站" and "mode" not in result.trip.inferred_fields
    assert result.trip.days[0].start_at.hour == 9


def test_generic_trip_is_outline_but_explicit_origin_and_return_stay_hard():
    generic = normalize_plan(decision(), "大连高新万达一日游应该怎么玩")
    assert generic.trip.detail_level == "outline"
    assert generic.trip.constraint_sources["time_window"].source == "default"
    explicit = normalize_plan(
        decision(origin_name="大连站", return_to_origin=True),
        "高新万达一日游，出发点是大连站，结束后返回大连站",
    )
    assert explicit.trip.detail_level == "timed"
    assert explicit.trip.origin_name == "大连站" and explicit.trip.return_to_origin
    assert explicit.trip.constraint_sources["origin"].source == "user"
    assert explicit.trip.constraint_sources["return_to_origin"].strength == "hard"


def test_followup_retains_explicit_time_provenance_from_context():
    result = normalize_plan(decision(), "再加一个公园", ["明天13点出发，18点返回"])
    assert result.trip.detail_level == "timed"
    assert result.trip.constraint_sources["time_window"].source == "context"


@pytest.mark.parametrize(
    "text",
    ["大连理工大学到大连交通大学怎么玩", "从大连理工大学出发，去大连交通大学沿路玩"],
)
def test_origin_without_schedule_can_use_outline_and_does_not_add_an_unrequested_return(text):
    result = normalize_plan(decision(origin_name="大连理工大学", return_to_origin=True), text)
    assert result.trip.detail_level == "outline"
    assert result.trip.origin_name == "大连理工大学"
    assert result.trip.constraint_sources["origin"].strength == "hard"
    assert not result.trip.return_to_origin


@pytest.mark.parametrize("ending", ["结束后回大连站", "需要往返", "在出发点结束"])
def test_colloquial_return_requirements_still_get_route_validation(ending):
    result = normalize_plan(
        decision(origin_name="大连站", return_to_origin=True), f"从大连站出发玩，{ending}"
    )
    assert result.trip.return_to_origin and result.trip.detail_level == "timed"
    assert result.trip.constraint_sources["return_to_origin"].strength == "hard"


def test_exact_recall_reads_immediately_previous_user_not_old_answer():
    history = [
        {"role": "user", "content": "高新万达有什么自助餐"},
        {"role": "assistant", "content": "旧的自助餐清单"},
        {"role": "user", "content": "高新万达附近玩一天"},
        {"role": "assistant", "content": "暂时没安排好"},
        {"role": "user", "content": "我刚刚问什么？"},
    ]
    assert recall_previous_request(history) == "你上一条问的是：“高新万达附近玩一天”。"
    assert "自助餐" not in recall_previous_request(history)
    history[-1]["content"] = "高新万达有什么好玩的"
    assert recall_previous_request(history) is None


@pytest.mark.parametrize(
    "default,overrun,accepted", [(True, 2, True), (True, 16, False), (False, 2, False)]
)
def test_only_server_inferred_window_allows_small_travel_overrun(default, overrun, accepted):
    from tests.unit.test_planning_robustness import place

    request = TripRequest(
        days=[DayWindow(start_at="2026-12-06T09:00:00+08:00", end_at="2026-12-06T10:00:00+08:00")],
        inferred_fields=["time_window"] if default else [],
    )
    draft = ItineraryDraft(
        title="测试",
        summary="测试",
        days=[
            {
                "window_index": 0,
                "stops": [
                    {
                        "poi_id": "park",
                        "duration_minutes": 60 + overrun,
                        "reason": "游玩",
                        "activities": [{"text": "按自己的节奏游玩"}],
                    }
                ],
            }
        ],
    )

    async def no_route(*args):
        raise AssertionError("No outbound origin was requested")

    operation = build_schedule(draft, request, {"park": place("park")}, None, [], no_route)
    if accepted:
        day = asyncio.run(operation)[0]
        assert day.finish_at == request.days[0].end_at + timedelta(minutes=overrun)
        assert day.deadline == day.finish_at and day.spare_minutes == 0
    else:
        with pytest.raises(ScheduleConflict):
            asyncio.run(operation)
