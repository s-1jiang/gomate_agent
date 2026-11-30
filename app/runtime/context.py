import hashlib
import json
import platform
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from importlib.metadata import version
from pathlib import Path

from pydantic import BaseModel

runtime_context = ContextVar("agent_runtime", default=None)
node_context = ContextVar("agent_node", default=None)
dispatch_context = ContextVar("provider_dispatch", default=None)
usage_context = ContextVar("provider_usage", default=None)
output_context = ContextVar("provider_output_limit", default=None)


@lru_cache(maxsize=1)
def code_revision():
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(path.read_text(encoding="utf-8").encode())
    digest.update(platform.python_version().encode())
    for package in ("pydantic", "httpx", "aio-pika", "psycopg"):
        digest.update((package + ":" + version(package)).encode())
    return digest.hexdigest()[:16]


def engine_version(settings):
    return settings.agent_engine_version + "." + code_revision()


@dataclass(frozen=True)
class Node:
    agent: str
    stage: str


def serializable(value):
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {key: serializable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [serializable(item) for item in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def encoded(value):
    return json.dumps(
        serializable(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def fingerprint(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def input_bound(messages):
    # Conservative accounting units, not a tokenizer: UTF-8 byte fallback plus envelope headroom.
    return sum(len(message.content.encode()) + 128 for message in messages) + 1024


def validated_usage(usage):
    if not isinstance(usage, dict):
        return None
    result = {}
    for key in ("prompt_tokens", "completion_tokens"):
        value = usage.get(key)
        if type(value) is not int or not 0 <= value <= 1_000_000_000:
            return None
        result[key] = value
    hit = usage.get("prompt_cache_hit_tokens")
    if type(hit) is not int or not 0 <= hit <= result["prompt_tokens"]:
        hit = 0  # Missing breakdown is conservatively priced as uncached input.
    result["cache_hit_tokens"] = hit
    result["cache_miss_tokens"] = result["prompt_tokens"] - hit
    reasoning = usage.get("completion_tokens_details", {})
    reasoning = reasoning.get("reasoning_tokens") if isinstance(reasoning, dict) else None
    result["reasoning_tokens"] = (
        reasoning
        if type(reasoning) is int and 0 <= reasoning <= result["completion_tokens"]
        else None
    )
    return result
