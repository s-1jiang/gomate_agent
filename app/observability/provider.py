"""Best-effort, content-free observations in the current Run's async context."""

import asyncio
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from uuid import uuid4

from app.core.errors import AppError
from app.observability.errors import classify_error, safe_error_code

logger = logging.getLogger("gomate.providers")
recorder_context = ContextVar("provider_recorder", default=None)
call_context = ContextVar("provider_call", default=None)


@contextmanager
def record_run(repository, run_id):
    token = recorder_context.set((repository, run_id))
    try:
        yield
    finally:
        recorder_context.reset(token)


def record_usage(usage):
    from app.runtime.context import usage_context

    sink = usage_context.get()
    if sink is not None and isinstance(usage, dict):
        sink.update(usage)
    observation = call_context.get()
    if observation is None or not isinstance(usage, dict):
        return
    for source, target in (
        ("prompt_tokens", "input_tokens"),
        ("completion_tokens", "output_tokens"),
    ):
        value = usage.get(source)
        if type(value) is int and 0 <= value <= 1_000_000_000:
            observation[target] = value


def observe_provider(provider, operation):
    def decorate(function):
        @wraps(function)
        async def wrapped(*args, **kwargs):
            recorder = recorder_context.get()
            if recorder is None:
                return await function(*args, **kwargs)
            repository, run_id = recorder
            observation = {
                "id": str(uuid4()),
                "run_id": run_id,
                "provider": provider,
                "operation": operation,
                "status": "succeeded",
                "error_code": None,
                "input_tokens": None,
                "output_tokens": None,
            }
            token, started = call_context.set(observation), time.monotonic()
            try:
                return await function(*args, **kwargs)
            except asyncio.CancelledError:
                observation.update(status="cancelled", error_code="CANCELLED")
                raise
            except Exception as exc:
                observation.update(
                    status="failed",
                    error_code=safe_error_code(exc.code)
                    if isinstance(exc, AppError)
                    else "INTERNAL_ERROR",
                )
                raise
            finally:
                call_context.reset(token)
                observation["duration_ms"] = max(0, (time.monotonic() - started) * 1000)
                try:
                    await asyncio.to_thread(repository.record_provider, observation)
                except Exception:
                    # Never expose an exception body: DB/provider errors can contain private data.
                    logger.warning("provider_observation_write_failed run_id=%s", run_id)
                classification = classify_error(observation["error_code"])
                logger.info(
                    "provider_operation run_id=%s provider=%s operation=%s status=%s "
                    "error_category=%s duration_ms=%.1f",
                    run_id,
                    provider,
                    operation,
                    observation["status"],
                    classification.category if observation["error_code"] else "none",
                    observation["duration_ms"],
                )

        return wrapped

    return decorate
