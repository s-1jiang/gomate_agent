import time

from fastapi import APIRouter, Request

from app.agents.registry import AGENTS
from app.api.dependencies import CurrentUser, DatabaseDep
from app.runtime.repository import execution_summary

router = APIRouter(tags=["execution"])


@router.get("/api/v1/runs/{run_id}/execution")
def execution(run_id: str, database: DatabaseDep, user: CurrentUser):
    return execution_summary(database, user, run_id)


@router.get("/api/v1/usage/budget")
def budget(request: Request, database: DatabaseDep, user: CurrentUser):
    settings = request.app.state.settings
    day = int(time.time() // 86400) * 86400
    with database.connect() as connection:
        row = connection.execute(
            "SELECT tokens,cost FROM model_accounts WHERE account_key=? AND window_start=?",
            ("user:" + user.user_id, day),
        ).fetchone()
    return {
        "window": "UTC_day",
        "window_start": day,
        "allocated_tokens": row[0] if row else 0,
        "token_limit": settings.model_user_daily_token_limit,
        "allocated_cost_micro_usd": row[1] if row else 0,
        "cost_limit_micro_usd": settings.model_user_daily_cost_limit or None,
        "priced": bool(settings.model_input_miss_price and settings.model_output_price),
        "includes_unknown_reservations": True,
    }


@router.get("/api/v1/agents/capabilities")
def capabilities(request: Request, user: CurrentUser):
    settings = request.app.state.settings
    supported = {
        "resolve_place": bool(settings.amap_web_service_key.get_secret_value()),
        "search_local_places": bool(settings.amap_web_service_key.get_secret_value()),
        "search_web": bool(settings.tavily_api_key.get_secret_value()),
        "get_route": bool(settings.amap_web_service_key.get_secret_value()),
    }
    return [
        {
            "agent": agent.name,
            "responsibility": agent.responsibility,
            "tools": [
                {
                    "name": tool,
                    "implemented": tool in supported,
                    "configured": supported.get(tool, False),
                }
                for tool in sorted(agent.allowed_tools)
            ],
        }
        for agent in AGENTS.values()
    ]
