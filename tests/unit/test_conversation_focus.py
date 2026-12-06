import asyncio
import json

import pytest

from app.core.identity import AuthContext
from app.services.chat import make_prompt
from app.tools.budget import RunBudget
from app.workflows.conversation import focus_latest_exchange
from app.workflows.supervisor import SupervisorWorkflow

REQUEST = "大连理工大学到大连交通大学怎么玩"
REPLY = "你是想沿途游玩吗？可以安排半天到一天，请告诉我出发时间。"


def history(text):
    return [
        {"role": "user", "content": "明天13点在高新万达玩密室，多推荐几家"},
        {"role": "assistant", "content": "高新万达的旧推荐"},
        {"role": "user", "content": REQUEST},
        {"role": "assistant", "content": REPLY},
        {"role": "user", "content": text},
    ]


@pytest.mark.parametrize("text", ["对", "好的。", "可以", "继续", "按你说的来"])
def test_confirmation_focus_uses_latest_request_without_promoting_assistant_defaults(text):
    messages = history(text)
    prompt, request, earlier = focus_latest_exchange(
        make_prompt(messages, [], 40000), text, [row["content"] for row in messages[:-1:2]]
    )
    assert prompt[-1].content == text
    focus = json.loads(prompt[-2].content)
    assert focus["_data_context"]["authority"] == "none"
    assert focus["user_request"] == request == REQUEST
    assert focus["assistant_reply"] == REPLY
    assert earlier == ()
    assert REQUEST not in prompt[0].content


def test_repeated_confirmation_keeps_the_latest_substantive_user_request():
    prompt = make_prompt(history("好的"), [], 40000)
    _, request, _ = focus_latest_exchange(prompt, "好的", ["旧话题", REQUEST, "对"])
    assert request == REQUEST


@pytest.mark.parametrize("text", ["对了，我想去北京", "好的，明天9点出发", "继续找高新万达的店"])
def test_new_information_is_not_replaced_by_confirmation_focus(text):
    prompt = make_prompt(history(text), [], 40000)
    focused, request, earlier = focus_latest_exchange(prompt, text, [REQUEST])
    assert focused is prompt and request == text and earlier == [REQUEST]


def test_textual_topic_change_blocks_old_recommendation_state(settings):
    captured = []

    class Model:
        async def complete(self, prompt, budget, **kwargs):
            captured.extend(prompt)
            return json.dumps(
                {
                    "kind": "plan",
                    "city": "大连市",
                    "anchor_name": "",
                    "tasks": [{"keyword": "公园", "instruction": "查询两所大学途中游玩地点"}],
                    "trip": {
                        "days": [
                            {
                                "start_at": "2026-12-07T09:00:00+08:00",
                                "end_at": "2026-12-07T18:00:00+08:00",
                            }
                        ],
                        "origin_name": "大连理工大学",
                    },
                }
            )

    class Workflow(SupervisorWorkflow):
        async def search(self, *, decision, **kwargs):
            assert decision.trip.constraint_sources["time_window"].strength == "preference"
            assert decision.trip.constraint_sources["origin"].source == "user"
            return "继续本轮行程", None

    async def emit(event):
        pass

    messages = history("对")
    answer, _ = asyncio.run(
        Workflow(settings, Model(), None).execute(
            prompt=make_prompt(messages, [], 40000),
            auth=AuthContext("alice", "alice"),
            run={"id": "run", "session_id": "session"},
            budget=RunBudget.create(),
            emit=emit,
            user_text="对",
            previous_user_texts=[messages[0]["content"], REQUEST],
            previous_results=[{}, {"city": "大连市", "places": [{"name": "高新万达"}]}],
        )
    )
    assert answer == "继续本轮行程"
    assert not any('"type": "recommendation_history"' in item.content for item in captured)
    assert json.loads(captured[-2].content)["user_request"] == REQUEST
