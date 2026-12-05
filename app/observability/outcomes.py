"""Business outcomes are independent of successful execution of a Run."""


def business_outcome(map_result, events):
    if map_result:
        status = map_result.get("status")
        if status == "partial":
            return "partial"
        if status == "approved":
            if map_result.get("outline"):
                return "outline"
            return "itinerary" if map_result.get("itinerary") else "recommendation"
        if status == "needs_clarification":
            return "clarification"
        if status in {"no_results", "revision_limit"}:
            return status
    return "clarification" if any(event.get("stage") == "clarify" for event in events) else "answer"
