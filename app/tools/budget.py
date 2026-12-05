import asyncio
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Literal

from app.core.errors import AppError

BudgetKind = Literal["tool", "external", "llm"]
delivery_reserve = ContextVar("delivery_reserve", default=None)


@dataclass
class RunBudget:
    """Shared by all tasks in ONE process. Durable gateway accounting is a later phase."""

    deadline: float
    limits: dict[BudgetKind, int]
    counts: dict[BudgetKind, int] = field(
        default_factory=lambda: {"tool": 0, "external": 0, "llm": 0}
    )
    max_prompt_chars: int = 120000
    durable_reserve: object = field(default=None, repr=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _cancelled: bool = field(default=False, init=False, repr=False)

    @classmethod
    def create(
        cls,
        *,
        timeout: float = 120,
        tool: int = 16,
        external: int = 32,
        llm: int = 12,
        prompt_chars: int = 120000,
    ):
        if timeout <= 0 or min(tool, external, llm) < 0:
            raise ValueError("Budget limits must be non-negative and timeout must be positive")
        if prompt_chars < 1:
            raise ValueError("Prompt capacity must be positive")
        return cls(
            time.monotonic() + timeout,
            {"tool": tool, "external": external, "llm": llm},
            max_prompt_chars=prompt_chars,
        )

    def check_prompt_size(self, size: int) -> None:
        self.remaining()
        if size > self.max_prompt_chars:
            raise AppError("PROMPT_CONTEXT_LIMIT", "本次内容较多，请缩小范围后重试", 429)

    def remaining(self) -> float:
        if self._cancelled:
            raise AppError("CANCELLED", "任务已取消", 409)
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise AppError("RUN_TIMEOUT", "任务已超时", 408)
        return remaining

    @contextmanager
    def optional_work(self, *, tokens=30000, models=3, seconds=20):
        token = delivery_reserve.set(
            {"tokens": tokens, "llm": models, "external": models + 6, "tool": 0, "seconds": seconds}
        )
        try:
            yield
        finally:
            delivery_reserve.reset(token)

    async def reserve(self, kind: BudgetKind) -> None:
        async with self._lock:
            self.remaining()
            if self.counts[kind] >= self.limits[kind]:
                raise AppError("BUDGET_EXCEEDED", f"{kind} 调用次数已达上限", 429)
            reserve = delivery_reserve.get() or {}
            limit = self.limits[kind] - reserve.get(kind, 0)
            if self.counts[kind] >= limit or self.remaining() <= reserve.get("seconds", 0):
                raise AppError("DELIVERY_RESERVE", "已为结果交付保留额度，停止可选增强", 429)
            if self.durable_reserve is not None:
                self.counts.update(await asyncio.to_thread(self.durable_reserve, kind, limit))
            else:
                self.counts[kind] += 1

    async def cancel(self) -> None:
        async with self._lock:
            self._cancelled = True
