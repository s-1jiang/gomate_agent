"""Synthetic replies for expert contracts; no real research or transport decisions."""

import json


def knowledge_reply(messages):
    """Exercise retrieval on visible synthetic documents, without judging relevance."""
    for message in messages:
        try:
            item = json.loads(message["content"])
        except (ValueError, TypeError):
            continue
        if (
            isinstance(item, dict)
            and item.get("_data_context", {}).get("type") == "knowledge_catalog"
            and item.get("documents")
        ):
            return {
                "kind": "answer",
                "answer": "正在查阅资料",
                "tasks": [],
                "knowledge_needed": True,
            }
    return None


def expert_reply(system, data):
    if "只确认搜索范围" in system:
        return {"scope": "city", "anchor_name": ""}
    if "本轮只修正攻略来源引用" in system:
        return {"corrections": []}
    if "你是 research 攻略研究 Agent" in system:
        if "research_plan" not in data and "sources" not in data:
            return {
                "targets": [
                    {"poi_id": p["poi_id"], "topics": ["activities", "opening", "reservation"]}
                    for p in data["places"]
                ]
            }
        return {
            "findings": [
                {
                    "poi_id": source["poi_id"],
                    "text": source["excerpt"][:100],
                    "evidence_ids": [source["label"]],
                }
                for source in data["sources"][:18]
            ],
            "unknowns": [],
            "followup": None,
        }
    if "你是 transport 交通策略 Agent" in system:
        return {
            "mode": data["request"]["mode"],
            "preference": "requested",
            "compare_short_walk": False,
        }
    return None
