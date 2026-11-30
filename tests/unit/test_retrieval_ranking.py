import math

import pytest

from app.retrieval.provider import usage_counts
from app.retrieval.ranking import bm25, normalize, rrf, terms


def test_rrf_uses_one_based_ranks_and_one_vote_per_channel():
    ranked = rrf([["a", "a", "b"], ["b", "c"]], k=60)
    scores = dict(ranked)
    assert [item[0] for item in ranked] == ["b", "a", "c"]
    assert scores["b"] == pytest.approx(1 / 62 + 1 / 61)
    assert scores["a"] == pytest.approx(1 / 61)
    assert rrf([["b", "a"], ["a", "b"]]) == sorted(rrf([["b", "a"], ["a", "b"]]))


def test_rrf_empty_channels_and_weights():
    assert rrf([[], []]) == []
    assert rrf([["a"], ["b"]], weights=[1, 2])[0][0] == "b"
    for kwargs in ({"k": 0}, {"weights": [math.nan, 1]}, {"weights": [1]}):
        with pytest.raises(ValueError):
            rrf([["a"], ["b"]], **kwargs)


def test_bm25_matches_hand_calculation_and_length_normalization():
    lengths = {"short": 3, "long": 30, "none": 5}
    ranking = bm25([("short", "coffee", 1), ("long", "coffee", 1)], lengths, ["coffee"])
    inverse = math.log1p((3 - 2 + 0.5) / (2 + 0.5))
    expected = inverse * 2.2 / (1 + 1.2 * (0.25 + 0.75 * 3 / (38 / 3)))
    assert ranking[0][0] == "short" and ranking[0][1] == pytest.approx(expected)
    assert bm25([], {}, ["coffee"]) == []
    assert terms("COFFEE 咖啡馆") == {"coffee": 1, "咖啡": 1, "啡馆": 1}


@pytest.mark.parametrize(
    "vector", [[0, 0], [float("nan"), 1], [float("inf"), 1], [True, 1], [1], "bad"]
)
def test_invalid_vectors_are_rejected(vector):
    with pytest.raises(ValueError):
        normalize(vector, 2)


def test_cosine_normalization():
    assert normalize([3, 4], 2) == pytest.approx([0.6, 0.8])


def test_siliconflow_embedding_and_rerank_usage_formats():
    assert usage_counts({"usage": {"total_tokens": 20}})[0] == 20
    total, observation = usage_counts(
        {"meta": {"tokens": {"input_tokens": 12, "output_tokens": 3}}}
    )
    assert total == 15 and observation == {"prompt_tokens": 12, "completion_tokens": 3}
    assert usage_counts({"usage": None, "meta": {"tokens": {"input_tokens": True}}}) == (None, {})
