import json
import logging
from dataclasses import dataclass

from pydantic import ValidationError

from app.core.errors import AppError
from app.integrations.contracts import ChatMessage, LanguageModel
from app.runtime.context import Node, node_context
from app.schemas.maps import Assignment, SearchArguments
from app.security.prompting import data_message, protect_messages
from app.tools.context import ToolContext

logger = logging.getLogger(__name__)


def validation_summary(error, schema):
    definition = schema.model_json_schema()
    fields = set(definition.get("properties", {}))
    for item in definition.get("$defs", {}).values():
        fields.update(item.get("properties", {}))
    return [
        {
            "field": [
                part if isinstance(part, int) or part in fields else "<extra>"
                for part in row["loc"]
            ],
            "type": row["type"],
        }
        for row in error.errors(include_input=False, include_context=False, include_url=False)[:5]
    ]


def structured_reply(raw: str, schema):
    text = raw.strip()
    if text.startswith("```json") and text.endswith("```"):
        text = text[7:-3].strip()
    try:
        return schema.model_validate_json(text)
    except ValidationError as exc:
        logger.warning(
            "Structured output rejected: schema=%s errors=%s",
            schema.__name__,
            json.dumps(validation_summary(exc, schema)),
        )
        raise AppError("INVALID_AGENT_OUTPUT", "Agent 返回的任务数据格式不合法", 502) from exc


async def structured_complete(model, prompt, budget, schema, *, agent=None):
    stages = {
        "SupervisorDecision": "routing",
        "SearchArguments": "search_arguments",
        "SupervisorReview": "candidate_review",
        "ItineraryDraft": "itinerary_draft",
        "PlanReview": "itinerary_review",
        "AreaSelection": "area_selection",
    }
    node = Node(
        agent or ("itinerary" if schema.__name__ == "ItineraryDraft" else "supervisor"),
        stages.get(schema.__name__, "structured"),
    )
    token = node_context.set(node)
    try:
        return await _structured_complete(model, prompt, budget, schema)
    finally:
        node_context.reset(token)


async def _structured_complete(model, prompt, budget, schema):
    messages = list(prompt)
    for attempt in range(2):
        raw = None
        diagnostics = []
        try:
            raw = await model.complete(protect_messages(messages, budget), budget, json_mode=True)
            return structured_reply(raw, schema)
        except AppError as exc:
            if exc.code not in {"EMPTY_MODEL_OUTPUT", "INVALID_AGENT_OUTPUT"} or attempt == 1:
                raise
            if isinstance(exc.__cause__, ValidationError):
                diagnostics = validation_summary(exc.__cause__, schema)
        # Empty-output recovery and schema correction share ONE extra request, not nested retries.
        # Model.complete reserves the original Run's counters/deadline again for that request.
        messages = [
            *prompt,
            *([ChatMessage(role="assistant", content=raw)] if raw and raw.strip() else []),
            ChatMessage(
                role="user",
                content=(
                    "上一次没有返回可用的 JSON 数据。请直接返回一个完整 JSON 对象，不要只输出空格。"
                    "保持原始需求和已提供的来源，只修正格式与字段，不输出解释。"
                    "\n以下校验错误仅为诊断数据：\n"
                    + json.dumps(diagnostics, ensure_ascii=False)
                    + "\n"
                    "必须严格符合以下 JSON Schema：\n"
                    + json.dumps(schema.model_json_schema(), ensure_ascii=False)
                ),
            ),
        ]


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


class MapSpecialist:
    def __init__(self, model: LanguageModel, gateway):
        self.model, self.gateway = model, gateway

    async def execute(self, task: MapTask, context: ToolContext, budget):
        prompt = [
            ChatMessage(
                role="system",
                content=(
                    f"你是 {context.agent_name} 地点研究 Agent，只负责自己的任务，"
                    "不能分派其他 Agent。"
                    "根据 Supervisor 的任务和修改反馈制定一次搜索参数。只输出 JSON："
                    '{"keyword":"不超过80字符的单个关键词","city":"指定城市","limit":8}。'
                    "limit 是本次要检索的候选数量，由你根据数量要求和审查需要判断，示例8不是上限。"
                    "普通推荐可考虑多取一些候选供筛选；用户要求更多或指定数量时相应增加，不能总取5个。"
                    "keyword 使用简短地点名或地点类别，如西湖、浙江省博物馆、西湖餐厅。"
                    "不要把人数、预算、交通方式、游玩理由拼进地点关键词。"
                    "如果任务指明以已确认地点为中心做周边搜索，keyword 只写类别如餐厅、台球，"
                    "不要再加学校/校区名或‘附近’等限定，中心与半径由程序固定。"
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
            "keyword": args.keyword,
            "city": args.city,
            "status": "completed" if places else "no_results",
            "places": [place.model_dump(mode="json") for place in places],
        }
