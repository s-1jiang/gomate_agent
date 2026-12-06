from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        validate_assignment=True,
        hide_input_in_errors=True,
    )

    app_name: str = "GoMate"
    database_path: Path = Path("data/gomate.db")
    database_url: SecretStr = SecretStr("")
    database_pool_size: int = Field(default=8, ge=1, le=64)
    database_pool_max_waiting: int = Field(default=16, ge=1, le=256)
    database_pool_timeout_seconds: float = Field(default=3, gt=0, le=15)
    token_ttl_seconds: int = Field(default=86400, ge=60)
    remember_token_ttl_seconds: int = Field(default=2592000, ge=60, le=7776000)
    auth_cookie_secure: bool = False
    observability_token: SecretStr = SecretStr("")
    trusted_proxy_hosts: str = ""
    trusted_proxy_cidrs: str = ""
    register_requests_per_ip: int = Field(default=10, ge=1)
    register_requests_global: int = Field(default=100, ge=1)
    register_window_seconds: int = Field(default=900, ge=1, le=86400)
    login_requests_global: int = Field(default=300, ge=1)
    auth_hash_concurrency: int = Field(default=2, ge=1, le=8)
    run_requests_per_user: int = Field(default=20, ge=1)
    run_requests_per_ip: int = Field(default=60, ge=1)
    run_rate_seconds: int = Field(default=60, ge=1, le=3600)
    knowledge_requests_per_user: int = Field(default=10, ge=1)
    global_max_active_runs: int = Field(default=32, ge=1)
    admission_db_timeout_seconds: float = Field(default=1, gt=0, le=5)
    max_model_input_chars: int = Field(default=120000, ge=16000, le=512000)
    task_execution_mode: Literal["inline", "queue"] = "inline"
    rabbitmq_host: str = "127.0.0.1"
    rabbitmq_port: int = Field(default=5672, ge=1, le=65535)
    rabbitmq_user: str = "gomate"
    rabbitmq_password: SecretStr = SecretStr("")
    rabbitmq_vhost: str = "/"
    rabbitmq_queue: str = Field(default="gomate.runs.v1", pattern=r"^[A-Za-z0-9_.-]{1,100}$")
    worker_concurrency: int = Field(default=2, ge=1, le=4)
    worker_stale_seconds: int = Field(default=30, ge=15, le=120)
    login_max_attempts: int = Field(default=5, ge=1)
    login_window_seconds: int = Field(default=300, ge=1)
    run_timeout_seconds: int = Field(default=600, gt=0)
    max_active_runs_per_user: int = Field(default=2, ge=1)
    max_tool_calls_per_run: int = Field(default=64, ge=0)
    max_external_requests_per_run: int = Field(default=96, ge=0)
    max_llm_calls_per_run: int = Field(default=32, ge=0)
    tool_timeout_seconds: float = Field(default=10, gt=0)
    max_parallel_tools_per_run: int = Field(default=4, ge=1)
    llm_provider: Literal["deepseek"] = "deepseek"
    deepseek_api_key: SecretStr = SecretStr("")
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-flash"
    deepseek_thinking: Literal["disabled", "enabled"] = "disabled"
    llm_timeout_seconds: float = Field(default=60, gt=0)
    chat_history_messages: int = Field(default=20, ge=1, le=100)
    chat_history_chars: int = Field(default=40000, ge=16000, le=160000)
    chat_max_output_tokens: int = Field(default=8192, ge=128, le=8192)
    map_provider: Literal["amap"] = "amap"
    amap_web_service_key: SecretStr = SecretStr("")
    amap_js_api_key: str = ""
    amap_js_security_code: SecretStr = SecretStr("")
    default_city: str = ""
    map_timeout_seconds: float = Field(default=10, gt=0, le=30)
    amap_min_interval_seconds: float = Field(default=1.1, ge=0, le=5)
    transit_walk_fallback_meters: int = Field(default=2000, ge=0, le=5000)
    max_review_rounds: int = Field(default=4, ge=0, le=8)
    agent_runtime_enabled: bool = True
    agent_engine_version: str = Field(default="v1", pattern=r"^[a-zA-Z0-9_.-]{1,40}$")
    agent_max_recoveries: int = Field(default=2, ge=0, le=5)
    agent_recovery_min_remaining_seconds: int = Field(default=15, ge=1, le=120)
    agent_max_research_rounds: int = Field(default=1, ge=0, le=2)
    model_unknown_max_retries: int = Field(default=1, ge=0, le=2)
    model_global_concurrency: int = Field(default=4, ge=1, le=64)
    model_admission_wait_seconds: float = Field(default=5, ge=0, le=15)
    model_requests_per_minute: int = Field(default=120, ge=1)
    model_tokens_per_minute: int = Field(default=1000000, ge=1)
    model_run_token_limit: int = Field(default=500000, ge=1)
    model_user_daily_token_limit: int = Field(default=5000000, ge=1)
    model_global_daily_token_limit: int = Field(default=20000000, ge=1)
    model_user_daily_cost_limit: int = Field(default=0, ge=0)
    model_global_daily_cost_limit: int = Field(default=0, ge=0)
    model_input_miss_price: int = Field(default=0, ge=0)
    model_input_hit_price: int = Field(default=0, ge=0)
    model_output_price: int = Field(default=0, ge=0)
    model_price_version: str = Field(default="unpriced", pattern=r"^[a-zA-Z0-9_.-]{1,60}$")
    model_circuit_enabled: bool = True
    model_circuit_failure_threshold: int = Field(default=3, ge=1, le=20)
    model_circuit_cooldown_seconds: int = Field(default=10, ge=1, le=300)
    tavily_api_key: SecretStr = SecretStr("")
    web_search_timeout_seconds: float = Field(default=12, gt=0, le=30)
    rag_mode: Literal["lexical", "hybrid"] = "hybrid"
    rag_api_key: SecretStr = SecretStr("")
    rag_provider_base_url: str = "https://api.siliconflow.cn/v1"
    rag_embedding_model: str = "BAAI/bge-m3"
    rag_embedding_dimensions: int = Field(default=1024, ge=2, le=4096)
    rag_rerank_model: str = "BAAI/bge-reranker-v2-m3"
    rag_rerank_enabled: bool = True
    rag_vector_backend: Literal["exact", "pgvector"] = "exact"
    rag_pgvector_approximate: bool = False
    rag_lexical_candidates: int = Field(default=30, ge=5, le=100)
    rag_dense_candidates: int = Field(default=30, ge=5, le=100)
    rag_rrf_k: int = Field(default=60, ge=1, le=1000)
    rag_rerank_candidates: int = Field(default=30, ge=5, le=100)
    rag_min_cosine: float = Field(default=0.15, ge=-1, le=1)
    rag_min_rerank_score: float = Field(default=0, ge=0, le=1)
    rag_timeout_seconds: float = Field(default=10, gt=0, le=30)
    rag_embedding_batch_size: int = Field(default=16, ge=1, le=32)
    rag_global_concurrency: int = Field(default=4, ge=1, le=32)
    rag_requests_per_minute: int = Field(default=120, ge=1)
    rag_user_daily_input_limit: int = Field(default=2000000, ge=1)
    rag_global_daily_input_limit: int = Field(default=20000000, ge=1)
    rag_exact_vector_limit: int = Field(default=2000, ge=1, le=10000)
    rag_search_requests_per_user: int = Field(default=60, ge=1)

    @field_validator("rag_provider_base_url")
    @classmethod
    def rag_url(cls, value):
        from urllib.parse import urlsplit

        parsed = urlsplit(value)
        local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or (parsed.scheme != "https" and not (local and parsed.scheme == "http"))
        ):
            raise ValueError("RAG provider needs HTTPS or a loopback HTTP endpoint")
        return value.rstrip("/")

    @field_validator("trusted_proxy_hosts")
    @classmethod
    def proxy_hosts(cls, value):
        import re

        hosts = [host.strip().lower() for host in value.split(",") if host.strip()]
        if len(hosts) > 8 or any(
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", host) for host in hosts
        ):
            raise ValueError("Use at most eight explicit proxy host names")
        return ",".join(dict.fromkeys(hosts))

    @field_validator("database_url")
    @classmethod
    def postgres_url(cls, value):
        from urllib.parse import urlsplit

        raw = value.get_secret_value()
        if not raw:
            return value
        try:
            parsed = urlsplit(raw)
            if parsed.scheme not in {"postgresql", "postgres"} or not parsed.hostname:
                raise ValueError
            if parsed.fragment or not parsed.path.strip("/"):
                raise ValueError
            if parsed.port is not None and parsed.port < 1:
                raise ValueError
        except ValueError:
            raise ValueError("DATABASE_URL must be a PostgreSQL URL with a database name") from None
        return value

    @field_validator("trusted_proxy_cidrs")
    @classmethod
    def proxy_networks(cls, value):
        import ipaddress

        networks = [
            ipaddress.ip_network(item.strip(), strict=False)
            for item in value.split(",")
            if item.strip()
        ]
        if len(networks) > 8 or any(network.prefixlen == 0 for network in networks):
            raise ValueError("Use explicit trusted proxy networks, not a wildcard")
        return ",".join(map(str, networks))

    @model_validator(mode="after")
    def cost_policy(self):
        if self.model_user_daily_cost_limit or self.model_global_daily_cost_limit:
            if (
                not self.model_input_miss_price
                or not self.model_output_price
                or self.model_price_version == "unpriced"
            ):
                raise ValueError("A money budget requires explicit prices and a price version")
        if self.model_input_hit_price > self.model_input_miss_price:
            raise ValueError("Cache input price must not exceed reserved input price")
        return self
