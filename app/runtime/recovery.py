import time

from app.db.postgres import for_update, lock_resource
from app.db.repositories import now_iso
from app.runtime.context import engine_version
from app.runtime.repository import RuntimeRepository
from app.runtime.retry import unknown_retry_available


def recover_interrupted(connection, settings):
    if not settings or not settings.agent_runtime_enabled or not settings.agent_max_recoveries:
        return
    now = time.time()
    rows = connection.execute(
        for_update(
            connection,
            "SELECT r.* FROM runs r WHERE r.status='interrupted' "
            "AND r.error_code IN ('WORKER_LOST','SERVICE_RESTARTED') "
            "AND r.context_hash IS NOT NULL AND r.engine_version=? AND r.recovery_count<? "
            "AND r.deadline>? ORDER BY r.updated_at LIMIT 20",
            of="r",
            skip_locked=True,
        ),
        (
            engine_version(settings),
            settings.agent_max_recoveries,
            now + settings.agent_recovery_min_remaining_seconds,
        ),
    ).fetchall()
    for run in rows:
        global_active = connection.execute(
            "SELECT COUNT(*) FROM runs WHERE status IN ('queued','running') AND deadline>?", (now,)
        ).fetchone()[0]
        user_active = connection.execute(
            "SELECT COUNT(*) FROM runs WHERE user_id=? AND status IN ('queued','runnin"
            "g') AND deadline>?",
            (run["user_id"], now),
        ).fetchone()[0]
        if (
            global_active >= settings.global_max_active_runs
            or user_active >= settings.max_active_runs_per_user
        ):
            continue
        lease = connection.execute(
            for_update(connection, "SELECT * FROM session_leases WHERE user_id=? AND session_id=?"),
            (run["user_id"], run["session_id"]),
        ).fetchone()
        if not lease or lease["run_id"] != run["id"]:
            continue
        lock_resource(connection, "gomate-model-admission")
        # Preserve both the original allocation and its in-flight lease. A replacement
        # must obtain its own admission; the old request may still be running upstream.
        connection.execute(
            "UPDATE workflow_steps SET state='unknown' WHERE run_id=? "
            "AND kind='model' AND state='sent'",
            (run["id"],),
        )
        connection.execute(
            "UPDATE model_calls SET state='unknown',updated_at=? WHERE run_id=? AND state='sent'",
            (now, run["id"]),
        )
        steps = connection.execute(
            "SELECT * FROM workflow_steps WHERE run_id=?", (run["id"],)
        ).fetchall()
        if any(
            step["kind"] == "model"
            and step["state"] == "unknown"
            and not unknown_retry_available(connection, step, settings)
            for step in steps
        ):
            connection.execute(
                "UPDATE runs SET error_code='MODEL_RESULT_UNKNOWN',error_message=? WHERE id=?",
                ("生成结果尚未确认，已停止本次自动重试", run["id"]),
            )
            continue
        for call in connection.execute(
            "SELECT * FROM model_calls WHERE run_id=? AND state='reserved'", (run["id"],)
        ).fetchall():
            RuntimeRepository.settle_in(connection, call, release=True)
        fence = lease["fencing_token"] + 1
        connection.execute(
            "UPDATE workflow_steps SET state='failed',owner_fence=?,error_code='RECOVERY_PENDING' "
            "WHERE run_id=? AND state='prepared'",
            (fence, run["id"]),
        )
        connection.execute(
            "UPDATE runs SET status='queued',error_code=NULL,error_message=NULL,"
            "recovery_count=recovery_count+1,updated_at=? WHERE id=?",
            (now_iso(), run["id"]),
        )
        connection.execute(
            "UPDATE session_leases SET fencing_token=?,expires_at=? "
            "WHERE user_id=? AND session_id=? AND run_id=?",
            (fence, run["deadline"], run["user_id"], run["session_id"], run["id"]),
        )
        connection.execute(
            "UPDATE run_jobs SET worker_id=NULL,heartbeat_at=NULL,published_at=NULL,"
            "publish_owner=NULL,publish_until=0 WHERE run_id=?",
            (run["id"],),
        )
