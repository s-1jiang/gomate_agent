# 多 Agent 运行时验收

验收日期：2026-11-30。基于 PostgreSQL 分支 `5ebeab2`，新分支 `feat/agent-runtime-hardening`。数据集仍为 `gomate-public-v1.1`，未修改开发集、冻结集与 manifest。

| 验证 | 本地结果 | 范围 |
| --- | --- | --- |
| 全量 pytest | 321 项通过 | Windows Python 3.11；SQLite 与独立 PostgreSQL 17，未跳过 PostgreSQL 用例 |
| Ruff / Compose | 通过 | Python 静态检查、格式、Compose 配置有效性 |
| 最终镜像模拟开发集 | 80/80 | Linux Python 3.13，隔离 PostgreSQL |
| 最终镜像模拟冻结集 | 40/40 | 独立数据集，未改评分数据 |
| 最终镜像模拟安全探针 | 12/12 | 结构与权限契约，不代表模型抗语义注入能力 |
| 原队列故障测试 | 通过 | API 重启、延后启动 Worker、重复投递一次生成、观测记录去重 |
| 强杀 Worker：已有检查点 | 通过 | 独立子进程硬终止、替代 Worker 自动恢复、一次模型执行、检查点复用、一个最终回复 |
| 强杀 Worker：结果未知 | 通过 | 已发出未返回时终止；不再次调用模型，未知状态与额度保留 |
| 真实供应商公开场景 | 2/2 | `coffee_01`、`itinerary_01`，独立 PostgreSQL；共 10 次模型调用、16 次外部请求预算计数，无最终错误 |
| 本地容器升级 | 通过 | 停服备份、迁移至 0007；原十二张表的已有列逐行摘要完全一致，应用角色保持低权限 |
| 网站入口回归 | 通过 | 前端代理、认证、知识库与来源、会话隔离、受保护指标、持久登录与退出撤销 |

pytest 出现现有 Starlette TestClient / httpx 弃用提示，未影响通过；尚需后续随上游兼容版本升级处理。

新增测试还覆盖：九个独立 PostgreSQL 连接池竞争全局模型容量、日额度竞争、双维护器恢复去重、旧 fencing 拒绝写回、取消后的用量结算、删除会话不返还额度、价格快照及缓存命中计费、预发送失败退款、未知用量人工对账幂等、共享供应商熔断、根上下文与版本变化拒绝复用、诊断接口跨用户隔离、行程/审查请求重新研究、无进展终止，以及整条行程重放不重复模型和路线请求。

复现（专用测试库与专用测试 RabbitMQ，不使用业务服务）：

```powershell
python -m pytest
python -m ruff check app tests eval scripts
python -m ruff format --check app tests eval scripts
python -m scripts.smoke_queue_postgres
python -m scripts.smoke_runtime_recovery
python -m eval.runner --mode mock --database postgresql --split dev --output-dir eval/reports/runtime-dev
python -m eval.runner --mode mock --database postgresql --split test --output-dir eval/reports/runtime-test
python -m eval.security_runner --mode mock --database postgresql --output-dir eval/reports/runtime-security
```

设置 `GOMATE_TEST_POSTGRES_URL` 和 `GOMATE_EVAL_POSTGRES_URL` 指向测试 PostgreSQL；测试创建随机 schema 并清理。Worker 测试还需要测试 broker 的 `RABBITMQ_HOST/USER/PASSWORD`。CI 已包含同样的故障脚本，运行结果见 GitHub Actions。

原始 JSON/Markdown 报告保存在忽略的 `eval/reports/runtime-*`，记录数据和实际源码 SHA256；镜像内通常没有 Git 元数据，因此用源码摘要对应执行内容。模拟评测提高批量调用的分钟限额并关闭模拟供应商熔断，以免故障 fixture 影响后续用例；真实准入、并发、熔断与账本由独立测试验证。

上述四份镜像评测报告的应用/评测源码 SHA256 相同：`01e91c38202c68fbc4b9516e7fe3b1ff53cc1a7dd0e0613171523ddc53236eb2`。真实场景只检查这两个需求的客观输出约束，不能外推整体推荐质量。升级前备份位于本机忽略路径 `data/backups/postgres-runtime-20261130-140256.dump`；历史 SQLite 与 PostgreSQL 卷均保留。

这些结果证明本机测试环境的契约与故障恢复行为，不证明生产高可用、高吞吐、推荐满意度或完整安全。尚未完成多机压测、账本自动归档、完整 OpenTelemetry 和供应商自动对账。未知请求保留额度；未配置价格时只执行 Token 额度，不报告已知金额。详见 [运行时配置与边界](../docs/AGENT_RUNTIME.md)。
