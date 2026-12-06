import json
import math
import time
from uuid import uuid4

from app.core.errors import AppError
from app.db.postgres import for_update, lock_resource
from app.db.repositories import RunRepository
from app.runtime import circuit
from app.runtime.context import engine_version
from app.runtime.retry import dispatched_attempts, unknown_retry_available


def account_keys(user_id, run_id):
    return ("run:" + run_id, "user:" + user_id, "global", "minute")


def price(tokens_in, tokens_out, pricing, hit=0):
    if not pricing["input"] or not pricing["output"]:
        return None
    hit_price = pricing["hit"] or pricing["input"]
    total = (tokens_in - hit) * pricing["input"] + hit * hit_price + tokens_out * pricing["output"]
    return (total + 999_999) // 1_000_000


class RuntimeRepository:
    def __init__(self, database, auth, run_id, fence, settings):
        self.database, self.auth, self.run_id = database, auth, run_id
        self.fence, self.settings = fence, settings
        self.runs = RunRepository(database, auth)

    def active(self, connection):
        row = self.runs._active(connection, self.run_id, self.fence)
        if row is None:
            raise AppError("CANCELLED", "任务已取消或过期", 409)
        if row["engine_version"] and row["engine_version"] != engine_version(self.settings):
            raise AppError("WORKFLOW_VERSION_CHANGED", "任务版本已更新，请重新发送需求", 409)
        return row

    def bind(self, context_hash):
        with self.database.connect(write=True) as connection:
            row = self.active(connection)
            if row["engine_version"] and row["engine_version"] != engine_version(self.settings):
                raise AppError("WORKFLOW_VERSION_CHANGED", "任务版本已更新，请重新发送需求", 409)
            if row["context_hash"] and row["context_hash"] != context_hash:
                raise AppError("RUN_CONTEXT_CHANGED", "会话资料已变化，请重新发送需求", 409)
            connection.execute(
                "UPDATE runs SET context_hash=?,engine_version=? WHERE id=?",
                (context_hash, engine_version(self.settings), self.run_id),
            )

    def reserve_count(self, kind, limit):
        column = {"llm": "llm_calls", "tool": "tool_calls", "external": "external_requests"}[kind]
        with self.database.connect(write=True) as connection:
            run = self.active(connection)
            if run[column] >= limit:
                raise AppError("BUDGET_EXCEEDED", "本次调用额度已用尽，请缩小范围后重试", 429)
            connection.execute(
                "UPDATE runs SET " + column + "=" + column + "+1 WHERE id=?", (self.run_id,)
            )
            return {
                "llm": run["llm_calls"] + (kind == "llm"),
                "tool": run["tool_calls"] + (kind == "tool"),
                "external": run["external_requests"] + (kind == "external"),
            }

    def begin(self, key, input_hash, node, kind):
        now = time.time()
        with self.database.connect(write=True) as connection:
            run = self.active(connection)
            row = connection.execute(
                "SELECT * FROM workflow_steps WHERE run_id=? AND node_key=?", (self.run_id, key)
            ).fetchone()
            if row:
                if row["input_hash"] != input_hash:
                    raise AppError("RUN_CONTEXT_CHANGED", "任务资料已变化，请重新发送需求", 409)
                if row["state"] == "succeeded":
                    connection.execute(
                        "UPDATE workflow_steps SET reuse_count=reuse_count+1 WHERE id=?",
                        (row["id"],),
                    )
                    return dict(row), True
                if row["state"] in {"sent", "unknown"} and kind == "model":
                    if row["state"] == "sent" and row["owner_fence"] == self.fence:
                        raise AppError("STEP_BUSY", "此步骤正在处理，请稍后重试", 409)
                    if (
                        not unknown_retry_available(connection, row, self.settings)
                        or run["deadline"] - now
                        < self.settings.agent_recovery_min_remaining_seconds
                    ):
                        raise AppError(
                            "MODEL_RESULT_UNKNOWN", "生成结果尚未确认，已停止本次自动重试", 409
                        )
                if row["owner_fence"] == self.fence and row["state"] == "prepared":
                    raise AppError("STEP_BUSY", "此步骤正在处理，请稍后重试", 409)
                step_id, attempt = row["id"], row["attempt"] + 1
                connection.execute(
                    "UPDATE workflow_steps SET state='prepared',owner_fence=?,attempt="
                    "?,error_code=NULL,"
                    "started_at=?,updated_at=? WHERE id=?",
                    (self.fence, attempt, now, now, step_id),
                )
            else:
                step_id, attempt = str(uuid4()), 1
                connection.execute(
                    "INSERT INTO workflow_steps(id,run_id,node_key,agent,stage,kind,st"
                    "ate,owner_fence,"
                    "input_hash,started_at,updated_at) VALUES (?,?,?,?,?,?,'prepared',?,?,?,?)",
                    (
                        step_id,
                        self.run_id,
                        key,
                        node.agent,
                        node.stage,
                        kind,
                        self.fence,
                        input_hash,
                        now,
                        now,
                    ),
                )
            return {"id": step_id, "attempt": attempt}, False

    def can_retry_model(self, step):
        with self.database.connect(write=True) as connection:
            run = self.active(connection)
            row = connection.execute(
                "SELECT * FROM workflow_steps WHERE id=? AND run_id=? AND attempt=? "
                "AND owner_fence=?",
                (step["id"], self.run_id, step["attempt"], self.fence),
            ).fetchone()
            return bool(
                row
                and row["state"] == "unknown"
                and run["deadline"] - time.time()
                >= self.settings.agent_recovery_min_remaining_seconds
                and unknown_retry_available(connection, row, self.settings)
            )

    def complete_step(self, step, output):
        with self.database.connect(write=True) as connection:
            self.active(connection)
            connection.execute(
                "UPDATE workflow_steps SET state='succeeded',output_json=?,updated_at=?,"
                "duration_ms=(?-started_at)*1000 WHERE id=? AND attempt=? AND owner_fe"
                "nce=? AND state<>'succeeded'",
                (
                    json.dumps(output, ensure_ascii=False),
                    time.time(),
                    time.time(),
                    step["id"],
                    step["attempt"],
                    self.fence,
                ),
            )

    def fail_step(self, step, code, unknown=False):
        with self.database.connect(write=True) as connection:
            # A late old worker cannot change the new attempt, including after cancellation.
            connection.execute(
                "UPDATE workflow_steps SET state=?,error_code=?,updated_at=?,"
                "duration_ms=(?-started_at)*1000 WHERE id=? AND attempt=? AND owner_fe"
                "nce=? AND state<>'succeeded'",
                (
                    "unknown" if unknown else "failed",
                    code,
                    time.time(),
                    time.time(),
                    step["id"],
                    step["attempt"],
                    self.fence,
                ),
            )

    def reserve_model(self, step, estimate, output_limit, *, delivery_tokens=0):
        settings, now = self.settings, time.time()
        tokens = estimate + output_limit
        day, minute = int(now // 86400) * 86400, int(now // 60) * 60
        pricing = {
            "input": settings.model_input_miss_price,
            "hit": settings.model_input_hit_price,
            "output": settings.model_output_price,
            "version": settings.model_price_version,
        }
        cost = price(estimate, output_limit, pricing)
        limits = (
            settings.model_run_token_limit,
            settings.model_user_daily_token_limit,
            settings.model_global_daily_token_limit,
            settings.model_tokens_per_minute,
        )
        with self.database.connect(write=True, timeout=1) as connection:
            self.active(connection)
            lock_resource(connection, "gomate-model-admission")
            current = connection.execute(
                "SELECT * FROM workflow_steps WHERE id=? AND run_id=? AND attempt=? "
                "AND owner_fence=? AND state='prepared'",
                (step["id"], self.run_id, step["attempt"], self.fence),
            ).fetchone()
            if current is None:
                raise AppError("CANCELLED", "此步骤已被新的执行替代", 409)
            if (
                dispatched_attempts(connection, step["id"], self.run_id)
                >= 1 + settings.model_unknown_max_retries
            ):
                raise AppError("MODEL_RESULT_UNKNOWN", "生成结果尚未确认，已达到自动重试上限", 409)
            circuit.check(connection, settings)
            active = connection.execute(
                "SELECT COUNT(*) FROM model_calls WHERE state IN ('reserved','sent','unknown') A"
                "ND lease_until>?",
                (now,),
            ).fetchone()[0]
            if active >= settings.model_global_concurrency:
                raise AppError("MODEL_CAPACITY", "当前生成请求较多，请稍后重试", 503, retry_after=2)
            keys = account_keys(self.auth.user_id, self.run_id)
            for index, (key, limit) in enumerate(zip(keys, limits, strict=True)):
                window = 0 if index == 0 else minute if index == 3 else day
                row = connection.execute(
                    "SELECT * FROM model_accounts WHERE account_key=? AND window_start=?",
                    (key, window),
                ).fetchone()
                used = row["tokens"] if row else 0
                if used + tokens > limit:
                    raise AppError(
                        "TOKEN_BUDGET_EXCEEDED", "本次或当日生成额度不足，请缩小范围后重试", 429
                    )
                if index == 0 and used + tokens + delivery_tokens > limit:
                    raise AppError("DELIVERY_RESERVE", "已为结果交付保留额度，停止可选增强", 429)
                if index == 3 and row and row["requests"] >= settings.model_requests_per_minute:
                    raise AppError(
                        "MODEL_RATE_LIMITED",
                        "当前生成请求较多，请稍后重试",
                        429,
                        retry_after=max(1, math.ceil(minute + 60 - now)),
                    )
                cost_limit = (
                    settings.model_user_daily_cost_limit
                    if index == 1
                    else settings.model_global_daily_cost_limit
                    if index == 2
                    else 0
                )
                if cost_limit and (cost is None or (row["cost"] if row else 0) + cost > cost_limit):
                    raise AppError("COST_BUDGET_EXCEEDED", "当日生成额度不足，请稍后再试", 429)
            for index, key in enumerate(keys):
                window = 0 if index == 0 else minute if index == 3 else day
                connection.execute(
                    "INSERT INTO model_accounts(account_key,window_start,tokens,cost,requests) "
                    "VALUES (?,?,?,?,1) ON CONFLICT(account_key,window_start) DO UPDATE SET "
                    "tokens=model_accounts.tokens+excluded.tokens,cost=model_accounts."
                    "cost+excluded.cost,"
                    "requests=model_accounts.requests+1",
                    (key, window, tokens, cost or 0),
                )
            call_id = str(uuid4())
            connection.execute(
                "INSERT INTO model_calls(id,run_id,user_id,step_id,model,state,reserve"
                "d_tokens,reserved_cost,"
                "pricing_json,day_start,minute_start,lease_until,created_at,updated_at) "
                "VALUES (?,?,?,?,?,'reserved',?,?,?,?,?,?,?,?)",
                (
                    call_id,
                    self.run_id,
                    self.auth.user_id,
                    step["id"],
                    settings.deepseek_model,
                    tokens,
                    cost,
                    json.dumps(pricing),
                    day,
                    minute,
                    min(
                        now + settings.llm_timeout_seconds + 10,
                        self.active(connection)["deadline"] + 10,
                    ),
                    now,
                    now,
                ),
            )
        return call_id

    def sent(self, call_id, step):
        with self.database.connect(write=True) as connection:
            self.active(connection)
            connection.execute(
                "UPDATE model_calls SET state='sent',updated_at=? WHERE id=? AND state='reserved'",
                (time.time(), call_id),
            )
            connection.execute(
                "UPDATE workflow_steps SET state='sent',updated_at=? WHERE id=? AND at"
                "tempt=? AND owner_fence=?",
                (time.time(), step["id"], step["attempt"], self.fence),
            )

    @staticmethod
    def settle_in(connection, call, usage=None, release=False):
        if call["state"] in {"settled", "released"}:
            return False
        tokens = (
            usage["prompt_tokens"] + usage["completion_tokens"]
            if usage
            else 0
            if release
            else call["reserved_tokens"]
        )
        cost = (
            price(
                usage["prompt_tokens"],
                usage["completion_tokens"],
                json.loads(call["pricing_json"]),
                usage["cache_hit_tokens"],
            )
            if usage
            else 0
            if release and call["reserved_cost"] is not None
            else call["reserved_cost"]
        )
        delta, cost_delta = (
            tokens - call["reserved_tokens"],
            (cost or 0) - (call["reserved_cost"] or 0),
        )
        for index, key in enumerate(account_keys(call["user_id"], call["run_id"] or "deleted")):
            if index == 0 and call["run_id"] is None:
                continue
            window = 0 if index == 0 else call["minute_start"] if index == 3 else call["day_start"]
            connection.execute(
                "UPDATE model_accounts SET tokens=tokens+?,cost=cost+? WHERE account_k"
                "ey=? AND window_start=?",
                (delta, cost_delta, key, window),
            )
        state = "settled" if usage else "released" if release else "unknown"
        connection.execute(
            "UPDATE model_calls SET state=?,input_tokens=?,output_tokens=?,cache_hit_tokens=?,"
            "cache_miss_tokens=?,reasoning_tokens=?,actual_cost=?,lease_until=0,update"
            "d_at=? WHERE id=?",
            (
                state,
                usage["prompt_tokens"] if usage else None,
                usage["completion_tokens"] if usage else None,
                usage["cache_hit_tokens"] if usage else None,
                usage["cache_miss_tokens"] if usage else None,
                usage["reasoning_tokens"] if usage else None,
                cost if usage else None,
                time.time(),
                call["id"],
            ),
        )
        return tokens > call["reserved_tokens"] or cost_delta > 0

    def settle(self, call_id, usage=None, release=False, error_code=None):
        with self.database.connect(write=True) as connection:
            # Accounting must settle even after cancellation/deletion; checkpoint write-back cannot.
            connection.execute(
                for_update(connection, "SELECT id FROM runs WHERE id=?"), (self.run_id,)
            ).fetchone()
            lock_resource(connection, "gomate-model-admission")
            call = connection.execute("SELECT * FROM model_calls WHERE id=?", (call_id,)).fetchone()
            overrun = self.settle_in(connection, call, usage, release) if call else False
            if call and error_code and not call["error_code"]:
                connection.execute(
                    "UPDATE model_calls SET error_code=? WHERE id=?", (error_code, call_id)
                )
                circuit.failure(connection, self.settings, error_code)
            return overrun

    def finish_model(self, call_id, step, usage, output):
        with self.database.connect(write=True) as connection:
            connection.execute(
                for_update(connection, "SELECT id FROM runs WHERE id=?"), (self.run_id,)
            ).fetchone()
            lock_resource(connection, "gomate-model-admission")
            call = connection.execute("SELECT * FROM model_calls WHERE id=?", (call_id,)).fetchone()
            overrun = self.settle_in(connection, call, usage) if call else False
            circuit.success(connection, self.settings)
            active = self.runs._active(connection, self.run_id, self.fence, lock=False) is not None
            if active:
                updated = connection.execute(
                    "UPDATE workflow_steps SET state='succeeded',output_json=?,updated_at=?,"
                    "duration_ms=(?-started_at)*1000 WHERE id=? AND attempt=? AND owner_fence=?",
                    (
                        json.dumps(output, ensure_ascii=False),
                        time.time(),
                        time.time(),
                        step["id"],
                        step["attempt"],
                        self.fence,
                    ),
                ).rowcount
                active = updated == 1
        if not active:
            raise AppError("CANCELLED", "任务已取消或过期", 409)
        if overrun:
            raise AppError("MODEL_USAGE_OVERRUN", "本次生成用量异常，请稍后重试", 503)


def execution_summary(database, auth, run_id):
    run = RunRepository(database, auth).get(run_id)
    with database.connect() as connection:
        steps = [
            dict(row)
            for row in connection.execute(
                "SELECT id,agent,stage,kind,state,attempt,error_code,duration_ms,reuse"
                "_count FROM workflow_steps WHERE run_id=? ORDER BY started_at,id",
                (run_id,),
            )
        ]
        calls = [
            dict(row)
            for row in connection.execute(
                "SELECT id,step_id,model,state,error_code,reserved_tokens,input_tokens,output_tok"
                "ens,cache_hit_tokens,"
                "cache_miss_tokens,reasoning_tokens,reserved_cost,actual_cost,pricing_"
                "json FROM model_calls WHERE run_id=? AND user_id=? ORDER BY created_a"
                "t,id",
                (run_id, auth.user_id),
            )
        ]
    for call in calls:
        call["price_version"] = json.loads(call.pop("pricing_json"))["version"]
    return {
        "run_id": run_id,
        "trace_id": run["trace_id"] or run_id,
        "engine_version": run["engine_version"],
        "recovery_count": run["recovery_count"],
        "steps": steps,
        "model_calls": calls,
    }
