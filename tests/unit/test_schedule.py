import asyncio
from datetime import datetime

import httpx
import pytest
from pydantic import ValidationError

from app.core.errors import AppError
from app.integrations.amap import AMapClient
from app.planning.schedule import ScheduleConflict, build_schedule, validate_draft
from app.schemas.itinerary import ItineraryDraft, RouteObservation, TripRequest
from app.schemas.maps import MapPlace
from app.tools.budget import RunBudget


def place(poi_id):
    return MapPlace(
        poi_id=poi_id,
        name=poi_id,
        city_code="0571",
        city="杭州",
        location={"longitude": 120.1, "latitude": 30.2, "coordinate_system": "GCJ02"},
        source_ref="amap:poi:" + poi_id,
        fetched_at="2026-11-25T08:00:00+08:00",
        label="M1",
        task_id="task-1",
        agent="activity",
    )


def test_after_lunch_activity_cannot_precede_the_only_lunch():
    request = TripRequest(
        days=[
            {
                "start_at": "2026-12-06T09:00:00+08:00",
                "end_at": "2026-12-06T18:00:00+08:00",
            }
        ],
        detail_level="outline",
    )
    draft = ItineraryDraft(
        title="游玩",
        summary="午餐后玩游戏",
        days=[
            {
                "window_index": 0,
                "stops": [
                    {
                        "poi_id": "A",
                        "kind": "visit",
                        "duration_minutes": 90,
                        "reason": "午餐后继续玩游戏",
                        "activities": [{"text": "玩游戏"}],
                    },
                    {
                        "poi_id": "B",
                        "kind": "meal",
                        "duration_minutes": 60,
                        "reason": "午餐",
                        "activities": [{"text": "休息用餐"}],
                    },
                ],
            }
        ],
    )
    places = {key: place(key) for key in ("A", "B")}
    with pytest.raises(ScheduleConflict, match="用餐后"):
        validate_draft(draft, request, places, [])
    draft.days[0].stops.reverse()
    validate_draft(draft, request, places, [])


@pytest.mark.parametrize("mode", ["walking", "driving"])
def test_route_adapter_uses_observed_cost_and_separate_geometry(settings, mode):
    async def handler(request):
        assert request.url.path == "/v5/direction/" + mode
        assert request.url.params["show_fields"] == "cost,polyline"
        return httpx.Response(
            200,
            json={
                "status": "1",
                "route": {
                    "paths": [
                        {
                            "distance": "1234",
                            "cost": {"duration": "601"},
                            "steps": [
                                {"instruction": "沿路步行", "polyline": "120.1,30.2;120.11,30.21"},
                                {"polyline": "120.3,30.3;120.31,30.31"},
                            ],
                        }
                    ]
                },
            },
        )

    settings.amap_web_service_key = "fake"
    budget = RunBudget.create()
    route = asyncio.run(
        AMapClient(settings, transport=httpx.MockTransport(handler)).get_route(
            origin=place("O"),
            destination=place("A"),
            mode=mode,
            departure_at=datetime.fromisoformat("2026-11-25T09:00:00+08:00"),
            budget=budget,
        )
    )
    assert route.duration_seconds == 601 and route.distance_meters == 1234
    assert route.walking_meters == (1234 if mode == "walking" else 0)
    assert len(route.paths) == 2  # Missing geometry never creates a straight connecting road.
    assert budget.counts["external"] == 1


def test_missing_route_duration_is_failure_not_zero_time(settings):
    settings.amap_web_service_key = "fake"

    async def handler(request):
        return httpx.Response(200, json={"status": "1", "route": {"paths": [{"distance": "100"}]}})

    with pytest.raises(AppError, match="缺少有效的耗时"):
        asyncio.run(
            AMapClient(settings, transport=httpx.MockTransport(handler)).get_route(
                origin=place("O"),
                destination=place("A"),
                mode="walking",
                departure_at=datetime.fromisoformat("2026-11-25T09:00:00+08:00"),
                budget=RunBudget.create(),
            )
        )


@pytest.mark.parametrize(
    "payload,code",
    [
        ({"status": "0", "infocode": "10012"}, "ROUTE_AUTH_FAILED"),
        ({"status": "0", "infocode": "10002"}, "ROUTE_AUTH_FAILED"),
        ({"status": "0", "infocode": "10020"}, "ROUTE_RATE_LIMITED"),
        ({"status": "0", "infocode": "40000"}, "ROUTE_RATE_LIMITED"),
        ({"status": "0", "infocode": "20801"}, "ROUTE_NOT_FOUND"),
        ({"status": "0", "infocode": "20000"}, "INVALID_ROUTE_ARGUMENT"),
        ({"status": "1", "route": {"paths": []}}, "ROUTE_NOT_FOUND"),
        ({"status": "1", "route": {}}, "INVALID_ROUTE_OUTPUT"),
        ({"status": "1", "route": {"paths": [None]}}, "INVALID_ROUTE_OUTPUT"),
        ([], "INVALID_ROUTE_OUTPUT"),
    ],
)
def test_route_adapter_distinguishes_no_route_from_service_errors(settings, payload, code):
    settings.amap_web_service_key = "fake-key-never-log"

    async def handler(request):
        return httpx.Response(200, json=payload)

    with pytest.raises(AppError) as error:
        asyncio.run(
            AMapClient(settings, transport=httpx.MockTransport(handler)).get_route(
                origin=place("O"),
                destination=place("A"),
                mode="walking",
                departure_at=datetime.fromisoformat("2026-11-25T09:00:00+08:00"),
                budget=RunBudget.create(),
            )
        )
    assert error.value.code == code


@pytest.mark.parametrize(
    "status,code",
    [(429, "ROUTE_RATE_LIMITED"), (403, "ROUTE_AUTH_FAILED"), (503, "ROUTE_UNAVAILABLE")],
)
def test_route_http_failures_are_classified(settings, status, code):
    settings.amap_web_service_key = "fake"

    async def handler(request):
        return httpx.Response(status)

    with pytest.raises(AppError) as error:
        asyncio.run(
            AMapClient(settings, transport=httpx.MockTransport(handler)).get_route(
                origin=place("O"),
                destination=place("A"),
                mode="walking",
                departure_at=datetime.fromisoformat("2026-11-25T09:00:00+08:00"),
                budget=RunBudget.create(),
            )
        )
    assert error.value.code == code


def test_schedule_crosses_midnight_rounds_up_and_keeps_return_time():
    request = TripRequest(
        days=[{"start_at": "2026-11-25T23:00:00+08:00", "end_at": "2026-11-26T02:00:00+08:00"}],
        origin_name="O",
        return_to_origin=True,
        mode="walking",
        buffer_minutes=10,
    )
    draft = ItineraryDraft(
        title="夜游",
        summary="示例",
        days=[
            {
                "window_index": 0,
                "stops": [
                    {
                        "poi_id": "A",
                        "duration_minutes": 60,
                        "reason": "慢游",
                        "activities": [{"text": "散步"}],
                    }
                ],
            }
        ],
    )

    async def route(start, end, at):
        return RouteObservation(
            origin_poi_id=start.poi_id,
            destination_poi_id=end.poi_id,
            mode="walking",
            distance_meters=100,
            walking_meters=100,
            duration_seconds=601,
            source_ref="amap:route",
            fetched_at=at,
        )

    days = asyncio.run(build_schedule(draft, request, {"A": place("A")}, place("O"), [], route))
    assert days[0].legs[0].duration_minutes == 11
    assert days[0].finish_at.isoformat() == "2026-11-26T00:42:00+08:00"
    request.max_walking_meters = 100
    with pytest.raises(ScheduleConflict, match="步行距离超过"):
        asyncio.run(build_schedule(draft, request, {"A": place("A")}, place("O"), [], route))


def test_time_windows_require_timezone_and_cannot_overlap():
    for days in (
        [{"start_at": "2026-11-25T09:00:00", "end_at": "2026-11-25T12:00:00"}],
        [{"start_at": "2026-11-25T09:00:00+00:00", "end_at": "2026-11-25T12:00:00+00:00"}],
        [{"start_at": "2026-11-25T12:00:00+08:00", "end_at": "2026-11-25T09:00:00+08:00"}],
        [{"start_at": "2026-11-25T09:00:00+08:00", "end_at": "2026-11-25T12:00:00+08:00"}] * 2,
    ):
        with pytest.raises(ValidationError):
            TripRequest(days=days)


def test_returning_to_same_park_for_a_break_is_valid_and_days_restart_at_origin():
    request = TripRequest(
        days=[
            {"start_at": "2026-11-25T09:00:00+08:00", "end_at": "2026-11-25T13:00:00+08:00"},
            {"start_at": "2026-11-26T09:00:00+08:00", "end_at": "2026-11-26T13:00:00+08:00"},
        ],
        origin_name="O",
        return_to_origin=True,
        mode="walking",
        buffer_minutes=0,
    )

    def stop(key, kind="visit"):
        return {
            "poi_id": key,
            "kind": kind,
            "duration_minutes": 30,
            "reason": "慢游",
            "activities": [{"text": "散步或休息"}],
        }

    draft = ItineraryDraft(
        title="两天",
        summary="示例",
        days=[
            {"window_index": 0, "stops": [stop("A"), stop("B", "meal"), stop("A", "break")]},
            {"window_index": 1, "stops": [stop("A")]},
        ],
    )
    observed = []

    async def route(start, end, at):
        observed.append((start.poi_id, end.poi_id, at))
        return RouteObservation(
            origin_poi_id=start.poi_id,
            destination_poi_id=end.poi_id,
            mode="walking",
            distance_meters=100,
            walking_meters=100,
            duration_seconds=600,
            source_ref="amap:route",
            fetched_at=at,
        )

    days = asyncio.run(
        build_schedule(draft, request, {"A": place("A"), "B": place("B")}, place("O"), [], route)
    )
    assert len(days) == 2 and days[0].stops[-1].kind == "break"
    assert observed[4][0] == "O" and observed[4][2] == request.days[1].start_at
