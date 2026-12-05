from app.planning.schedule import ScheduleConflict


def planning_pool(places, limit=6):
    """Bound cost without dropping an entire requested activity from a ranked pool."""
    selected, seen = [], set()
    for purpose in dict.fromkeys(place.purpose for place in places):
        place = next(p for p in places if p.purpose == purpose)
        if place.poi_id not in seen:
            selected.append(place)
            seen.add(place.poi_id)
    for place in places:
        if len(selected) >= limit:
            break
        if place.poi_id not in seen:
            selected.append(place)
            seen.add(place.poi_id)
    return {p.poi_id: p for p in selected[:limit]}


def validate_purposes(draft, places):
    required = {p.purpose for p in places.values()} & {"activity", "dining"}
    stops = [stop for day in draft.days for stop in day.stops if stop.poi_id in places]
    for stop in stops:
        if places[stop.poi_id].purpose == "dining" and stop.kind == "visit":
            raise ScheduleConflict(
                f"餐饮候选 {stop.poi_id} 不能作为游玩站 visit；用餐请标记 meal，歇脚请标记 break。"
            )
        if places[stop.poi_id].purpose == "activity" and stop.kind == "meal":
            raise ScheduleConflict(f"游玩候选 {stop.poi_id} 不能代替餐饮地点，请选择 dining 候选。")
    covered = {
        places[stop.poi_id].purpose
        for stop in stops
        if (places[stop.poi_id].purpose == "dining" and stop.kind == "meal")
        or (places[stop.poi_id].purpose == "activity" and stop.kind == "visit")
    }
    for purpose in required - covered:
        choices = "、".join(
            p.poi_id + "（" + p.name + "）" for p in places.values() if p.purpose == purpose
        )
        label = "用餐站 meal" if purpose == "dining" else "游玩站 visit"
        raise ScheduleConflict(
            f"本轮需要{label}，请从对应候选 {choices} 选择；不能用其他类别替代。"
        )
