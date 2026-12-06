from dataclasses import dataclass

from app.agents.structured import structured_complete
from app.core.errors import AppError
from app.integrations.contracts import ChatMessage, LanguageModel
from app.schemas.maps import Assignment, SearchArguments
from app.security.prompting import data_message
from app.tools.context import ToolContext


@dataclass(frozen=True)
class MapTask:
    id: str
    version: int
    assignment: Assignment
    city: str
    feedback: str = ""
    previous_result: dict | None = None
    fixed_keyword: bool = False
    recommendation_request: dict | None = None


class PlaceQueryAgent:
    def __init__(self, model: LanguageModel, gateway):
        self.model, self.gateway = model, gateway

    async def execute(self, task: MapTask, context: ToolContext, budget):
        self.gateway.authorize(context, "search_local_places", "map:search")
        prompt = [
            ChatMessage(
                role="system",
                content=(
                    "你是 places 地点查询 Agent，只负责自己的任务，"
                    "不能分派其他 Agent。"
                    "根据 Supervisor 的任务和修改反馈制定一次搜索参数。只输出 JSON："
                    '{"keyword":"不超过80字符的单个关键词","city":"指定城市","limit":8}。'
                    "limit 是本次要检索的候选数量，由你根据数量要求和审查需要判断，示例8不是上限。"
                    "普通推荐可考虑多取一些候选供筛选；用户要求更多或指定数量时相应增加，不能总取5个。"
                    "keyword 使用简短地点名或地点类别，如西湖、浙江省博物馆、西湖餐厅。"
                    "不要把人数、预算、交通方式、游玩理由拼进地点关键词。"
                    "如果任务指明以已确认地点为中心做周边搜索，keyword 只写类别如餐厅、台球，"
                    "不要再加学校/校区名或‘附近’等限定，中心与半径由程序固定。"
                    "任务数据 search_area 非 null 时同样必须只写类别或所找店名："
                    "例如中心已是万达广场，搜公园就写公园，搜晚餐就写餐厅，不能写万达附近餐厅。"
                    "search_area 为空时没有固定中心，必须在 keyword 保留任务的真实地点或区域名称，"
                    "不能把‘某大学周边景点’简化为全市‘景点’。查询地标本体时保留完整名称。"
                    "城市必须保持任务城市不变。不得编造地点、坐标、营业或价格，不输出推理过程。"
                ),
            ),
            data_message(
                "specialist_task",
                {
                    "task_id": task.id,
                    "task_version": task.version,
                    "assignment": task.assignment.model_dump(),
                    "city": task.city,
                    "revision_feedback": task.feedback,
                    "previous_result": (
                        {
                            **{
                                key: value
                                for key, value in task.previous_result.items()
                                if key != "places"
                            },
                            "places": [
                                {
                                    key: place.get(key)
                                    for key in ("poi_id", "name", "address", "category", "district")
                                }
                                for place in task.previous_result.get("places", [])
                            ],
                        }
                        if task.previous_result
                        else None
                    ),
                    "recommendation_request": task.recommendation_request,
                    "search_area": self.gateway.search_center.model_dump(mode="json")
                    if getattr(self.gateway, "search_center", None) is not None
                    else None,
                },
            ),
        ]
        args = (
            SearchArguments(keyword=task.assignment.keyword, city=task.city, limit=25)
            if task.fixed_keyword
            else await structured_complete(
                self.model, prompt, budget, SearchArguments, agent=task.assignment.agent
            )
        )
        if args.city != task.city:
            raise AppError("AGENT_SCOPE_CHANGED", "子 Agent 不能修改任务城市", 502)
        places = await self.gateway.search(context, args, budget)
        return {
            "task_id": task.id,
            "task_version": task.version,
            "agent": context.agent_name,
            "purpose": task.assignment.purpose,
            "keyword": args.keyword,
            "city": args.city,
            "status": "completed" if places else "no_results",
            "places": [place.model_dump(mode="json") for place in places],
        }
