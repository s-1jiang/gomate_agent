"""Bounded delivery policies; never turn a rejected draft into a verified itinerary."""

from app.planning.candidates import planning_pool
from app.schemas.itinerary import OutlineDay, OutlineStop, PlanOutline

# These failures permit publishing previously approved candidate facts without more calls.
# Cancellation, deadline, ownership, authentication and stale-review failures still propagate.
PARTIAL_ERRORS = {
    "TOKEN_BUDGET_EXCEEDED",
    "COST_BUDGET_EXCEEDED",
    "BUDGET_EXCEEDED",
    "DELIVERY_RESERVE",
    "PROMPT_CONTEXT_LIMIT",
    "INVALID_AGENT_OUTPUT",
    "EMPTY_MODEL_OUTPUT",
    "LLM_OUTPUT_TRUNCATED",
    "LLM_TIMEOUT",
    "PROVIDER_UNAVAILABLE",
    "PROVIDER_BUSY",
    "MODEL_CAPACITY",
    "MODEL_RATE_LIMITED",
    "ROUTE_TIMEOUT",
    "ROUTE_UNAVAILABLE",
    "INVALID_ROUTE_OUTPUT",
    "NO_PROGRESS",
    "RESEARCH_LIMIT",
}


def outline_from_draft(draft, places, warnings):
    return PlanOutline(
        title=draft.title,
        summary=draft.summary,
        days=[
            OutlineDay(
                stops=[
                    OutlineStop(
                        **stop.model_dump(),
                        label=places[stop.poi_id].label,
                        name=places[stop.poi_id].name,
                    )
                    for stop in day.stops
                ]
            )
            for day in draft.days
        ],
        warnings=warnings,
    )


def candidate_fallback(result, request, reason):
    """Only use candidate-review output. Never reuse text from a rejected/unreviewed draft."""
    result = result.model_copy(deep=True)
    places = list(planning_pool(result.places, limit=4).values())
    stops = []
    for place in places:
        meal = place.purpose == "dining"
        text = (
            "可作为用餐备选，菜品与营业情况请出发前确认。"
            if meal
            else "可作为游玩备选，按兴趣选择并留出休息时间。"
        )
        stops.append(
            OutlineStop(
                poi_id=place.poi_id,
                label=place.label,
                name=place.name,
                kind="meal" if meal else "visit",
                duration_minutes=None,
                reason="已查询到的地点",
                activities=[{"text": text}],
            )
        )
    result.status, result.itinerary, result.delivery_reason = "partial", None, reason
    result.places = places
    result.outline = PlanOutline(
        title=f"{result.city}游玩备选",
        candidate_only=True,
        summary="先保留这些已查到的地点，供你挑选；完整安排尚未完成。",
        days=[OutlineDay(stops=stops)],
        warnings=[
            "尚未完成行程衔接，不能据此确认到达时间、返程或步行距离。",
            *(
                ["原定时间、交通和其他限制仍保留，以下备选不代表已满足这些条件。"]
                if request.detail_level == "timed"
                else []
            ),
            "开放、预约与费用请以现场或官方信息为准。",
        ],
    )
    return outline_text(result.outline), result


def outline_text(outline):
    lines = [outline.title, outline.summary]
    for day_index, day in enumerate(outline.days, 1):
        if len(outline.days) > 1:
            lines.append(f"第{day_index}天")
        for index, stop in enumerate(day.stops, 1):
            heading = "用餐备选" if stop.kind == "meal" else "游玩备选"
            if not outline.candidate_only:
                kind = {"meal": "用餐", "break": "休息", "visit": "游玩"}[stop.kind]
                heading = f"第{index}站 · {kind}"
            lines.append(
                f"{heading}：{stop.name} [{stop.label}]。"
                + "；".join(item.text for item in stop.activities)
            )
    return "\n".join([*lines, *outline.warnings])


def blocking_feedback(review, request, draft, places):
    """A revision needs a concrete user constraint or a quoted claim in this draft."""
    descriptions = [draft.title, draft.summary]
    for day in draft.days:
        for stop in day.stops:
            descriptions.extend(
                [stop.reason, *(a.text for a in stop.activities + stop.practical_info)]
            )
    constraints = set(request.requirements)
    constraints.update(
        field
        for field, source in request.constraint_sources.items()
        if source.strength == "hard" and source.source != "default"
    )
    if request.max_walking_meters is not None:
        constraints.add("max_walking_meters")
    if request.budget_fen is not None:
        constraints.add("budget_fen")
    accepted = []
    for issue in review.blocking_issues:
        if issue.kind == "user_constraint":
            valid = bool(issue.constraint and issue.constraint in constraints)
        else:
            valid = bool(issue.quote and any(issue.quote in text for text in descriptions))
            if issue.kind == "wrong_place":
                valid = valid and issue.poi_id in places
        if valid:
            accepted.append(issue.message)
    return "；".join(accepted), len(accepted) == len(review.blocking_issues)


def compact_sources(sources):
    # One small source excerpt per label; reports carry IDs, not a duplicate copy of raw pages.
    return [
        {"label": s.label, "poi_id": s.poi_id, "title": s.title[:120], "excerpt": s.excerpt[:500]}
        for s in sources[:18]
    ]
