# 评测、错误分类与基础指标

评测用于检查场景约束，观测用于记录任务结果与供应商操作。本文说明数据口径、错误分类及诊断接口。

## 评测

完整命令见 [评测目录](../eval/README.md)。120 条公开场景按 80 条开发集、40 条冻结测试集划分，数据集有版本、SHA256 和计数校验。

- `mock`：独立脚本模拟 DeepSeek、高德与 Tavily，临时数据库；验证程序契约，不衡量模型质量。
- `live`：真实供应商、临时数据库；会产生 API 调用及费用。按指定样例检查实际结果，故障注入样例跳过。
- 报告：场景通过/失败/跳过、未满足的约束、业务结果、错误归类、逐轮耗时、调用次数与适配器观测。JSON 和 Markdown 分开保存，不记录完整对话、密钥或原始供应商响应。
- 评分覆盖返回状态、业务结果、地点数量、去重、来源 ID、追加地点、RAG 引用、结构化行程与时间窗口。它不衡量安静程度、店铺品质、营业准确性或用户满意度；这些需要进一步标注和人工/模型评分。
- CI 不使用真实密钥，执行自动化测试及模拟评测；PostgreSQL 作业同时运行开发集和冻结集。真实结果单独注明模型、样例数和时间。

## 错误与业务结果

HTTP 错误增加 `category` / `origin`；Run 输出增加 `error_category` / `error_origin`，原错误码与用户文案不变。分类只依据服务端错误码，不匹配用户或供应商的自由文本。

| 示例 | 分类 | 来源 |
| --- | --- | --- |
| `MAP_AUTH_FAILED` | provider_auth | provider |
| `PROVIDER_RATE_LIMITED` | provider_capacity | provider |
| `MAP_UNAVAILABLE` | provider_unavailable | provider |
| `LLM_TIMEOUT` | provider_timeout | provider |
| `INVALID_AGENT_OUTPUT` | model_output | model |
| `ROUTE_NOT_FOUND` | business_constraint | business |
| `RUN_TIMEOUT` | timeout | application |
| `INVALID_CREDENTIALS` | authentication | client |

`succeeded` 表示程序处理完成，业务结果另存为 `answer`、`recommendation`、`itinerary`、`clarification`、`no_results`、`revision_limit`。所以“未找到合适地点”不会被混为供应商故障，也不会被统计为成功推荐。故障后的任务结果维持原失败状态，业务结果为空。

## 查看自己的指标

两个接口都要求登录，继续按用户归属校验；不能查看其他用户的 Run 或全局统计。

- `GET /api/v1/observability/summary?minutes=1440`：最近窗口内自己的状态、业务结果、任务/供应商错误、耗时分布、调用及已观测 Token。
- `GET /api/v1/runs/{run_id}/diagnostics`：指定 Run 的排队/执行/总耗时、业务结果、返工事件数量与供应商操作记录。

例如保持登录后，在本站浏览器控制台读取：

```javascript
fetch('/api/v1/observability/summary', { credentials: 'same-origin' })
  .then(response => response.json()).then(console.log);
```

接口窗口范围 1 分钟至 7 天。状态及错误计数统计整个窗口；耗时和 Token 最多取最新 10000 条样本，并返回 `sampling` 是否截断。P50/P95 使用 nearest-rank。字段为 `null` 表示没有可用测量，不代表耗时/费用为零。

供应商观测记录固定的 provider/operation、状态、错误码、耗时和可用 Token，不记录关键词、URL、提示词、回答、用户身份或密钥。诊断接口的 Run ID/操作 ID 只返回给归属用户，Prometheus 不使用这些 ID 作为标签。

`provider_operations` 是适配器操作数，可能在配置或预算检查时失败，与实际 HTTP 请求或计费次数不同。适配器耗时包含本地限速等待及结果校验。Token 仅记录响应中实际提供的非负整数；缺失时保留未知。这些观测用于诊断。预算预留、价格快照、费用估算与未知用量对账由独立的 [运行时账本](AGENT_RUNTIME.md) 处理。

观测写入为 best effort：失败时保留不含私密数据的固定警告，不能覆盖正常业务结果。进程崩溃时正在进行的操作可能没有观测；统计不应被用作计费账本。删除会话会级联删除其观测，重启 API/Worker 不清除已保存记录。

## 内部 Prometheus 文本

可选 `OBSERVABILITY_TOKEN` 只供运维。留空时 `/internal/metrics` 返回 404；启用后要求 `Authorization: Bearer <token>`。普通登录 Token 无权读取全局指标，前端 Nginx 显式阻止 `/internal/`，无需公开后端端口。

填写 `.env` 并重新创建后端后，可在 Docker 内检查，密钥不输出到控制台：

```powershell
@'
import os, urllib.request
request = urllib.request.Request('http://127.0.0.1:8000/internal/metrics', headers={
    'Authorization': 'Bearer ' + os.environ['OBSERVABILITY_TOKEN']
})
print(urllib.request.urlopen(request).read().decode())
'@ | docker compose exec -T backend python -
```

Prometheus 可在同一私有网络抓取 `http://backend:8000/internal/metrics`，凭证通过运维配置注入。指标是最近 24 小时、当前仍保留记录的 **gauge 窗口快照**，不是单调递增的生命周期 counter，不应对它套用 counter 的 `rate()`。

| 指标 | 含义 |
| --- | --- |
| `gomate_runs` | 窗口内各任务状态数量 |
| `gomate_business_outcomes` | 各业务结果数量 |
| `gomate_errors` | 任务终态错误分类 |
| `gomate_provider_operations` | 供应商适配器操作数量 |
| `gomate_provider_errors` | 包含已处理可选故障的供应商操作错误 |
| `gomate_run_latency_seconds` | 排队、执行、总耗时 P50/P95 |
| `gomate_provider_latency_seconds` | 按供应商区分的操作耗时 P50/P95 |
| `gomate_observation_sample_truncated` | 耗时/Token 样本是否截断 |

## 升级与边界

迁移 `0005_observability` 给 Run 增加开始时间、业务结果，并创建供应商观测表。历史消息与任务保留；旧任务没有记录的开始时间或业务结果不补造。重复执行迁移无副作用。

`ChatService` 为独立 Worker 创建 Run 上下文，观测写入共享数据库。阶段检查点、共享模型额度与恢复记录见 [运行时说明](AGENT_RUNTIME.md)。完整跨服务 Trace 尚未部署，并发性能需在部署环境中专项压测。
