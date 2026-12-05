import asyncio
import json
from datetime import datetime, timedelta

import pytest

from app.agents.registry import AGENTS
from app.agents.research import ResearchAgent
from app.agents.transport import TransportAgent
from app.core.errors import AppError
from app.core.identity import AuthContext
from app.schemas.itinerary import RouteObservation, TripRequest, WebEvidence
from app.schemas.maps import Assignment, MapPlace, WorkflowEvent
from app.schemas.planning import Place
from app.tools.budget import RunBudget
from app.tools.context import ToolContext
from app.tools.map_gateway import MapToolGateway

AT = datetime.fromisoformat("2026-11-25T09:00:00+08:00")


def place(name):
    return Place(
        poi_id=name,
        name=name,
        city_code="0571",
        city="杭州",
        location={"longitude": 120.1, "latitude": 30.2, "coordinate_system": "GCJ02"},
        source_ref="amap:poi:" + name,
        fetched_at=AT,
    )


def context(agent, scope):
    return ToolContext(AuthContext("u", "u"), "s", "r", agent, "r", frozenset({scope}))


class Model:
    def __init__(self, replies):
        self.replies, self.calls = iter(replies), []

    async def complete(self, messages, budget, **kwargs):
        await budget.reserve("llm")
        self.calls.append(messages)
        return json.dumps(next(self.replies))


class Web:
    def __init__(self):
        self.calls = []

    async def research(self, *, place, city, topics, budget):
        await budget.reserve("external")
        self.calls.append((place.poi_id, topics))
        return [
            WebEvidence(
                label="",
                poi_id=place.poi_id,
                title="Public source",
                url=f"https://public.example.org/{len(self.calls)}",
                excerpt="Public opening details",
                fetched_at=AT,
            )
        ]


async def emit(*args):
    return None


def test_research_followup_is_bounded_and_findings_keep_place_owned_sources():
    async def check():
        web, budget = Web(), RunBudget.create()
        model = Model(
            [
                {"targets": [{"poi_id": "A", "topics": ["opening"]}]},
                {"followup": {"poi_id": "A", "topics": ["reservation"]}},
                {"findings": [{"poi_id": "A", "text": "Supported detail", "evidence_ids": ["W2"]}]},
            ]
        )
        sources, report = await ResearchAgent(
            model, MapToolGateway(None, web_provider=web)
        ).execute(
            places={"A": place("A")},
            city="杭州",
            context=context("research", "web:search"),
            budget=budget,
            emit=emit,
        )
        assert web.calls == [("A", ["opening"]), ("A", ["reservation"])]
        assert [source.label for source in sources] == ["W1", "W2"]
        assert report.findings[0].evidence_ids == ["W2"]
        assert budget.counts == {"llm": 3, "tool": 2, "external": 2}

    asyncio.run(check())


@pytest.mark.parametrize("forged", ["W999", "W1"])
def test_research_rejects_fabricated_and_cross_place_evidence(forged):
    async def check():
        web = Web()
        model = Model(
            [
                {"targets": [{"poi_id": "A", "topics": ["opening"]}]},
                {"findings": [{"poi_id": "B", "text": "Wrong source", "evidence_ids": [forged]}]},
                {"corrections": []},
            ]
        )
        sources, report = await ResearchAgent(
            model, MapToolGateway(None, web_provider=web)
        ).execute(
            places={"A": place("A"), "B": place("B")},
            city="杭州",
            context=context("research", "web:search"),
            budget=RunBudget.create(),
            emit=emit,
        )
        assert sources and report.findings == [] and report.unknowns
        assert len(web.calls) == 1 and len(model.calls) == 3

    asyncio.run(check())


@pytest.mark.parametrize(
    "targets",
    [
        [{"poi_id": "UNKNOWN", "topics": ["opening"]}],
        [{"poi_id": "A", "topics": ["opening"]}] * 2,
    ],
)
def test_research_rejects_unknown_or_duplicate_targets_before_tool_calls(targets):
    async def check():
        web = Web()
        sources, report = await ResearchAgent(
            Model([{"targets": targets}]), MapToolGateway(None, web_provider=web)
        ).execute(
            places={"A": place("A")},
            city="杭州",
            context=context("research", "web:search"),
            budget=RunBudget.create(),
            emit=emit,
        )
        assert not web.calls and not sources and report.unknowns

    asyncio.run(check())


def test_research_cannot_repeat_followup_indefinitely():
    async def check():
        target = {"poi_id": "A", "topics": ["opening"]}
        model = Model([{"targets": [target]}, {"followup": target}, {"followup": target}])
        web = Web()
        sources, report = await ResearchAgent(
            model, MapToolGateway(None, web_provider=web)
        ).execute(
            places={"A": place("A")},
            city="杭州",
            context=context("research", "web:search"),
            budget=RunBudget.create(),
            emit=emit,
        )
        assert len(web.calls) == 2 and sources and report.followup is None

    asyncio.run(check())


@pytest.mark.parametrize(
    "preference,limit,expected,calls",
    [
        ("fastest", None, "walking", ["transit", "walking"]),
        ("least_walking", None, "transit", ["transit", "walking"]),
        ("fastest", 0, "transit", ["transit"]),
        ("fastest", 100, "transit", ["transit", "walking"]),
    ],
)
def test_transport_compares_only_observed_routes_and_preserves_walking_limits(
    preference,
    limit,
    expected,
    calls,
):
    async def check():
        class Maps:
            def __init__(self):
                self.calls = []

            async def get_route(self, *, origin, destination, mode, departure_at, budget):
                await budget.reserve("external")
                self.calls.append(mode)
                return RouteObservation(
                    origin_poi_id=origin.poi_id,
                    destination_poi_id=destination.poi_id,
                    mode=mode,
                    distance_meters=500,
                    walking_meters=500 if mode == "walking" else 50,
                    duration_seconds=300 if mode == "walking" else 900,
                    source_ref="amap:route:" + mode,
                    fetched_at=AT,
                )

        maps, budget = Maps(), RunBudget.create()
        request = TripRequest(
            days=[{"start_at": AT, "end_at": AT + timedelta(hours=4)}], max_walking_meters=limit
        )
        model = Model([{"mode": "transit", "preference": preference, "compare_short_walk": True}])
        _, resolver = await TransportAgent(model, MapToolGateway(maps)).prepare(
            request=request,
            context=context("transport", "map:route"),
            budget=budget,
            walking_fallback_meters=2000,
            emit=emit,
        )
        first = await resolver.resolve(place("A"), place("B"), AT)
        assert first.mode == expected
        assert await resolver.resolve(place("A"), place("B"), AT) == first
        assert maps.calls == calls

    asyncio.run(check())


def test_transport_cannot_relax_user_mode():
    async def check():
        model = Model([{"mode": "driving"}])
        request = TripRequest(days=[{"start_at": AT, "end_at": AT + timedelta(hours=4)}])
        with pytest.raises(AppError, match="交通方式"):
            await TransportAgent(model, MapToolGateway(None)).prepare(
                request=request,
                context=context("transport", "map:route"),
                budget=RunBudget.create(),
                walking_fallback_meters=2000,
                emit=emit,
            )

    asyncio.run(check())


def test_wrong_identity_cannot_start_paid_research():
    async def check():
        budget, model = RunBudget.create(), Model([])
        with pytest.raises(AppError, match="无权"):
            await ResearchAgent(model, MapToolGateway(None)).execute(
                places={"A": place("A")},
                city="杭州",
                context=context("places", "web:search"),
                budget=budget,
                emit=emit,
            )
        assert not model.calls and not any(budget.counts.values())

    asyncio.run(check())


def test_legacy_history_is_readable_without_registering_old_roles():
    assert set(AGENTS) == {"supervisor", "places", "research", "transport", "itinerary"}
    assignment = Assignment(agent="dining", keyword="餐厅", instruction="午饭")
    assert (assignment.agent, assignment.purpose) == ("places", "dining")
    old_place = MapPlace(**place("A").model_dump(), agent="activity", label="M1", task_id="t")
    assert old_place.agent == "places"
    assert WorkflowEvent(stage="search", agent="activity", summary="old").agent == "places"
