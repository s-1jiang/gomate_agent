"""Objective output checks. A passing citation ID is not a factual entailment judgment."""


def score_turn(turn, run, message, diagnostics, previous_ids):
    expected = turn.expected
    result = (message or {}).get("map_result") or {}
    places = result.get("places", [])
    checks = {"run_status": run["status"] == expected.status}
    if expected.error_category:
        checks["error_category"] = run.get("error_category") == expected.error_category
    if expected.outcome:
        checks["business_outcome"] = diagnostics.get("business_outcome") == expected.outcome
    if expected.status in {"succeeded", "partial"}:
        checks["nonempty_answer"] = bool((message or {}).get("content", "").strip())
        checks["minimum_places"] = len(places) >= expected.min_places
        if expected.exact_places is not None:
            checks["requested_place_count"] = len(places) == expected.exact_places
        checks["unique_places"] = len({row["poi_id"] for row in places}) == len(places)
        checks["place_provenance"] = all(
            row["source_ref"] == f"amap:poi:{row['poi_id']}" for row in places
        )
        if expected.status == "partial":
            outline = result.get("outline") or {}
            checks["partial_disclosed"] = bool(
                outline.get("candidate_only") and outline.get("warnings")
            )
            checks["no_unverified_timetable"] = result.get("itinerary") is None
            stops = [stop for day in outline.get("days", []) for stop in day["stops"]]
            checks["only_observed_candidates"] = bool(stops) and all(
                stop["poi_id"] in {p["poi_id"] for p in places}
                and stop.get("duration_minutes") is None
                for stop in stops
            )
        if expected.new_places:
            checks["additional_places"] = bool({row["poi_id"] for row in places} - previous_ids)
        if expected.no_repeats:
            checks["no_repeated_places"] = previous_ids.isdisjoint(
                {row["poi_id"] for row in places}
            )
        if expected.require_citation:
            sources = (message or {}).get("sources", [])
            checks["retrieved_citation"] = any(
                row.get("cited") and row.get("available") for row in sources
            )
        if expected.min_stops:
            plan = result.get("itinerary") or {}
            checks["structured_itinerary"] = bool(plan)
            stops = [stop for day in plan.get("days", []) for stop in day["stops"]]
            checks["minimum_stops"] = len(stops) >= expected.min_stops
            checks["time_window"] = bool(plan) and all(
                day["finish_at"] <= day["deadline"] for day in plan["days"]
            )
    return checks
