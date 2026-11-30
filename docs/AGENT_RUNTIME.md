# 多 Agent 执行与恢复

Supervisor 保留规划、分派、审查、定向返工的职责。新增 `app/runtime` 作为所有模型角色和地图/网页工具的共同执行入口，使用现有 PostgreSQL、Outbox 和 RabbitMQ，不引入新的编排服务。

```mermaid
flowchart TD
    MQ[RabbitMQ / Run] --> S[Supervisor 规划]
    S --> A[地点研究 Agent]
    A --> G[共享执行网关]
    G --> DB[(检查点 / 预算 / 用量)]
    A --> R[Supervisor 审查]
    R -->|定向修改| A
    R --> P[行程 Agent]
    P --> V[路线与时间约束校验]
    V --> R
    P -->|候选不足：结构化 research| S
    R -->|通过| OUT[保存结果]
```

## 恢复语义

- 模型和只读工具按 Run、角色、阶段和输入摘要持久化。成功结果只在同一 Run 内复用；复用前仍校验用户权限、任务状态与 fencing token。
- Worker 失联后，维护器重新入队符合条件的任务：工作流版本一致、原截止时间尚有余量、未被新任务取代、恢复次数及准入容量允许。默认最多恢复两次，截止时间和已消耗预算不重置。
- 从入口重放控制流程，成功节点读取检查点；不是恢复 Python 调用栈。所有模型角色统一通过 `ModelGateway`，DeepSeek 在发送 HTTP 前提交 `sent` 标记。
- 已发送但结果未落库的模型请求进入 `MODEL_RESULT_UNKNOWN`，不自动重发。其保守额度继续占用；已保存输出但缺少 usage 时，输出可复用，用量仍需对账。这里不承诺外部调用 exactly-once。
- 只读地图/网页操作在结果保存前崩溃时可以重试，可能额外消耗供应商额度；当前未接入支付、下单等有副作用工具。
- 取消、超时、语义失败、代码/依赖版本或上下文变化均不能绕过保护继续恢复。版本由 `AGENT_ENGINE_VERSION`、应用源码、Python 和关键依赖共同生成。部署时协调更新 API 与 Worker，避免混合版本。
- 检查点包含模型输出与检索结果，属于私有会话数据，随 Run 删除。计费账本保留用户 ID 和用量元数据，删除会话不会返还已消耗额度；长期留存/归档仍需部署方制定策略。

## 跨进程预算与供应商保护

生产 PostgreSQL 使用事务与共享锁进行模型准入；SQLite 保留单机开发支持。数据库事务不覆盖网络等待。默认值均可在 `.env` 配置，修改后重新创建 backend 和 worker。

| 配置 | 默认值 | 含义 |
| --- | --- | --- |
| `AGENT_RUNTIME_ENABLED` | `true` | 为新任务启用持久执行；执行中的任务不能通过关闭开关绕过预算 |
| `AGENT_MAX_RECOVERIES` | `2` | 自动恢复次数上限 |
| `AGENT_RECOVERY_MIN_REMAINING_SECONDS` | `15` | 恢复所需剩余时间 |
| `AGENT_MAX_RESEARCH_ROUNDS` | `1` | 行程阶段返回研究阶段的次数上限 |
| `MODEL_GLOBAL_CONCURRENCY` | `4` | 所有 API/Worker 共用的模型在途租约数 |
| `MODEL_ADMISSION_WAIT_SECONDS` | `5` | 容量或分钟限流下的最长准入等待，不发出付费请求 |
| `MODEL_REQUESTS_PER_MINUTE` | `120` | 共享固定分钟窗口请求额度 |
| `MODEL_TOKENS_PER_MINUTE` | `1000000` | 共享固定分钟窗口 Token 分配额度 |
| `MODEL_RUN_TOKEN_LIMIT` | `150000` | 一个 Run 的累计 Token 额度 |
| `MODEL_USER_DAILY_TOKEN_LIMIT` | `2000000` | 单用户 UTC 自然日额度 |
| `MODEL_GLOBAL_DAILY_TOKEN_LIMIT` | `10000000` | 全局 UTC 自然日额度 |
| `MODEL_CIRCUIT_ENABLED` | `true` | 按供应商地址与密钥摘要共享熔断状态 |
| `MODEL_CIRCUIT_FAILURE_THRESHOLD` | `3` | 60 秒窗口内瞬态失败阈值 |
| `MODEL_CIRCUIT_COOLDOWN_SECONDS` | `10` | 瞬态故障暂停秒数；鉴权/余额/配置错误暂停 60 秒 |

Token 采用“调用前预留、收到 usage 后结算”。输入预留为 UTF-8 字节数加消息封装余量，是保守估算单位，不是供应商精确 tokenizer；输出按该阶段上限预留。未知用量不静默退款。实际用量超过预留时仍记账并停止任务；已发生的供应商费用无法撤回。固定窗口也不等价于滑动窗口或实际 QPS 压测结论。

角色继续共用原 Run 的工具/外部请求/模型次数上限。搜索参数生成最多使用 512 输出 Token，其他角色保留原输出容量；不裁切大模型决定的推荐数量。审查只传一次候选内容，返工传必要字段，减少重复上下文。

## 金额与对账

默认只强制 Token 额度，价格版本是 `unpriced`，金额不是零成本。需要金额预算时，按实际供应商账单配置：

- `MODEL_INPUT_MISS_PRICE`、`MODEL_INPUT_HIT_PRICE`、`MODEL_OUTPUT_PRICE`：单位为**微美元 / 百万 Token**。例如每百万 Token 1 美元写 `1000000`；这只是换算示例，不是当前 DeepSeek 报价。
- `MODEL_USER_DAILY_COST_LIMIT`、`MODEL_GLOBAL_DAILY_COST_LIMIT`：单位为**微美元**，`0` 表示不启用金额上限。
- `MODEL_PRICE_VERSION`：自定且可追溯的价格版本。开启金额上限时必须显式配置未命中输入价、输出价和版本，否则启动失败。

每次调用保存价格快照，按 cache hit/miss 与输出分别计算，使用整数微美元向上取整。缓存命中拆分缺失或命中价未配置时按未命中价保守计价；reasoning Token 是输出的子集，不重复加算。供应商税费、折扣和账单核对不在此估算范围。

未知用量可由运维人员核对供应商记录后执行 CLI，默认 dry-run：

```powershell
docker compose exec -T backend python -m app.runtime.reconcile --call-id CALL_ID --input-tokens 120 --output-tokens 30 --cache-hit-tokens 0 --actor operator --evidence-ref BILLING_RECORD_REFERENCE
```

核对预览后在同一命令末尾添加 `--apply` 才会修改账本。只允许对未知且租约已结束的调用结算；相同证据与用量幂等，冲突拒绝。记录操作员别名、证据摘要及用量，不存证据正文；CLI 依赖运维人员提供真实证据，不自动查询供应商账单。不存在面向普通用户的对账写接口。

## 决策、诊断和边界

行程草案或审查可以返回有约束的 `research` 决策，由 Supervisor 重新分派候选搜索，保留原城市、时间及硬约束。重复反馈且结果没有实质变化时停止返工，时间戳与任务版本不会伪装成进展。已有行程路线/时长/来源的确定性校验继续保留。

- `GET /api/v1/runs/{id}/execution`：仅归属用户可读，返回 trace ID、阶段、耗时、复用次数、调用状态与用量，不返回 Prompt、节点输出或密钥。
- `GET /api/v1/usage/budget`：当前用户 UTC 日额度，包含未知预留。
- `GET /api/v1/agents/capabilities`：区分声明的工具权限、已有实现和配置状态。天气等预留权限不等于已经实现。

这是持久化阶段日志与关联 ID，尚未部署完整 OpenTelemetry Collector、跨服务 Span、告警平台或多机高可用。现有安全边界仍依赖工具前授权、消息结构隔离与结果校验，不能声称消除了语义提示词注入。

## 升级与验收

数据库迁移新增 `0007`。升级前停止接收新请求、等待活跃任务结束、停止 backend/worker 并备份 PostgreSQL；用新镜像迁移后一起启动 API/Worker，重建 frontend 更新 Nginx 解析。保留业务卷和备份，不执行 `down -v`。旧运行中的任务没有检查点，不会被当成可恢复的新任务。

验收命令及边界见 [运行时验收记录](../eval/AGENT_RUNTIME_BASELINE.md)。`scripts.smoke_runtime_recovery` 需要专用测试 PostgreSQL 与 RabbitMQ，使用假模型，强制终止真实 Worker 子进程；不要使用业务 broker。CI 同时保留开发/冻结功能集与安全探针。批量模拟评测提高分钟额度并关闭模拟熔断，单独测试覆盖真实默认准入/熔断策略；模拟通过率不能当作推荐质量、抗语义注入能力或生产并发容量。
