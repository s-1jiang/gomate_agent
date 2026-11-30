"""SiliconFlow-compatible embeddings/rerank with shared, content-free admission records."""

import asyncio
import hashlib
import json
import math
import time
from uuid import uuid4

import httpx

from app.core.errors import AppError
from app.db.postgres import lock_resource
from app.db.repositories import RunRepository
from app.observability.provider import observe_provider, record_usage
from app.retrieval.ranking import normalize


def profile(settings):
    content = (
        settings.rag_provider_base_url,
        settings.rag_embedding_model,
        settings.rag_embedding_dimensions,
        "title-text-v1",
    )
    return hashlib.sha256(json.dumps(content).encode()).hexdigest()


def configured(settings):
    return settings.rag_mode == "hybrid" and bool(settings.rag_api_key.get_secret_value())


def usage_counts(data):
    def valid(value):
        return type(value) is int and 0 <= value <= 1_000_000_000

    usage = data.get("usage")
    if isinstance(usage, dict):
        total = usage.get("total_tokens", usage.get("prompt_tokens"))
        if valid(total):
            return total, {
                "prompt_tokens": usage.get("prompt_tokens", total),
                "completion_tokens": usage.get("completion_tokens", 0),
            }
    meta = data.get("meta")
    counts = meta.get("tokens") if isinstance(meta, dict) else None
    if isinstance(counts, dict) and valid(counts.get("input_tokens")):
        output = counts.get("output_tokens", 0)
        if valid(output):
            return counts["input_tokens"] + output, {
                "prompt_tokens": counts["input_tokens"],
                "completion_tokens": output,
            }
    return None, {}


class RetrievalProvider:
    def __init__(self, database, settings, *, transport=None):
        self.database, self.settings, self.transport = database, settings, transport

    def reserve(self, auth, operation, units, run=None, job=None):
        now = time.time()
        with self.database.connect(write=True) as connection:
            if (
                run
                and RunRepository(self.database, auth)._active(
                    connection, run["id"], run["fencing_token"]
                )
                is None
            ):
                raise AppError("CANCELLED", "任务已取消或过期", 409)
            if job:
                active = connection.execute(
                    "SELECT 1 FROM knowledge_index_jobs j JOIN knowledge_documents d "
                    "ON d.id=j.document_id AND d.user_id=j.user_id WHERE j.id=? "
                    "AND j.user_id=? AND j.state='running' AND j.fencing_token=? "
                    "AND j.lease_until>? AND d.deleted_at IS NULL",
                    (job["id"], auth.user_id, job["fencing_token"], now),
                ).fetchone()
                if not active:
                    raise AppError("RAG_JOB_CHANGED", "资料处理状态已变化", 409)
            lock_resource(connection, "gomate-retrieval-provider")
            active = connection.execute(
                "SELECT COUNT(*) FROM retrieval_provider_calls WHERE state IN "
                "('reserved','sent','unknown') AND lease_until>?",
                (now,),
            ).fetchone()[0]
            minute = int(now // 60) * 60
            day = int(now // 86400) * 86400
            recent = connection.execute(
                "SELECT COUNT(*) FROM retrieval_provider_calls WHERE minute_start=?", (minute,)
            ).fetchone()[0]
            global_units = connection.execute(
                "SELECT COALESCE(SUM(input_units),0) FROM retrieval_provider_calls "
                "WHERE day_start=?",
                (day,),
            ).fetchone()[0]
            user_units = connection.execute(
                "SELECT COALESCE(SUM(input_units),0) FROM retrieval_provider_calls "
                "WHERE day_start=? AND user_id=?",
                (day, auth.user_id),
            ).fetchone()[0]
            if active >= self.settings.rag_global_concurrency:
                raise AppError("RAG_CAPACITY", "资料检索繁忙，请稍后重试", 503, retry_after=1)
            if recent >= self.settings.rag_requests_per_minute:
                raise AppError(
                    "RAG_RATE_LIMITED", "资料检索较频繁，请稍后重试", 429, retry_after=60
                )
            if (
                global_units + units > self.settings.rag_global_daily_input_limit
                or user_units + units > self.settings.rag_user_daily_input_limit
            ):
                raise AppError("RAG_INPUT_BUDGET", "今日资料处理额度不足", 429)
            call_id = str(uuid4())
            connection.execute(
                "INSERT INTO retrieval_provider_calls(id,user_id,run_id,job_id,operation,state,"
                "input_units,lease_until,day_start,minute_start,created_at) "
                "VALUES (?,?,?,?,?,'reserved',?,?,?,?,?)",
                (
                    call_id,
                    auth.user_id,
                    run["id"] if run else None,
                    job["id"] if job else None,
                    operation,
                    units,
                    now + self.settings.rag_timeout_seconds + 5,
                    day,
                    minute,
                    now,
                ),
            )
            return call_id

    def sent(self, call_id, auth, run=None, job=None):
        with self.database.connect(write=True) as connection:
            if (
                run
                and RunRepository(self.database, auth)._active(
                    connection, run["id"], run["fencing_token"]
                )
                is None
            ):
                raise AppError("CANCELLED", "任务已取消或过期", 409)
            if (
                job
                and not connection.execute(
                    "SELECT 1 FROM knowledge_index_jobs j JOIN knowledge_documents d "
                    "ON d.id=j.document_id AND d.user_id=j.user_id WHERE j.id=? AND j.user_id=? "
                    "AND j.state='running' AND j.fencing_token=? "
                    "AND j.lease_until>? AND d.deleted_at IS NULL",
                    (job["id"], auth.user_id, job["fencing_token"], time.time()),
                ).fetchone()
            ):
                raise AppError("RAG_JOB_CHANGED", "资料处理状态已变化", 409)
            connection.execute(
                "UPDATE retrieval_provider_calls SET state='sent' WHERE id=? AND state='reserved'",
                (call_id,),
            )

    def settle(self, call_id, tokens=None, *, sent=False, code=None):
        with self.database.connect(write=True) as connection:
            lock_resource(connection, "gomate-retrieval-provider")
            row = connection.execute(
                "SELECT state,input_units FROM retrieval_provider_calls WHERE id=?", (call_id,)
            ).fetchone()
            if not row or row[0] not in {"reserved", "sent"}:
                return
            known = type(tokens) is int and 0 <= tokens <= 1_000_000_000
            state = "succeeded" if known else "unknown" if sent else "released"
            units = tokens if known else row[1] if sent else 0
            connection.execute(
                "UPDATE retrieval_provider_calls SET state=?,input_units=?,actual_tokens=?,"
                "error_code=?,lease_until=CASE WHEN ?='unknown' THEN lease_until ELSE 0 END "
                "WHERE id=?",
                (state, units, tokens if known else None, code, state, call_id),
            )

    async def post(
        self, auth, operation, payload, validate, texts, *, budget=None, run=None, job=None
    ):
        if not configured(self.settings):
            raise AppError("RAG_NOT_CONFIGURED", "语义检索尚未配置", 503)
        if budget:
            await budget.reserve("external")
        timeout = (
            min(self.settings.rag_timeout_seconds, budget.remaining())
            if budget
            else self.settings.rag_timeout_seconds
        )
        units = sum(len(text.encode()) + 128 for text in texts) + 1024
        call_id = await asyncio.to_thread(self.reserve, auth, operation, units, run, job)
        sent = False
        tokens = None
        try:
            async with asyncio.timeout(timeout):
                async with httpx.AsyncClient(
                    transport=self.transport, timeout=timeout, follow_redirects=False
                ) as client:
                    await asyncio.to_thread(self.sent, call_id, auth, run, job)
                    sent = True
                    response = await client.post(
                        self.settings.rag_provider_base_url + "/" + operation,
                        headers={
                            "Authorization": "Bearer "
                            + self.settings.rag_api_key.get_secret_value()
                        },
                        json=payload,
                    )
                    if response.status_code in {401, 403}:
                        raise AppError("RAG_PROVIDER_AUTH", "资料检索服务暂时不可用", 503)
                    if response.status_code == 429:
                        raise AppError("RAG_PROVIDER_QUOTA", "资料检索服务繁忙", 503)
                    if response.status_code != 200 or len(response.content) > 4_000_000:
                        raise AppError("RAG_PROVIDER_UNAVAILABLE", "资料检索服务暂时不可用", 503)
                    try:
                        data = response.json()
                        tokens, usage = usage_counts(data)
                        record_usage(usage)
                        result = validate(data)
                    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                        raise AppError(
                            "RAG_PROVIDER_RESPONSE", "资料检索结果暂时无法使用", 502
                        ) from None
                    if tokens is not None and tokens > units:
                        raise AppError("RAG_USAGE_OVERRUN", "资料处理用量异常，请稍后重试", 503)
            await asyncio.to_thread(
                self.settle,
                call_id,
                tokens,
                sent=True,
                code=None if tokens is not None else "RAG_USAGE_UNKNOWN",
            )
            return result
        except BaseException as exc:
            code = (
                exc.code
                if isinstance(exc, AppError)
                else "RAG_PROVIDER_TIMEOUT"
                if isinstance(exc, (TimeoutError, httpx.TimeoutException))
                else "RAG_PROVIDER_UNAVAILABLE"
            )
            await asyncio.shield(
                asyncio.to_thread(self.settle, call_id, tokens, sent=sent, code=code)
            )
            if isinstance(exc, (asyncio.CancelledError, AppError)):
                raise
            if not isinstance(exc, Exception):
                raise
            raise AppError(code, "资料检索服务暂时不可用", 503) from None

    @observe_provider("siliconflow", "embeddings")
    async def embed(self, auth, texts, **kwargs):
        def validate(data):
            rows = data["data"]
            if (
                not isinstance(rows, list)
                or len(rows) != len(texts)
                or any(type(row.get("index")) is not int for row in rows)
                or {row["index"] for row in rows} != set(range(len(texts)))
            ):
                raise ValueError("Invalid embedding indices")
            return [
                normalize(row["embedding"], self.settings.rag_embedding_dimensions)
                for row in sorted(rows, key=lambda row: row["index"])
            ]

        return await self.post(
            auth,
            "embeddings",
            {
                "model": self.settings.rag_embedding_model,
                "input": texts,
                "encoding_format": "float",
            },
            validate,
            texts,
            **kwargs,
        )

    @observe_provider("siliconflow", "rerank")
    async def rerank(self, auth, query, documents, **kwargs):
        def validate(data):
            rows = data["results"]
            if len(rows) != len(documents):
                raise ValueError("Incomplete rerank")
            seen, result = set(), []
            for row in rows:
                index, score = row["index"], row["relevance_score"]
                if (
                    type(index) is not int
                    or not 0 <= index < len(documents)
                    or index in seen
                    or type(score) not in {int, float}
                    or not math.isfinite(score)
                    or not 0 <= score <= 1
                ):
                    raise ValueError("Invalid rerank result")
                seen.add(index)
                result.append((index, score))
            return sorted(result, key=lambda item: (-item[1], item[0]))

        return await self.post(
            auth,
            "rerank",
            {
                "model": self.settings.rag_rerank_model,
                "query": query,
                "documents": documents,
                "top_n": len(documents),
                "return_documents": False,
            },
            validate,
            [query, *documents],
            **kwargs,
        )
