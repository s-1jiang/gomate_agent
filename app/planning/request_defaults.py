import re

from app.schemas.itinerary import ConstraintSource, DayWindow, TripRequest

FULL_DAY = re.compile(r"一整天|一天|一日游|全天")
EXPLICIT_TIME = re.compile(
    r"上午|下午|早上|晚上|中午|凌晨|傍晚|\d{1,2}[:：]\d{2}|"
    r"[\d一二三四五六七八九十两]+点"
)
TRANSPORT = re.compile(r"公交|地铁|公共交通|开车|自驾|驾车|步行|走路|骑行|打车")
RETURN_INTENT = re.compile(r"回|返|原路|闭环|(?:起点|出发点|原地)结束")
PRECISION = re.compile(
    r"今天|明天|后天|周[一二三四五六日天末]|星期|\d+[月日号]|\d{4}-\d{1,2}-\d{1,2}|"
    r"返[回程]|往返|回程|回到|时间表|精确|几点|每段时间|停留多久|"
    r"[\d一二三四五六七八九十两]+\s*(?:分钟|小时)"
)


def normalize_plan(decision, current_text, previous_user_texts=()):
    """Fill safe planning defaults while retaining explicit user limits."""
    if decision.kind != "plan":
        return decision
    request = decision.trip
    history = list(previous_user_texts)
    current_time = EXPLICIT_TIME.search(current_text)
    reset_day = bool(FULL_DAY.search(current_text) and not current_time)
    continuing = bool(re.search(r"刚才|之前|上述|原来|接着|继续|不变", current_text))
    applicable = history if not reset_day or continuing else []
    if request.return_to_origin and not RETURN_INTENT.search(
        "\n".join([*applicable, current_text])
    ):
        request = request.model_copy(update={"return_to_origin": False})
    inferred = set()  # Provenance is derived by the server, never granted by model output.
    if not TRANSPORT.search("\n".join([*previous_user_texts, current_text])):
        inferred.add("mode")
    if reset_day:
        # A new full-day request replaces an earlier afternoon's inferred time window.
        dinner = bool(re.search(r"晚饭|晚餐", current_text))
        days = [
            DayWindow(
                start_at=day.start_at.replace(hour=9, minute=0, second=0, microsecond=0),
                end_at=day.start_at.replace(
                    hour=20 if dinner else 18, minute=0, second=0, microsecond=0
                ),
            )
            for day in request.days
        ]
        origin_explicit = bool(
            re.search(r"从.{1,60}(?:出发|去|到|前往)|出发点|起点|返回|回到", current_text)
            or request.origin_name
            and request.origin_name in current_text
            or continuing
            and request.origin_name
        )
        requirements = [current_text]
        # Retain actual enduring restrictions, without carrying the previous outing's time slot.
        requirements.extend(
            text
            for text in request.requirements
            if re.search(r"轮椅|行动不便|少走路|不走路|过敏|忌口|不能吃|不吃辣", text)
        )
        assumptions = ["未指定时间，按当地9点开始的一日游安排"]
        request = TripRequest.model_validate(
            {
                **request.model_dump(),
                "days": days,
                "origin_name": request.origin_name if origin_explicit else "",
                "return_to_origin": request.return_to_origin if origin_explicit else False,
                "requirements": requirements[:12],
                "assumptions": assumptions,
            }
        )
        inferred.add("time_window")
        if not dinner:
            tasks = [
                task.model_copy(
                    update={"instruction": "查询一日游途中用餐候选，优先午餐；不沿用历史晚餐限制。"}
                )
                if task.purpose == "dining"
                else task
                for task in decision.tasks
            ]
            decision = decision.model_copy(update={"tasks": tasks})
    if not request.origin_name:
        inferred.add("origin")
    # Store provenance on the server; a model cannot make a hard constraint adjustable.
    patterns = {
        "time_window": EXPLICIT_TIME,
        "mode": TRANSPORT,
        "origin": re.compile(re.escape(request.origin_name)) if request.origin_name else None,
        "return_to_origin": RETURN_INTENT,
        "budget_fen": re.compile(r"预算|元|块|花费|费用"),
        "max_walking_meters": re.compile(r"步行|走路|走.{0,8}米"),
    }
    values = {
        "time_window": request.days,
        "mode": request.mode,
        "origin": request.origin_name,
        "return_to_origin": request.return_to_origin,
        "budget_fen": request.budget_fen,
        "max_walking_meters": request.max_walking_meters,
    }
    provenance = {}
    for field, pattern in patterns.items():
        evidence = (
            current_text
            if pattern and pattern.search(current_text)
            else next(
                (text for text in reversed(applicable) if pattern and pattern.search(text)), ""
            )
        )
        if field == "time_window" and reset_day and not continuing:
            evidence = ""
        explicit = bool(evidence) and values[field] is not None and values[field] != ""
        # Non-null numeric limits are always enforced, even if extraction is uncertain.
        hard = (
            explicit or field in {"budget_fen", "max_walking_meters"} and values[field] is not None
        )
        provenance[field] = ConstraintSource(
            source="user" if evidence == current_text else "context" if evidence else "default",
            strength="hard" if hard else "preference",
            evidence=evidence[:2000],
        )
    precision_text = "\n".join([*applicable, current_text])
    timed = bool(
        PRECISION.search(precision_text)
        or EXPLICIT_TIME.search(precision_text)
        or request.return_to_origin
        or request.max_walking_meters is not None
        or len(request.days) > 1
    )
    request = request.model_copy(
        update={
            "inferred_fields": sorted(inferred),
            "constraint_sources": provenance,
            "detail_level": "timed" if timed else "outline",
        }
    )
    return decision.model_copy(update={"trip": request})
