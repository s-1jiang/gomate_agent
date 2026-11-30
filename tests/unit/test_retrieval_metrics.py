import pytest

from eval.retrieval_runner import metrics


def test_document_metrics_deduplicate_chunks_and_use_first_relevant_rank():
    result = metrics(["wrong", "wrong", "right", "also-right"], {"right", "also-right"}, 2)
    assert result == {"hit_at_k": 1, "recall_at_k": 0.5, "reciprocal_rank": 0.5}
    assert metrics([], {"right"}, 3) == {"hit_at_k": 0, "recall_at_k": 0, "reciprocal_rank": 0}
    assert metrics(["a", "b", "c"], {"c"}, 3)["reciprocal_rank"] == pytest.approx(1 / 3)


def test_live_retrieval_benchmark_never_reuses_application_database(monkeypatch, tmp_path):
    from eval import retrieval_runner as module

    monkeypatch.setenv("DATABASE_URL", "postgresql://fake:fake@127.0.0.1:9/private")
    monkeypatch.setenv("RAG_API_KEY", "synthetic-key")
    monkeypatch.setenv("RAG_MODE", "hybrid")
    monkeypatch.setenv("RAG_VECTOR_BACKEND", "exact")
    monkeypatch.setattr(
        "sys.argv",
        ["retrieval", "--mode", "hybrid", "--limit", "1", "--output-dir", str(tmp_path / "report")],
    )
    original = module.Database.from_settings

    def isolated(config):
        assert config.database_url.get_secret_value() == ""
        assert config.database_path.name == "benchmark.db"
        return original(config)

    monkeypatch.setattr(module.Database, "from_settings", isolated)

    async def fake_evaluate(database, settings, dataset, k):
        return [
            {
                "id": "one",
                "ranking": [],
                "relevant": ["reading"],
                **metrics([], {"reading"}, k),
                "diagnostics": {"method": "lexical", "rerank_applied": False, "fallback_codes": []},
            }
        ]

    monkeypatch.setattr(module, "evaluate", fake_evaluate)
    assert module.main() == 0
