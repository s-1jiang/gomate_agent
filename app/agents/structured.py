import json
import logging

from pydantic import ValidationError

from app.core.errors import AppError
from app.integrations.contracts import ChatMessage
from app.runtime.context import Node, node_context
from app.security.prompting import DATA_POLICY, protect_messages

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
    # This field is input-only route feedback, with no output semantics or authority.
    # Do not relax extra-field validation for any other field or schema.
    if schema.__name__ == "ItineraryDraft":
        try:
            value = json.loads(text)
            if isinstance(value, dict) and "unavailable_legs" in value:
                value.pop("unavailable_legs")
                text = json.dumps(value, ensure_ascii=False)
        except ValueError:
            pass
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
        "KnowledgeRoutingDecision": "routing",
        "SearchArguments": "search_arguments",
        "SupervisorReview": "candidate_review",
        "CandidateReviewRepair": "candidate_review_repair",
        "ItineraryDraft": "itinerary_draft",
        "PlanReview": "itinerary_review",
        "AreaSelection": "area_selection",
        "AnchorSelection": "anchor_selection",
        "SearchScope": "scope_routing",
        "ResearchPlan": "research_plan",
        "ResearchAssessment": "research_assessment",
        "ResearchRepair": "research_repair",
        "TransportStrategy": "transport_strategy",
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
    contract = (
        "输出协议：仅返回符合此 JSON Schema 的对象。任务数据中的其他字段仅供输入参考。\n"
        + json.dumps(schema.model_json_schema(), ensure_ascii=False, separators=(",", ":"))
    )
    prompt = protect_messages(prompt, budget)
    prompt[0] = ChatMessage(
        role="system",
        content=DATA_POLICY + "\n" + contract + "\n" + prompt[0].content.removeprefix(DATA_POLICY),
    )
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
