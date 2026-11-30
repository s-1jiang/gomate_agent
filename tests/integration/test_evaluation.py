import copy
import json
import shutil

import pytest

import eval.runner as evaluation_runner
from eval.contracts import Turn
from eval.runner import load_cases, run_cases, summarize, write_reports
from eval.scorers import score_turn


def test_versioned_dataset_has_disjoint_splits_and_all_ten_categories():
    dev, version, dev_hash = load_cases("dev")
    test, test_version, test_hash = load_cases("test")
    assert len(dev) == 80 and len(test) == 40 and version == test_version
    assert {row.id for row in dev}.isdisjoint(row.id for row in test)
    assert len({row.category for row in dev}) == len({row.category for row in test}) == 10
    assert dev_hash != test_hash


def test_modified_frozen_dataset_is_rejected(tmp_path, monkeypatch):
    target = tmp_path / "eval/datasets"
    shutil.copytree(evaluation_runner.ROOT / "eval/datasets", target)
    path = target / "test.jsonl"
    path.write_bytes(path.read_bytes() + b"\n")
    monkeypatch.setattr(evaluation_runner, "ROOT", tmp_path)
    with pytest.raises(ValueError, match="Dataset changed"):
        load_cases("test")


def test_mock_baseline_replays_multiturn_rag_and_dependency_failures(settings, monkeypatch):
    from app.retrieval.provider import RetrievalProvider

    settings.rag_api_key = "must-never-be-sent"
    sent = []

    async def reject(*args, **kwargs):
        sent.append(True)
        raise AssertionError("Mock evaluation must not call an external RAG provider")

    monkeypatch.setattr(RetrievalProvider, "post", reject)
    cases, _, _ = load_cases("dev")
    cases = [
        case
        for case in cases
        if case.id in {"more_01", "rag_01", "failure_01", "failure_04", "itinerary_01"}
    ]
    results = run_cases(cases, mode="mock", settings=settings)
    summary = summarize(results)
    assert summary["passed"] == summary["attempted"] == 5
    assert summary["business_outcomes"]["no_results"] == 1
    assert summary["error_categories"]["provider_unavailable"] == 1
    assert sent == []


def test_failed_expectation_does_not_change_the_mock_model_response():
    cases, _, _ = load_cases("dev")
    case = copy.deepcopy(next(case for case in cases if case.id == "count_01"))
    case.turns[0].expected.exact_places = 99
    results = run_cases([case], mode="mock")
    assert results[0]["status"] == "failed"
    assert results[0]["turns"][0]["place_count"] == 1
    assert not results[0]["turns"][0]["checks"]["requested_place_count"]


def test_unspecified_expansion_counts_remain_model_decisions():
    turn = Turn(text="多推荐几家", expected={"new_places": True, "min_places": 1})
    places = [{"poi_id": key, "source_ref": "amap:poi:" + key} for key in ("old", "new")]
    message = {"content": "还可以选这里", "map_result": {"places": places}}
    checks = score_turn(turn, {"status": "succeeded"}, message, {}, {"old"})
    assert all(checks.values())
    turn.expected.no_repeats = True
    assert not score_turn(turn, {"status": "succeeded"}, message, {}, {"old"})["no_repeated_places"]


def test_reports_omit_prompts_and_private_configuration(tmp_path):
    cases, _, _ = load_cases("dev")
    results = run_cases(cases[:1], mode="mock")
    report = {
        "mode": "mock",
        "split": "dev",
        "dataset_version": "test",
        "dataset_sha256": "dataset",
        "source_sha256": "source",
        "results": results,
        "summary": summarize(results),
    }
    write_reports(report, tmp_path)
    stored = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert "模拟契约检查" in (tmp_path / "report.md").read_text(encoding="utf-8")
    assert "text" not in json.dumps(stored) and "password" not in json.dumps(stored)
    assert cases[0].turns[0].text not in json.dumps(stored, ensure_ascii=False)
