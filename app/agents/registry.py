from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class AgentSpec:
    name: str
    responsibility: str
    allowed_tools: frozenset[str]


AGENTS = MappingProxyType(
    {
        "supervisor": AgentSpec(
            "supervisor",
            "需求理解与默认补全、执行深度、起终点确认、审查与部分交付",
            frozenset({"resolve_place"}),
        ),
        "places": AgentSpec(
            "places", "餐饮、活动及通用地点候选查询", frozenset({"search_local_places"})
        ),
        "research": AgentSpec(
            "research", "玩法、开放与预约资料研究及来源整理", frozenset({"search_web"})
        ),
        "transport": AgentSpec(
            "transport", "交通策略、真实路线查询与衔接评估", frozenset({"get_route"})
        ),
        "itinerary": AgentSpec(
            "itinerary", "地点选择、顺序与停留组合，提交可行性检查和 Supervisor 审批", frozenset()
        ),
    }
)
