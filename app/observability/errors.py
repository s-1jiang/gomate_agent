"""Bounded error labels; never classify by provider/user-controlled message text."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ErrorClassification:
    category: str
    origin: str


GROUPS = {
    ("authentication", "client"): {"UNAUTHORIZED", "INVALID_CREDENTIALS"},
    ("authorization", "client"): {
        "CROSS_SITE_REQUEST",
        "CSRF_REQUIRED",
        "TOOL_FORBIDDEN",
        "AGENT_SCOPE_CHANGED",
    },
    ("input", "client"): {"INVALID_ARGUMENT", "NOT_FOUND", "RECONCILIATION_INVALID"},
    ("conflict", "client"): {
        "SESSION_BUSY",
        "USERNAME_TAKEN",
        "IDEMPOTENCY_CONFLICT",
        "KNOWLEDGE_CHANGED",
        "RUN_CONTEXT_CHANGED",
        "WORKFLOW_VERSION_CHANGED",
        "MODEL_RESULT_UNKNOWN",
        "STEP_BUSY",
        "RECONCILIATION_CONFLICT",
    },
    ("capacity", "client"): {
        "RATE_LIMITED",
        "RUN_LIMIT_EXCEEDED",
        "BUDGET_EXCEEDED",
        "KNOWLEDGE_LIMIT",
        "PROMPT_CONTEXT_LIMIT",
        "TOKEN_BUDGET_EXCEEDED",
        "COST_BUDGET_EXCEEDED",
        "MODEL_RATE_LIMITED",
        "STEP_OUTPUT_TOO_LARGE",
    },
    ("capacity", "application"): {
        "SYSTEM_CAPACITY",
        "AUTH_BUSY",
        "ADMISSION_UNAVAILABLE",
        "DATABASE_UNAVAILABLE",
        "MODEL_CAPACITY",
        "MODEL_CIRCUIT_OPEN",
    },
    ("configuration", "application"): {
        "PROVIDER_NOT_CONFIGURED",
        "MAP_NOT_CONFIGURED",
        "MAP_DISPLAY_NOT_CONFIGURED",
        "PROVIDER_BAD_REQUEST",
        "MIGRATION_CHANGED",
    },
    ("provider_auth", "provider"): {
        "PROVIDER_AUTH_FAILED",
        "MAP_AUTH_FAILED",
        "ROUTE_AUTH_FAILED",
        "WEB_AUTH_FAILED",
    },
    ("provider_capacity", "provider"): {
        "PROVIDER_RATE_LIMITED",
        "PROVIDER_BALANCE_LOW",
        "MAP_RATE_LIMITED",
        "ROUTE_RATE_LIMITED",
        "WEB_RATE_LIMITED",
    },
    ("provider_unavailable", "provider"): {
        "PROVIDER_UNAVAILABLE",
        "PROVIDER_BUSY",
        "PROVIDER_GENERATION_ABORTED",
        "MAP_UNAVAILABLE",
        "ROUTE_UNAVAILABLE",
        "WEB_UNAVAILABLE",
        "MAP_DISPLAY_UNAVAILABLE",
    },
    ("provider_output", "provider"): {
        "INVALID_PROVIDER_RESPONSE",
        "INVALID_MAP_OUTPUT",
        "INVALID_ROUTE_OUTPUT",
        "INVALID_WEB_OUTPUT",
    },
    ("model_output", "model"): {
        "EMPTY_MODEL_OUTPUT",
        "INVALID_AGENT_OUTPUT",
        "LLM_OUTPUT_TRUNCATED",
        "MODEL_REFUSED",
        "INVALID_REVIEW",
        "STALE_REVIEW",
        "STALE_AGENT_RESULT",
    },
    ("provider_timeout", "provider"): {"LLM_TIMEOUT", "MAP_TIMEOUT", "ROUTE_TIMEOUT"},
    ("business_constraint", "business"): {
        "ROUTE_NOT_FOUND",
        "ROUTE_CITY_UNKNOWN",
        "NO_PROGRESS",
        "RESEARCH_LIMIT",
    },
    ("cancelled", "client"): {"CANCELLED"},
    ("timeout", "application"): {"RUN_TIMEOUT"},
    ("interrupted", "application"): {"SERVICE_RESTARTED", "WORKER_LOST"},
    ("internal", "application"): {
        "CHAT_FAILED",
        "INTERNAL_ERROR",
        "INVALID_JOB_CLAIM",
        "MODEL_USAGE_OVERRUN",
        "STEP_FAILED",
        "RECOVERY_PENDING",
        "INVALID_MAP_ARGUMENT",
        "INVALID_ROUTE_ARGUMENT",
        "PROMPT_BOUNDARY_ERROR",
        "DATABASE_ERROR",
    },
}
CLASSIFICATIONS = {
    code: ErrorClassification(*labels) for labels, codes in GROUPS.items() for code in codes
}


def classify_error(code: str | None, status: int | None = None) -> ErrorClassification:
    if code in CLASSIFICATIONS:
        return CLASSIFICATIONS[code]
    if code == "HTTP_404":
        return ErrorClassification("input", "client")
    if status is not None and 400 <= status < 500:
        return ErrorClassification("input", "client")
    return ErrorClassification("internal", "application")


def safe_error_code(code: str) -> str:
    return code if code in CLASSIFICATIONS else "INTERNAL_ERROR"
