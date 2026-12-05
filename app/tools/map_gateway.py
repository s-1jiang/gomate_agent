import asyncio

from pydantic import TypeAdapter

from app.agents.registry import AGENTS
from app.core.errors import AppError
from app.runtime.context import Node, runtime_context
from app.schemas.itinerary import RouteObservation, WebEvidence
from app.schemas.maps import SearchArguments
from app.schemas.planning import Place
from app.tools.budget import RunBudget
from app.tools.context import ToolContext


class MapToolGateway:
    def __init__(self, provider, *, web_provider=None, max_parallel: int = 4, search_center=None):
        self.provider = provider
        self.web_provider = web_provider
        self.semaphore = asyncio.Semaphore(max_parallel)
        self.search_center = search_center

    @staticmethod
    def authorize(context, tool, scope):
        agent = AGENTS.get(context.agent_name)
        if not agent or tool not in agent.allowed_tools or scope not in context.scopes:
            raise AppError("TOOL_FORBIDDEN", "此 Agent 无权调用工具", 403)

    async def resolve(self, context, *, name, city, budget, limit=3):
        self.authorize(context, "resolve_place", "map:resolve")
        arguments = SearchArguments(keyword=name, city=city, limit=limit)
        return await self.invoke(
            context,
            "resolve",
            arguments.model_dump(),
            self.provider.search_places,
            TypeAdapter(list[Place]),
            budget,
        )

    async def route(self, context, *, origin, destination, mode, departure_at, budget):
        self.authorize(context, "get_route", "map:route")
        kwargs = dict(origin=origin, destination=destination, mode=mode, departure_at=departure_at)
        return await self.invoke(
            context, "route", kwargs, self.provider.get_route, TypeAdapter(RouteObservation), budget
        )

    async def research(self, context, *, place, city, budget, topics=None):
        self.authorize(context, "search_web", "web:search")
        return await self.invoke(
            context,
            "research",
            dict(place=place, city=city, **({"topics": topics} if topics else {})),
            self.web_provider.research,
            TypeAdapter(list[WebEvidence]),
            budget,
        )

    async def search(self, context: ToolContext, arguments: SearchArguments, budget: RunBudget):
        agent = AGENTS.get(context.agent_name)
        if not agent or "search_local_places" not in agent.allowed_tools:
            raise AppError("TOOL_FORBIDDEN", "此 Agent 无权调用地点搜索", 403)
        if "map:search" not in context.scopes:
            raise AppError("TOOL_FORBIDDEN", "缺少地图搜索权限", 403)
        kwargs = arguments.model_dump()
        if self.search_center is not None:
            kwargs["center"] = self.search_center
        return await self.invoke(
            context, "places", kwargs, self.provider.search_places, TypeAdapter(list[Place]), budget
        )

    async def invoke(self, context, stage, kwargs, function, adapter, budget):
        async def operation():
            await budget.reserve("tool")
            async with self.semaphore:
                budget.remaining()
                return await function(**kwargs, budget=budget)

        runtime = runtime_context.get()
        if runtime:
            return await runtime.tool(Node(context.agent_name, stage), kwargs, operation, adapter)
        return await operation()
