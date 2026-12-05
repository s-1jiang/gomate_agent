from app.agents.structured import structured_complete
from app.core.errors import AppError
from app.integrations.contracts import ChatMessage
from app.planning.routes import ItineraryRoutes
from app.schemas.experts import TransportStrategy
from app.security.prompting import data_message

TRANSPORT = """你是 transport 交通策略 Agent，根据已确定的出行约束制定路线查询策略。
mode 必须保持 request.mode，不修改地点、日期、返程或步行上限，不创建行程或交通事实。
preference=requested 优先用户指定交通；fastest 比较实际耗时；least_walking 比较实际站间步行。
公共交通可以 compare_short_walk=true，对同一路段比较已查询的短途步行。
必须满足服务端和用户步行上限。
其他 mode 不允许 compare_short_walk。实际路线、时间、距离只能由工具返回，不能由你编写。
用户要求少走路可用 least_walking；没有明确偏好时优先 requested，不无故额外查询。
只输出 JSON：{"mode":"transit","preference":"requested","compare_short_walk":false}。"""


class TransportAgent:
    def __init__(self, model, gateway):
        self.model, self.gateway = model, gateway

    async def prepare(self, *, request, context, budget, walking_fallback_meters, emit):
        self.gateway.authorize(context, "get_route", "map:route")
        strategy = await structured_complete(
            self.model,
            [
                ChatMessage(role="system", content=TRANSPORT),
                data_message("transport_task", {"request": request.model_dump(mode="json")}),
            ],
            budget,
            TransportStrategy,
            agent="transport",
        )
        if strategy.mode != request.mode:
            raise AppError("AGENT_SCOPE_CHANGED", "交通专家不能修改用户的交通方式", 502)

        async def query(start, end, mode, departure):
            await emit("travel", "transport", f"查询 {start.name} → {end.name} 的交通（{mode}）")
            return await self.gateway.route(
                context,
                origin=start,
                destination=end,
                mode=mode,
                departure_at=departure,
                budget=budget,
            )

        return strategy, ItineraryRoutes(
            request,
            query,
            budget,
            walking_fallback_meters=walking_fallback_meters,
            strategy=strategy,
        )

    async def connection(self, context, *, origin, destination, departure_at, budget):
        # A fixed nearby walking connection needs no additional model decision.
        return await self.gateway.route(
            context,
            origin=origin,
            destination=destination,
            mode="walking",
            departure_at=departure_at,
            budget=budget,
        )
