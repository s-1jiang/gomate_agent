"""BM25 term scoring and rank-only fusion; no provider scores are normalized together."""

import math
import re
from collections import Counter

TOKENIZER_VERSION = "zh-bigram-en-v1"


def terms(text: str) -> Counter:
    result = Counter(re.findall(r"[a-z0-9_]+", text.casefold()))
    for word in re.findall(r"[\u3400-\u9fff]+", text):
        if len(word) == 1:
            result[word] += 1
        else:
            result.update(word[index : index + 2] for index in range(len(word) - 1))
    return result


def bm25(postings, lengths, query_terms, *, k1=1.2, b=0.75):
    """Statistics must be computed solely from the caller's authorized corpus."""
    count = len(lengths)
    if not count:
        return []
    average = sum(lengths.values()) / count or 1
    frequencies = Counter(term for _, term, _ in postings)
    scores = Counter()
    wanted = set(query_terms)
    for chunk_id, term, frequency in postings:
        if term not in wanted or chunk_id not in lengths:
            continue
        inverse = math.log1p((count - frequencies[term] + 0.5) / (frequencies[term] + 0.5))
        denominator = frequency + k1 * (1 - b + b * lengths[chunk_id] / average)
        scores[chunk_id] += inverse * frequency * (k1 + 1) / denominator
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))


def rrf(rankings, *, k=60, weights=None):
    """One vote per chunk per channel; ranks start at 1 and ties are deterministic."""
    if k < 1:
        raise ValueError("RRF k must be positive")
    weights = weights or [1.0] * len(rankings)
    if len(weights) != len(rankings) or any(not math.isfinite(w) or w <= 0 for w in weights):
        raise ValueError("RRF weights must be finite and positive")
    scores = Counter()
    for ranking, weight in zip(rankings, weights, strict=True):
        seen = set()
        position = 0
        for chunk_id in ranking:
            if chunk_id in seen:
                continue
            seen.add(chunk_id)
            position += 1
            scores[chunk_id] += weight / (k + position)
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))


def normalize(vector, dimensions):
    if not isinstance(vector, list) or len(vector) != dimensions:
        raise ValueError("Embedding dimension mismatch")
    if any(type(value) not in {int, float} or not math.isfinite(value) for value in vector):
        raise ValueError("Embedding contains invalid numbers")
    length = math.sqrt(sum(value * value for value in vector))
    if not math.isfinite(length) or length <= 0:
        raise ValueError("Embedding has zero or invalid norm")
    return [value / length for value in vector]
