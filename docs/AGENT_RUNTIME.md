# 多 Agent 执行与恢复

Supervisor 负责需求理解、起终点确认、分派、审查和定向返工。地点查询、攻略研究、交通策略和方案组合四类角色的边界见 [专家协作](AGENTS.md)。`app/runtime` 统一执行模型请求和地图/网页工具调用，将检查点、预算与用量保存在数据库中。

```mermaid
flowchart TD
    MQ[RabbitMQ / Run] --> S[Supervisor 规划]
    S --> A[地点研究 Agent]
    A --> G[共享执行网关]
    G --> DB[(检查点 / 预算 / 用量)]
    A --> R[Supervisor 审查]
    R -->|定向修改| A
    R --> E[攻略研究与交通策略]
    E --> P[方案组合 Agent]
    P --> V[路线与时间约束校验]
    V --> R
    P -->|候选不足：结构化 research| S
    R -->|通过| OUT[保存结果]
```

## 恢复语义

- 模型和只读工具按 Run、角色、阶段和输入摘要持久化。成功结果只在同一 Run 内复用；复用前仍校验用户权限、任务状态与 fencing token。
- Worker 失联后，维护器重新入队符合条件的任务：工作流版本一致、原截止时间尚有余量、未被新任务取代、恢复次数及准入容量允许。默认最多恢复两次，截止时间和已消耗预算不重置。
- 恢复时从入口重放控制流程，成功节点读取检查点。所有模型角色统一通过 `ModelGateway`，DeepSeek 在发送 HTTP 前提交 `sent` 标记。
- 已发送但结果未落库的模型请求保留 `unknown` 账目及原预留额度。连接故障、调用超时可在当前 Worker 内重试；Worker 中断后可在恢复时补发。同一模型节点默认最多额外发送一次，发送次数从持久账本计算，跨恢复、对账均不重置。每次补发建立独立调用记录，重新通过并发、调用次数、Token/金额预算和原截止时间检查，并至少保留 `AGENT_RECOVERY_MIN_REMAINING_SECONDS` 的剩余时间。超出上限或禁止重试时停止，恢复流程记录 `MODEL_RESULT_UNKNOWN`。
- 重试只适用于结果未知的传输失败或 Worker 中断，不重试明确的鉴权/余额/参数错误、模型拒绝、取消及过期任务。已保存输出但缺少 usage 时直接复用输出，用量仍需对账。原请求可能已计费，重试可能额外消耗额度；迟到输出受执行版本和 fencing token 保护，迟到 usage 仅结算对应调用。失联调用的在途租约也不会被提前清空，补发不能绕过共享并发限制。
- 只读地图/网页操作在结果保存前崩溃时可以重试，可能额外消耗供应商额度；当前未接入支付、下单等有副作用工具。
- 取消、超时、语义失败、代码/依赖版本或上下文变化均不能绕过保护继续恢复。版本由 `AGENT_ENGINE_VERSION`、应用源码、Python 和关键依赖共同生成。部署时协调更新 API 与 Worker，避免混合版本。
- 检查点包含模型输出与检索结果，属于私有会话数据，随 Run 删除。计费账本保留用户 ID 和用量元数据，删除会话不会返还已消耗额度；长期留存/归档仍需部署方制定策略。

## 跨进程预算与供应商保护

多实例部署使用 PostgreSQL 事务与共享锁进行模型准入，SQLite 用于单机开发。网络等待期间不持有数据库事务。以下参数在 `.env` 中配置，更新方式见 [Docker 文档](DOCKER.md)。

| 配置 | 默认值 | 含义 |
| --- | --- | --- |
| `AGENT_RUNTIME_ENABLED` | `true` | 为新任务启用持久执行；执行中的任务不能通过关闭开关绕过预算 |
| `AGENT_MAX_RECOVERIES` | `2` | 自动恢复次数上限 |
| `AGENT_RECOVERY_MIN_REMAINING_SECONDS` | `15` | 恢复及未知结果重试所需剩余时间 |
| `MODEL_UNKNOWN_MAX_RETRIES` | `1` | 每个模型节点结果未知时的额外发送次数，0 关闭，最大 2；所有尝试单独计账 |
| `AGENT_MAX_RESEARCH_ROUNDS` | `1` | 行程阶段返回研究阶段的次数上限 |
| `MODEL_GLOBAL_CONCURRENCY` | `4` | 所有 API/Worker 共用的模型在途租约数 |
| `MODEL_ADMISSION_WAIT_SECONDS` | `5` | 容量或分钟限流下的最长准入等待，不发出付费请求 |
| `MODEL_REQUESTS_PER_MINUTE` | `120` | 共享固定分钟窗口请求额度 |
| `MODEL_TOKENS_PER_MINUTE` | `1000000` | 共享固定分钟窗口 Token 分配额度 |
| `MODEL_RUN_TOKEN_LIMIT` | `500000` | 一个 Run 的累计 Token 额度 |
| `MODEL_USER_DAILY_TOKEN_LIMIT` | `5000000` | 单用户 UTC 自然日额度 |
| `MODEL_GLOBAL_DAILY_TOKEN_LIMIT` | `20000000` | 全局 UTC 自然日额度 |
| `MODEL_CIRCUIT_ENABLED` | `true` | 按供应商地址与密钥摘要共享熔断状态 |
| `MODEL_CIRCUIT_FAILURE_THRESHOLD` | `3` | 60 秒窗口内瞬态失败阈值 |
| `MODEL_CIRCUIT_COOLDOWN_SECONDS` | `10` | 瞬态故障暂停秒数；鉴权/余额/配置错误暂停 60 秒 |

Token 采用“调用前预留、收到 usage 后结算”。输入使用 UTF-8 字节数加消息封装余量保守估算，输出按该阶段上限预留；结算使用供应商实际 usage。未知用量继续保留预留额度。实际用量超过预留时仍记账并停止任务。分钟额度使用固定窗口，部署容量另需压测。

所有角色共用同一 Run 的工具、外部请求和模型次数上限。搜索参数生成最多使用 512 输出 Token，小型决策阶段另设上限，组合阶段保留配置的输出容量。审查请求只包含一份候选正文，返工传入反馈和必要的旧结果。

复杂行程默认允许 32 次模型调用（`MAX_LLM_CALLS_PER_RUN`）、64 次工具调用
（`MAX_TOOL_CALLS_PER_RUN`）和 96 次外部请求（`MAX_EXTERNAL_REQUESTS_PER_RUN`）。
Run 的原始截止时间为创建后 600 秒（`RUN_TIMEOUT_SECONDS`），每次模型请求最多等待
60 秒（`LLM_TIMEOUT_SECONDS`）；组合及普通回答最多输出 8192 Token
（`CHAT_MAX_OUTPUT_TOKENS`），小型阶段仍按各自容量预留。
候选与行程审查各允许额外返工 4 轮（`MAX_REVIEW_ROUNDS`，可配置 0—8），
所有返工共享原 Run 的调用、Token 和时间预算。无进展检测仍可提前结束。
这些参数同时存在于应用默认值、`.env.example` 与 Compose；已有部署的 `.env` 优先，
调整后须同时重建/重启 API 与 Worker，才会对新任务生效。提高上限会扩大潜在调用费用，
并不意味着每个任务都会消耗全部预算；用户明确的时间、范围和步行限制仍需满足。

研究等可选工作额外保护交付所需的三次模型调用、30000 Token 余量和20秒时间，命中 `DELIVERY_RESERVE` 即停止增强；Token 预留在共享准入事务中检查，不修改计费余额或重置额度。位置/范围与交通策略输出最多256 Token，研究规划768，最终审查1536，其余保留配置上限。后续组合接收压缩来源，审查只接收选用地点的必要证据。

候选审查之后的可恢复失败可保存 `partial` 消息及相同终态 Run；重发相同消息 ID 不重复调用。部分交付只使用已审查候选，不包含尚未通过最终检查的时间表。取消、原截止时间、资料可见性、所有权和 fencing 检查仍在写入事务中生效，供应商未知用量仍保留。

## 金额与对账

默认只强制 Token 额度，价格版本为 `unpriced`，费用保留未知。启用金额预算时，按实际供应商账单配置：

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

行程草案或审查可以返回 `research` 决策，由 Supervisor 补充候选搜索，保留原城市、时间及硬约束。`ProgressGuard` 对反馈和结果计算摘要，排除时间戳、任务版本等非实质变化；重复状态会终止返工。路线、时长和来源另由程序校验。

- `GET /api/v1/runs/{id}/execution`：仅归属用户可读，返回 trace ID、阶段、耗时、复用次数、调用状态与用量，不返回 Prompt、节点输出或密钥。
- `GET /api/v1/usage/budget`：当前用户 UTC 日额度，包含未知预留。
- `GET /api/v1/agents/capabilities`：区分声明的工具权限、已有实现和配置状态。天气等预留权限不等于已经实现。

当前提供持久化阶段日志与关联 ID。完整 OpenTelemetry、跨服务 Span、告警平台和多机高可用仍待部署。工具前授权、消息结构隔离与结果校验限制执行范围，语义提示词注入仍需持续测试。

## 升级与验收

检查点与模型账本由迁移 `0007_agent_runtime.sql` 创建。更新前停止接收新请求，等待活跃任务结束，停止 backend/worker 并备份数据库；用新镜像迁移后一起启动 API/Worker，再重建 frontend 更新 Nginx 解析。保留数据卷和备份，`down -v` 会删除命名卷。升级前没有检查点的旧任务不能自动恢复。

`scripts.smoke_runtime_recovery` 在专用 PostgreSQL 和 RabbitMQ 上运行假模型，强制终止 Worker 子进程后检查恢复行为；该脚本不适合业务环境。CI 另运行开发集、冻结集和安全探针。批量模拟评测会提高分钟额度并关闭模拟熔断，默认策略由独立测试覆盖。测试记录与复现方式见 [运行时测试记录](../eval/AGENT_RUNTIME_BASELINE.md)，评测口径见 [评测指南](../eval/README.md)。
