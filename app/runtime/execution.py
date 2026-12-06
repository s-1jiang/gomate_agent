import asyncio
import json
import logging
import time
from contextlib import contextmanager

from app.agents.registry import AGENTS
from app.core.errors import AppError
from app.runtime.context import (
    Node,
    dispatch_context,
    encoded,
    fingerprint,
    input_bound,
    node_context,
    output_context,
    runtime_context,
    serializable,
    usage_context,
    validated_usage,
)
from app.runtime.repository import RuntimeRepository
from app.runtime.retry import UNKNOWN_RETRY_ERRORS
from app.security.prompting import protect_messages
from app.tools.budget import delivery_reserve

logger = logging.getLogger("gomate.execution")


class AgentRuntime:
    def __init__(self, database, auth, run, settings):
        self.repository = RuntimeRepository(
            database, auth, run["id"], run["fencing_token"], settings
        )
        self.settings, self.run, self.locks = settings, run, {}

    @contextmanager
    def activate(self):
        token = runtime_context.set(self)
        try:
            yield
        finally:
            runtime_context.reset(token)

    async def bind(self, context):
        await asyncio.to_thread(
            self.repository.bind,
            fingerprint(
                {
                    "context": context,
                    "model": self.settings.deepseek_model,
                    "thinking": self.settings.deepseek_thinking,
                    "output_limit": self.settings.chat_max_output_tokens,
                    "provider": self.settings.deepseek_base_url,
                    "default_city": self.settings.default_city,
                    "review_rounds": self.settings.max_review_rounds,
                    "research_rounds": self.settings.agent_max_research_rounds,
                    "walking_fallback": self.settings.transit_walk_fallback_meters,
                }
            ),
        )

    def event(self, step, node, reused):
        logger.info(
            "agent_step run_id=%s trace_id=%s step_id=%s agent=%s stage=%s reused=%s",
            self.run["id"],
            self.run.get("trace_id") or self.run["id"],
            step["id"],
            node.agent,
            node.stage,
            reused,
        )

    async def tool(self, node, payload, operation, adapter):
        digest = fingerprint(payload)
        key = "tool:" + node.agent + ":" + node.stage + ":" + digest
        async with self.locks.setdefault(key, asyncio.Lock()):
            step, reused = await asyncio.to_thread(self.repository.begin, key, digest, node, "tool")
            self.event(step, node, reused)
            if reused:
                return adapter.validate_python(json.loads(step["output_json"]))
            try:
                result = await operation()
                output = serializable(result)
                if len(encoded(output).encode()) > 2_000_000:
                    raise AppError("STEP_OUTPUT_TOO_LARGE", "本次结果较多，请缩小范围后重试", 429)
                await asyncio.to_thread(self.repository.complete_step, step, output)
                return result
            except BaseException as exc:
                await asyncio.to_thread(
                    self.repository.fail_step,
                    step,
                    exc.code if isinstance(exc, AppError) else "STEP_FAILED",
                )
                raise


class ModelGateway:
    """Shared admission and bounded, separately accounted retries for unknown outputs."""

    def __init__(self, model, runtime):
        self.model, self.runtime = model, runtime

    async def reserve(self, step, messages, limit, budget):
        end = time.monotonic() + self.runtime.settings.model_admission_wait_seconds
        while True:
            try:
                return await asyncio.to_thread(
                    self.runtime.repository.reserve_model,
                    step,
                    input_bound(messages),
                    limit,
                    delivery_tokens=(delivery_reserve.get() or {}).get("tokens", 0),
                )
            except AppError as exc:
                delay = exc.retry_after or 1
                if (
                    exc.code not in {"MODEL_CAPACITY", "MODEL_RATE_LIMITED"}
                    or time.monotonic() + delay > end
                    or budget.remaining() <= delay
                ):
                    raise
                await asyncio.sleep(delay)
                budget.remaining()

    async def complete(self, messages, budget, **kwargs):
        runtime = self.runtime
        node = node_context.get() or Node("supervisor", "structured")
        if node.agent not in AGENTS:
            raise AppError("AGENT_SCOPE_CHANGED", "任务角色不可用，请重新发起需求", 403)
        messages = protect_messages(messages, budget)
        limit = runtime.settings.chat_max_output_tokens
        stage_limits = {
            "search_arguments": 512,
            "scope_routing": 256,
            "anchor_selection": 256,
            "transport_strategy": 256,
            "research_plan": 768,
            "itinerary_review": 1536,
        }
        limit = min(limit, stage_limits.get(node.stage, limit))
        payload = {
            "messages": [item.model_dump() for item in messages],
            "options": kwargs,
            "model": runtime.settings.deepseek_model,
            "thinking": runtime.settings.deepseek_thinking,
            "output_limit": limit,
            "engine": runtime.settings.agent_engine_version,
        }
        digest = fingerprint(payload)
        key = "model:" + node.agent + ":" + node.stage + ":" + digest
        async with runtime.locks.setdefault(key, asyncio.Lock()):
            while True:
                budget.remaining()
                step, reused = await asyncio.to_thread(
                    runtime.repository.begin, key, digest, node, "model"
                )
                runtime.event(step, node, reused)
                if reused:
                    return json.loads(step["output_json"])
                try:
                    return await self._attempt(step, messages, limit, budget, **kwargs)
                except AppError as exc:
                    if exc.code not in UNKNOWN_RETRY_ERRORS or not await asyncio.to_thread(
                        runtime.repository.can_retry_model, step
                    ):
                        raise
                    budget.remaining()
                    logger.info(
                        "model_unknown_retry run_id=%s step_id=%s attempt=%s",
                        runtime.run["id"],
                        step["id"],
                        step["attempt"],
                    )
                    await asyncio.sleep(0.25)

    async def _attempt(self, step, messages, limit, budget, **kwargs):
        repository = self.runtime.repository
        call_id, usage, was_sent = None, {}, False

        async def dispatched():
            nonlocal was_sent
            await asyncio.to_thread(repository.sent, call_id, step)
            was_sent = True

        usage_token = usage_context.set(usage)
        dispatch_token = dispatch_context.set(dispatched)
        output_token = output_context.set(limit)
        try:
            call_id = await self.reserve(step, messages, limit, budget)
            if not getattr(self.model, "tracks_dispatch", False):
                await dispatched()  # Opaque/test adapters are conservatively considered sent.
            result = await self.model.complete(messages, budget, **kwargs)
            await asyncio.to_thread(
                repository.finish_model, call_id, step, validated_usage(usage), result
            )
            return result
        except BaseException as exc:
            # Each retry keeps its predecessor's unknown allocation and reserves a new one.
            safe = not was_sent or (
                isinstance(exc, AppError)
                and exc.code
                in {
                    "PROVIDER_NOT_CONFIGURED",
                    "PROMPT_CONTEXT_LIMIT",
                    "BUDGET_EXCEEDED",
                    "DELIVERY_RESERVE",
                    "PROMPT_BOUNDARY_ERROR",
                    "TOKEN_BUDGET_EXCEEDED",
                    "COST_BUDGET_EXCEEDED",
                    "MODEL_CAPACITY",
                    "MODEL_RATE_LIMITED",
                }
            )
            if call_id:
                await asyncio.to_thread(
                    repository.settle,
                    call_id,
                    validated_usage(usage),
                    safe,
                    exc.code if isinstance(exc, AppError) else "STEP_FAILED",
                )
            await asyncio.to_thread(
                repository.fail_step,
                step,
                exc.code if isinstance(exc, AppError) else "STEP_FAILED",
                bool(call_id and not safe and validated_usage(usage) is None),
            )
            raise
        finally:
            usage_context.reset(usage_token)
            dispatch_context.reset(dispatch_token)
            output_context.reset(output_token)
