"""Operator-only accounting settlement from verified provider evidence; dry-run by default."""

import argparse
import hashlib
import json
import re
import sys
import time

from app.core.errors import AppError
from app.db.postgres import for_update, lock_resource
from app.runtime.context import validated_usage
from app.runtime.repository import RuntimeRepository, price


def reconcile(database, call_id, usage, evidence, actor, *, apply=False):
    usage = validated_usage(usage)
    if usage is None or not evidence.strip() or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", actor):
        raise AppError("RECONCILIATION_INVALID", "对账参数不完整", 422)
    evidence_hash = hashlib.sha256(evidence.encode()).hexdigest()
    with database.connect() as connection:
        row = connection.execute("SELECT run_id FROM model_calls WHERE id=?", (call_id,)).fetchone()
        if row is None:
            raise AppError("NOT_FOUND", "记录不存在", 404)
        run_id = row[0]
    with database.connect(write=apply) as connection:
        if apply:
            if run_id:
                connection.execute(
                    for_update(connection, "SELECT id FROM runs WHERE id=?"), (run_id,)
                ).fetchone()
            lock_resource(connection, "gomate-model-admission")
        call = connection.execute("SELECT * FROM model_calls WHERE id=?", (call_id,)).fetchone()
        previous = connection.execute(
            "SELECT usage_json,evidence_sha256 FROM model_reconciliations WHERE call_id=?",
            (call_id,),
        ).fetchone()
        serialized = json.dumps(usage, sort_keys=True)
        if previous:
            if previous[0] != serialized or previous[1] != evidence_hash:
                raise AppError("RECONCILIATION_CONFLICT", "该记录已有不同的对账结果", 409)
            return {"status": "already_settled", "call_id": call_id}
        if call["state"] != "unknown" or call["lease_until"] > time.time():
            raise AppError("RECONCILIATION_CONFLICT", "该记录尚不可对账", 409)
        cost = price(
            usage["prompt_tokens"],
            usage["completion_tokens"],
            json.loads(call["pricing_json"]),
            usage["cache_hit_tokens"],
        )
        if apply:
            RuntimeRepository.settle_in(connection, call, usage)
            connection.execute(
                "INSERT INTO model_reconciliations(call_id,evidence_sha256,recorded_by"
                ",usage_json,created_at) VALUES (?,?,?,?,?)",
                (call_id, evidence_hash, actor, serialized, time.time()),
            )
        return {
            "status": "settled" if apply else "dry_run",
            "call_id": call_id,
            "reported_tokens": usage["prompt_tokens"] + usage["completion_tokens"],
            "estimated_cost_micro_usd": cost,
        }


def main():
    from app.core.config import Settings
    from app.db.database import Database

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--call-id", required=True)
    parser.add_argument("--input-tokens", required=True, type=int)
    parser.add_argument("--output-tokens", required=True, type=int)
    parser.add_argument("--cache-hit-tokens", type=int, default=0)
    parser.add_argument("--evidence-ref", required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--apply", action="store_true")
    options = parser.parse_args()
    database = Database.from_settings(Settings())
    try:
        print(
            json.dumps(
                reconcile(
                    database,
                    options.call_id,
                    {
                        "prompt_tokens": options.input_tokens,
                        "completion_tokens": options.output_tokens,
                        "prompt_cache_hit_tokens": options.cache_hit_tokens,
                    },
                    options.evidence_ref,
                    options.actor,
                    apply=options.apply,
                )
            )
        )
        return 0
    except Exception as exc:
        print(
            json.dumps(
                {"error": exc.code if isinstance(exc, AppError) else "RECONCILIATION_FAILED"}
            ),
            file=sys.stderr,
        )
        return 1
    finally:
        database.close()


if __name__ == "__main__":
    raise SystemExit(main())
