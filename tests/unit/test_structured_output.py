import asyncio
import json

import pytest

from app.agents.structured import structured_complete, structured_reply
from app.core.errors import AppError
from app.integrations.contracts import ChatMessage
from app.schemas.itinerary import ItineraryDraft
from app.schemas.maps import SearchArguments, SupervisorDecision
from app.tools.budget import RunBudget


@pytest.mark.parametrize("repair", [True, False])
def test_schema_correction_is_bounded_and_keeps_shared_budget(repair):
    class Model:
        calls = 0

        async def complete(self, prompt, budget, **kwargs):
            await budget.reserve("llm")
            await budget.reserve("external")
            self.calls += 1
            if self.calls > 1:
                assert "JSON Schema" in prompt[-1].content
                assert prompt[0].content.endswith("Original task")
                assert prompt[0].content.count("[GoMate trust boundary v1]") == 1
            return '{"keyword":"公园","city":"杭州"}' if self.calls == 2 and repair else "{}"

    model, budget = Model(), RunBudget.create(llm=2)
    operation = structured_complete(
        model, [ChatMessage(role="system", content="Original task")], budget, SearchArguments
    )
    if repair:
        assert asyncio.run(operation).keyword == "公园"
    else:
        with pytest.raises(AppError) as error:
            asyncio.run(operation)
        assert error.value.code == "INVALID_AGENT_OUTPUT"
    assert model.calls == 2 and budget.counts["llm"] == budget.counts["external"] == 2


@pytest.mark.parametrize(
    "outputs,expected",
    [
        (["blank", "valid"], None),
        (["blank", "blank"], "EMPTY_MODEL_OUTPUT"),
        (["blank", "bad_schema"], "INVALID_AGENT_OUTPUT"),
        (["bad_schema", "blank"], "EMPTY_MODEL_OUTPUT"),
        (["refused", "valid"], "MODEL_REFUSED"),
        (["invalid_provider", "valid"], "INVALID_PROVIDER_RESPONSE"),
    ],
)
def test_empty_recovery_and_schema_correction_share_a_single_extra_call(outputs, expected):
    class Model:
        calls = 0

        async def complete(self, prompt, budget, **kwargs):
            await budget.reserve("llm")
            await budget.reserve("external")
            outcome = outputs[self.calls]
            self.calls += 1
            if self.calls > 1:
                assert "JSON Schema" in prompt[-1].content
                assert all(message.content.strip() for message in prompt)
            if outcome == "blank":
                raise AppError("EMPTY_MODEL_OUTPUT", "empty", 502)
            if outcome == "refused":
                raise AppError("MODEL_REFUSED", "refused", 502)
            if outcome == "invalid_provider":
                raise AppError("INVALID_PROVIDER_RESPONSE", "invalid", 502)
            return '{"keyword":"公园","city":"杭州"}' if outcome == "valid" else "{}"

    model, budget = Model(), RunBudget.create(llm=2)
    operation = structured_complete(
        model, [ChatMessage(role="system", content="Original task")], budget, SearchArguments
    )
    if expected:
        with pytest.raises(AppError) as error:
            asyncio.run(operation)
        assert error.value.code == expected
    else:
        assert asyncio.run(operation).city == "杭州"
    assert model.calls == (1 if outputs[0] in {"refused", "invalid_provider"} else 2)
    assert budget.counts["llm"] == budget.counts["external"] == model.calls


def test_empty_recovery_cannot_reset_the_run_budget():
    class EmptyModel:
        calls = 0

        async def complete(self, prompt, budget, **kwargs):
            await budget.reserve("llm")
            await budget.reserve("external")
            self.calls += 1
            raise AppError("EMPTY_MODEL_OUTPUT", "empty", 502)

    model, budget = EmptyModel(), RunBudget.create(llm=1)
    with pytest.raises(AppError) as error:
        asyncio.run(
            structured_complete(
                model, [ChatMessage(role="user", content="hello")], budget, SearchArguments
            )
        )
    assert error.value.code == "BUDGET_EXCEEDED" and model.calls == 1


def test_nearby_can_discover_a_destination_before_it_has_a_search_center():
    decision = structured_reply(
        '{"kind":"nearby","city":"大连","anchor_name":"","tasks":'
        '[{"agent":"dining","keyword":"咖啡馆","instruction":"喝咖啡看书"}]}',
        SupervisorDecision,
    )
    assert decision.kind == "nearby" and decision.anchor_name == ""


def test_schema_failure_diagnostics_exclude_values_and_unrecognized_field_names(caplog):
    with pytest.raises(AppError):
        structured_reply(
            '{"keyword":123,"private-secret-field":"private-secret-value"}', SearchArguments
        )
    assert "schema=SearchArguments" in caplog.text
    assert '"type": "missing"' in caplog.text and '"field": ["city"]' in caplog.text
    assert "private-secret" not in caplog.text


def test_first_attempt_includes_contract_and_only_known_input_echo_is_removed():
    raw = {
        "decision": "research",
        "title": "候选",
        "summary": "需要候选",
        "feedback": "补充候选",
        "unavailable_legs": [{"reason": "input only"}],
    }
    assert structured_reply(json.dumps(raw), ItineraryDraft).decision == "research"
    with pytest.raises(AppError):
        structured_reply(json.dumps({**raw, "invented_permission": True}), ItineraryDraft)

    class Model:
        async def complete(self, messages, budget, **kwargs):
            assert "JSON Schema" in messages[0].content
            assert '"additionalProperties":false' in messages[0].content
            assert '"required"' in messages[0].content
            assert all(m.role in {"user", "assistant"} for m in messages[1:])
            return json.dumps(raw)

    result = asyncio.run(
        structured_complete(
            Model(),
            [ChatMessage(role="user", content="继续规划")],
            RunBudget.create(),
            ItineraryDraft,
        )
    )
    assert result.decision == "research"
