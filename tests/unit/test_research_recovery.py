import asyncio
import json
from datetime import UTC, datetime

import pytest

from app.agents.research import ResearchAgent
from app.core.errors import AppError
from app.schemas.experts import ResearchAssessment
from app.schemas.itinerary import WebEvidence
from app.tools.budget import RunBudget


class Model:
    def __init__(self, replies, error=None):
        self.replies, self.error, self.calls = iter(replies), error, []

    async def complete(self, messages, budget, **kwargs):
        await budget.reserve("llm")
        self.calls.append(messages)
        if self.error:
            raise self.error
        return json.dumps(next(self.replies))


async def emit(*args):
    pass


def sample():
    sources = [
        WebEvidence(
            label=f"W{i}",
            poi_id=poi,
            title="Public source",
            url=f"https://source.example/{i}",
            excerpt="A supported activity",
            fetched_at=datetime.now(UTC),
        )
        for i, poi in ((1, "A"), (2, "B"))
    ]
    findings = [
        {"poi_id": "A", "text": f"Supported finding {i}", "evidence_ids": ["W1"]} for i in range(16)
    ]
    findings[8]["text"] = "Mixed-location claim"
    findings[8]["evidence_ids"] = ["W1", "W2"]
    return sources, ResearchAssessment(findings=findings)


def test_repair_changes_only_the_bad_finding_and_receives_only_its_allowed_sources():
    async def check():
        sources, previous = sample()
        corrected = {"poi_id": "A", "text": "Supported corrected claim", "evidence_ids": ["W1"]}
        model = Model([{"corrections": [{"finding_index": 8, "finding": corrected}]}])
        report, attempted = await ResearchAgent(model, None).clean_assessment(
            previous,
            {"A": None, "B": None},
            sources,
            RunBudget.create(),
            emit,
            can_repair=True,
        )
        assert attempted and len(report.findings) == 16
        assert report.findings[8].text == corrected["text"]
        assert all(report.findings[i] == previous.findings[i] for i in range(16) if i != 8)
        payload = json.loads(model.calls[0][-1].content)
        assert [row["finding_index"] for row in payload["issues"]] == [8]
        assert [source["label"] for source in payload["sources"]] == ["W1"]

    asyncio.run(check())


@pytest.mark.parametrize(
    "corrections",
    [
        [],
        [{"finding_index": 8, "finding": {"poi_id": "A", "text": "Wrong", "evidence_ids": ["W2"]}}],
        [
            {
                "finding_index": 8,
                "finding": {"poi_id": "B", "text": "Reassigned", "evidence_ids": ["W2"]},
            }
        ],
        [{"finding_index": 0, "finding": None}],
        [{"finding_index": 8, "finding": None}] * 2,
    ],
)
def test_failed_or_out_of_scope_repairs_drop_only_the_whole_bad_claim(corrections):
    async def check():
        sources, previous = sample()
        model = Model([{"corrections": corrections}])
        report, attempted = await ResearchAgent(model, None).clean_assessment(
            previous,
            {"A": None, "B": None},
            sources,
            RunBudget.create(),
            emit,
            can_repair=True,
        )
        assert attempted and report.unknowns
        assert report.findings == previous.findings[:8] + previous.findings[9:]
        assert all(finding.evidence_ids == ["W1"] for finding in report.findings)

    asyncio.run(check())


def test_malformed_repair_uses_one_format_correction_then_keeps_valid_findings():
    async def check():
        sources, previous = sample()
        model, budget = Model([{"wrong": True}, {"wrong": True}]), RunBudget.create()
        report, attempted = await ResearchAgent(model, None).clean_assessment(
            previous,
            {"A": None, "B": None},
            sources,
            budget,
            emit,
            can_repair=True,
        )
        assert attempted and len(report.findings) == 15
        assert len(model.calls) == budget.counts["llm"] == 2

    asyncio.run(check())


def test_optional_repair_does_not_spend_model_calls_reserved_for_finishing_the_plan():
    async def check():
        sources, previous = sample()
        model, budget = Model([]), RunBudget.create(llm=4)
        report, attempted = await ResearchAgent(model, None).clean_assessment(
            previous,
            {"A": None, "B": None},
            sources,
            budget,
            emit,
            can_repair=True,
        )
        assert not attempted and not model.calls and len(report.findings) == 15
        assert budget.counts["llm"] == 0

    asyncio.run(check())


@pytest.mark.parametrize("code", ["BUDGET_EXCEEDED", "CANCELLED", "RUN_TIMEOUT"])
def test_cancellation_and_hard_budget_failures_are_not_treated_as_optional_content_errors(code):
    async def check():
        sources, previous = sample()
        model = Model([], error=AppError(code, "shared limit", 429))
        with pytest.raises(AppError, match="shared limit"):
            await ResearchAgent(model, None).clean_assessment(
                previous,
                {"A": None, "B": None},
                sources,
                RunBudget.create(),
                emit,
                can_repair=True,
            )

    asyncio.run(check())
