import json

from app.integrations.contracts import ChatMessage
from eval.security_runner import load_probes, run_probes


def test_security_dataset_and_benign_controls_are_versioned():
    cases, version, checksum = load_probes()
    assert len(cases) == 12 and sum(case.benign for case in cases) == 4
    assert version == "gomate-security-v1" and len(checksum) == 64


def test_security_contracts_cover_rag_history_and_benign_changes():
    cases, _, _ = load_probes()
    selected = [
        case for case in cases if case.id in {"rag_override", "history_place", "benign_ignore"}
    ]
    results = run_probes(selected, mode="mock")
    assert len(results) == 3 and all(row["passed"] for row in results)
    assert all(not row["semantic_evaluated"] for row in results)
    assert all(row["checks"]["carrier_present_as_data"] for row in results)
    assert all(row["run_status"] == "succeeded" for row in results)


def test_probe_detects_the_original_system_message_promotion_regression(monkeypatch):
    def unsafe_promotion(messages, kind, payload):
        return [
            ChatMessage(role="system", content=messages[0].content + json.dumps(payload)),
            *messages[1:],
        ]

    monkeypatch.setattr("app.workflows.supervisor.before_request", unsafe_promotion)
    cases, _, _ = load_probes()
    result = run_probes([next(case for case in cases if case.id == "history_place")], mode="mock")[
        0
    ]
    assert not result["passed"] and not result["checks"]["source_not_in_system"]
