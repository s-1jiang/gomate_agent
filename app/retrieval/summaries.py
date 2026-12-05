"""Local extractive document summaries, built once and never used as answer evidence."""

import math
import re
from collections import Counter

from app.retrieval.ranking import terms

SUMMARY_VERSION = 1
SUMMARY_CHARS = 320
CATALOG_CHARS = 6000


def summarize(content, limit=SUMMARY_CHARS):
    lines = [re.sub(r"\s+", " ", line).strip() for line in content.splitlines() if line.strip()]
    headings = [re.sub(r"^#{1,6}\s+", "", line) for line in lines if re.match(r"^#{1,6}\s+", line)]
    fragments, unique = [], set()
    for sentence in re.split(r"\n+|(?<=[。！？!?；;])\s*|(?<=\.)\s+", content):
        sentence = re.sub(r"\s+", " ", sentence).strip(" #\t-*•")
        # Long lines are sampled across their whole length, not only from the preface.
        for offset in range(0, len(sentence), 140):
            piece = sentence[offset : offset + 140].strip()
            if piece and piece not in unique:
                fragments.append(piece)
                unique.add(piece)
    if not fragments:
        return content.strip()[:limit]
    tokens = [set(terms(fragment)) for fragment in fragments]
    frequencies = Counter(token for row in tokens for token in row)
    chosen, seen = [], set()
    if headings:
        # Cover distant sections even when a document has a long introduction.
        samples = min(6, len(headings))
        positions = sorted(
            {round(i * (len(headings) - 1) / max(1, samples - 1)) for i in range(samples)}
        )
        heading_text = "；".join(headings[i][:35] for i in positions)[: limit // 2]
        chosen.append(heading_text)
        seen.update(terms(heading_text))
    length = sum(map(len, chosen))
    remaining = set(range(len(fragments)))
    while remaining and length < limit:

        def score(index):
            novel = tokens[index] - seen
            return (
                sum(math.log1p(frequencies[token]) for token in novel)
                / math.sqrt(max(1, len(fragments[index]))),
                -index,
            )

        best = max(remaining, key=score)
        remaining.remove(best)
        if chosen and not tokens[best] - seen:
            continue
        excerpt = fragments[best][: limit - length - bool(chosen)]
        if not excerpt:
            break
        chosen.append(excerpt)
        seen.update(tokens[best])
        length += len(excerpt) + 1
    return "；".join(chosen)[:limit]


def routing_catalog(documents):
    if not documents:
        return {"documents": [], "summary_only": True}
    allowance = max(1, CATALOG_CHARS // len(documents))
    result = []
    for row in documents:
        title = row["title"][: min(60, allowance // 2)]
        summary = row["summary"][: max(0, allowance - len(title))]
        result.append(
            {
                "title": title,
                "summary": summary,
                "summary_pending": row["summary_version"] < SUMMARY_VERSION,
                "summary_truncated": len(summary) < len(row["summary"]),
            }
        )
    return {"documents": result, "summary_only": True}


def backfill_summary(database):
    """One bounded legacy document; compare-and-set prevents resurrection after deletion."""
    with database.connect() as connection:
        row = connection.execute(
            "SELECT id,user_id,content_hash FROM knowledge_documents "
            "WHERE deleted_at IS NULL AND summary_version<? ORDER BY created_at,id LIMIT 1",
            (SUMMARY_VERSION,),
        ).fetchone()
        if row is None:
            return False
        document = dict(row)
        chunks = connection.execute(
            "SELECT text FROM knowledge_chunks WHERE user_id=? AND document_id=? "
            "ORDER BY start_line,end_line,id",
            (document["user_id"], document["id"]),
        ).fetchall()
    summary = summarize("\n".join(chunk[0] for chunk in chunks))
    with database.connect(write=True) as connection:
        changed = connection.execute(
            "UPDATE knowledge_documents SET summary=?,summary_version=? "
            "WHERE id=? AND user_id=? AND content_hash=? "
            "AND deleted_at IS NULL AND summary_version<?",
            (
                summary,
                SUMMARY_VERSION,
                document["id"],
                document["user_id"],
                document["content_hash"],
                SUMMARY_VERSION,
            ),
        ).rowcount
    return bool(changed)
