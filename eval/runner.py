"""Run public cases against an isolated app; mock and live evidence stay separate."""

import argparse
import hashlib
import json
import subprocess
import tempfile
import time
from collections import Counter
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient
from pydantic import SecretStr

import app as app_package
from app.core.config import Settings
from app.main import create_app
from app.observability.errors import classify_error
from app.observability.repository import distribution
from eval.contracts import Case
from eval.database import evaluation_database
from eval.fixtures import FIXTURE_VERSION, FixtureProviders
from eval.scorers import score_turn

ROOT = Path(__file__).resolve().parents[1]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_cases(split):
    manifest = json.loads((ROOT / "eval/datasets/manifest.json").read_text(encoding="utf-8"))
    path = ROOT / "eval/datasets" / (split + ".jsonl")
    if digest(path) != manifest["datasets"][split]["sha256"]:
        raise ValueError("Dataset changed: create a reviewed dataset version and manifest first")
    cases = [
        Case.model_validate_json(row)
        for row in path.read_text(encoding="utf-8").splitlines()
        if row
    ]
    if len(cases) != manifest["datasets"][split]["cases"] or len(
        {case.id for case in cases}
    ) != len(cases):
        raise ValueError("Dataset count or identifiers do not match its manifest")
    if any(len(case.fixture) != len(case.turns) for case in cases):
        raise ValueError("Every turn needs its own mock stimulus")
    return cases, manifest["version"], digest(path)


def code_identity():
    checksum = hashlib.sha256()
    app_root = Path(app_package.__file__).parent
    sources = [
        ("app/" + path.relative_to(app_root).as_posix(), path)
        for pattern in ("*.py", "*.sql")
        for path in app_root.rglob(pattern)
    ]
    sources += [("eval/" + path.name, path) for path in ROOT.joinpath("eval").glob("*.py")]
    for name, path in sorted(sources):
        checksum.update(name.encode())
        checksum.update(path.read_bytes())
    try:
        commit = subprocess.check_output(
            [
                "git",
                "-c",
                f"safe.directory={ROOT.as_posix()}",
                "-C",
                str(ROOT),
                "rev-parse",
                "HEAD",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        commit = None
    return {"git_commit": commit, "source_sha256": checksum.hexdigest()}


def run_cases(cases, *, mode, settings=None, backend="sqlite"):
    if mode not in {"mock", "live"}:
        raise ValueError("Unknown evaluation mode")
    results = []
    fixture = FixtureProviders()
    with (
        tempfile.TemporaryDirectory(prefix="gomate-evaluation-") as directory,
        ExitStack() as stack,
    ):
        config = settings or (Settings(_env_file=None) if mode == "mock" else Settings())
        config = config.model_copy(
            update={
                "database_url": SecretStr(""),
                "database_path": Path(directory) / "evaluation.db",
                "task_execution_mode": "inline",
                "run_requests_per_user": 10000,
                "model_requests_per_minute": 10000,
                "model_tokens_per_minute": 10000000,
                "run_requests_per_ip": 20000,
                "knowledge_requests_per_user": 1000,
            }
        )
        if mode == "mock":
            config.rag_mode = "lexical"
            config.rag_api_key = ""
            config.model_circuit_enabled = False
            config.deepseek_api_key = config.amap_web_service_key = "evaluation-fake-key"
            config.tavily_api_key = ""
            config.amap_min_interval_seconds = 0
        elif not config.deepseek_api_key.get_secret_value():
            raise ValueError("Live evaluation requires DEEPSEEK_API_KEY")
        config = stack.enter_context(evaluation_database(config, backend))
        app = create_app(config)
        if mode == "mock":
            fixture.install(app, config)
        with TestClient(app) as client:
            credentials = {"username": "evaluation_public", "password": "temporary-evaluation-only"}
            assert client.post("/api/v1/auth/register", json=credentials).status_code == 201
            token = client.post("/api/v1/auth/login", json=credentials).json()["access_token"]
            headers = {"Authorization": "Bearer " + token}
            for case in cases:
                if mode == "live" and not case.live:
                    results.append(
                        {
                            "id": case.id,
                            "category": case.category,
                            "status": "skipped",
                            "reason": "requires_mock_fault_injection",
                            "turns": [],
                        }
                    )
                    continue
                config.default_city = case.city
                session = client.post("/api/v1/conversations", json={}, headers=headers).json()[
                    "id"
                ]
                path = f"/api/v1/conversations/{session}/messages"
                previous_ids, turns = set(), []
                try:
                    if case.knowledge:
                        response = client.post(
                            "/api/v1/knowledge/documents",
                            headers=headers,
                            json={
                                "session_id": session,
                                "scope": "session",
                                "title": "公开评测说明",
                                "source_ref": "evaluation-public.txt",
                                "content": case.knowledge,
                            },
                        )
                        assert response.status_code == 201
                    for index, turn in enumerate(case.turns):
                        fixture.activate(case, index)
                        started = time.monotonic()
                        accepted = client.post(
                            path,
                            headers=headers,
                            json={
                                "content": turn.text,
                                "client_message_id": f"evaluation-{index}",
                            },
                        )
                        if accepted.status_code != 202:
                            turns.append(
                                {
                                    "passed": False,
                                    "checks": {"accepted": False},
                                    "error_category": "evaluation_transport",
                                    "status": "rejected",
                                }
                            )
                            break
                        run_id = accepted.json()["id"]
                        run = client.get("/api/v1/runs/" + run_id, headers=headers).json()
                        diagnostics = client.get(
                            f"/api/v1/runs/{run_id}/diagnostics", headers=headers
                        ).json()
                        messages = client.get(path, headers=headers, params={"limit": 100}).json()
                        message = messages[-1] if messages[-1]["role"] == "assistant" else None
                        checks = score_turn(turn, run, message, diagnostics, previous_ids)
                        result = (message or {}).get("map_result") or {}
                        previous_ids.update(row["poi_id"] for row in result.get("places", []))
                        turns.append(
                            {
                                "passed": all(checks.values()),
                                "checks": checks,
                                "status": run["status"],
                                "outcome": diagnostics.get("business_outcome"),
                                "error_code": run.get("error_code"),
                                "error_category": run.get("error_category"),
                                "latency_ms": (time.monotonic() - started) * 1000,
                                "timings": diagnostics["timings"],
                                "llm_calls": run["llm_calls"],
                                "external_requests": run["external_requests"],
                                "place_count": len(result.get("places", [])),
                                "provider_operations": [
                                    {
                                        key: row[key]
                                        for key in (
                                            "provider",
                                            "operation",
                                            "status",
                                            "error_code",
                                            "duration_ms",
                                            "input_tokens",
                                            "output_tokens",
                                        )
                                    }
                                    for row in diagnostics["provider_operations"]
                                ],
                            }
                        )
                    results.append(
                        {
                            "id": case.id,
                            "category": case.category,
                            "status": "passed"
                            if len(turns) == len(case.turns) and all(t["passed"] for t in turns)
                            else "failed",
                            "turns": turns,
                        }
                    )
                finally:
                    client.delete("/api/v1/conversations/" + session, headers=headers)
    return results


def summarize(results):
    attempted = [row for row in results if row["status"] != "skipped"]
    passed = sum(row["status"] == "passed" for row in attempted)
    turns = [turn for row in attempted for turn in row["turns"]]
    errors = Counter(turn["error_category"] for turn in turns if turn.get("error_category"))
    categories = {}
    provider_errors = Counter(
        classify_error(call["error_code"]).category
        for turn in turns
        for call in turn.get("provider_operations", [])
        if call["error_code"]
    )
    for category in sorted({row["category"] for row in attempted}):
        group = [row for row in attempted if row["category"] == category]
        categories[category] = {
            "cases": len(group),
            "passed": sum(row["status"] == "passed" for row in group),
        }
    return {
        "attempted": len(attempted),
        "passed": passed,
        "skipped": len(results) - len(attempted),
        "pass_rate": passed / len(attempted) if attempted else None,
        "latency": distribution([turn.get("latency_ms") for turn in turns]),
        "llm_calls": sum(turn.get("llm_calls", 0) for turn in turns),
        "external_requests": sum(turn.get("external_requests", 0) for turn in turns),
        "error_categories": dict(errors),
        "provider_error_categories": dict(provider_errors),
        "business_outcomes": dict(
            Counter(turn.get("outcome") for turn in turns if turn.get("outcome"))
        ),
        "categories": categories,
    }


def write_reports(report, output):
    output.mkdir(parents=True, exist_ok=True)
    (output / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    summary = report["summary"]
    label = "模拟契约检查" if report["mode"] == "mock" else "真实供应商客观约束检查"
    lines = [
        f"# GoMate {label}",
        "",
        f"数据集：{report['dataset_version']} / {report['split']}",
        f"数据 SHA256：`{report['dataset_sha256']}`",
        f"代码 SHA256：`{report['source_sha256']}`",
        "",
        f"通过 {summary['passed']}/{summary['attempted']}；跳过 {summary['skipped']}。",
        "",
        "模拟结果不代表模型推荐质量；真实结果也只覆盖列出的客观检查，不代表满意度或并发容量。",
        f"逐轮 API 检查耗时：P50={summary['latency']['p50_ms']} ms，"
        f"P95={summary['latency']['p95_ms']} ms；临时数据库使用 inline 模式。",
        f"模型调用 {summary['llm_calls']} 次；外部请求预算计数 {summary['external_requests']} 次。",
        f"业务结果：`{json.dumps(summary['business_outcomes'], ensure_ascii=False)}`",
        f"任务错误分类：`{json.dumps(summary['error_categories'], ensure_ascii=False)}`",
        "供应商操作错误分类："
        f"`{json.dumps(summary['provider_error_categories'], ensure_ascii=False)}`",
        "",
        "| 场景 | 结果 | 未通过检查 |",
        "| --- | --- | --- |",
    ]
    for row in report["results"]:
        failed = [name for turn in row["turns"] for name, ok in turn["checks"].items() if not ok]
        lines.append(f"| {row['id']} | {row['status']} | {', '.join(failed)} |")
    (output / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("mock", "live"), default="mock")
    parser.add_argument("--split", choices=("dev", "test"), default="dev")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--case-id", action="append", default=[])
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--database", choices=("sqlite", "postgresql"), default="sqlite")
    parser.add_argument("--min-pass-rate", type=float, default=1.0)
    options = parser.parse_args()
    if options.limit is not None and options.limit < 1 or not 0 <= options.min_pass_rate <= 1:
        parser.error("limit must be positive and min-pass-rate must be between 0 and 1")
    cases, version, checksum = load_cases(options.split)
    if options.case_id:
        cases = [case for case in cases if case.id in options.case_id]
        if {case.id for case in cases} != set(options.case_id):
            parser.error("Unknown case ID for this split")
    if options.limit:
        cases = cases[: options.limit]
    if not cases:
        parser.error("No evaluation cases selected")
    settings = Settings(_env_file=None) if options.mode == "mock" else Settings()
    report = {
        "database": options.database,
        "mode": options.mode,
        "split": options.split,
        "dataset_version": version,
        "dataset_sha256": checksum,
        "fixture_version": FIXTURE_VERSION if options.mode == "mock" else None,
        "model": settings.deepseek_model if options.mode == "live" else "scripted-fixture",
        "created_at": datetime.now(UTC).isoformat(),
        **code_identity(),
    }
    report["results"] = run_cases(
        cases, mode=options.mode, settings=settings, backend=options.database
    )
    report["summary"] = summarize(report["results"])
    output = options.output_dir or ROOT / "eval/reports" / datetime.now(UTC).strftime(
        "%Y%m%dT%H%M%S%fZ"
    )
    write_reports(report, output)
    print(
        json.dumps(
            {"mode": options.mode, "summary": report["summary"], "report": str(output)},
            ensure_ascii=False,
        )
    )
    rate = report["summary"]["pass_rate"]
    return 0 if rate is not None and rate >= options.min_pass_rate else 1


if __name__ == "__main__":
    raise SystemExit(main())
