# 第三阶段验收记录

日期：2026-11-30（Asia/Shanghai）。分支：`feat/postgres-storage`，从本地 main 的 `cfc7262` 创建。启动时 GitHub fetch 遇到连接重置/超时，使用上一轮已经推送并核对一致的 main；本次没有推送，也不修改 main。

最终 app/eval 源码 SHA256：`abb185dbbf5626f4cf5a2832febc21796a487cb434620164dc70e2670900de48`。Docker 安装镜像与本地源码的摘要一致。报告生成于提交前，Git 字段为父提交；镜像内没有 Git 元数据，该字段为空。

| 检查 | 结果 | 说明 |
| --- | --- | --- |
| pip check、Ruff 检查/格式 | 通过 | 固定 PostgreSQL 驱动、二进制包、连接池与 Windows 时区依赖 |
| 完整 pytest，Windows / Python 3.11 | 293 通过 | 原 SQLite 回归、6 个适配单测及 16 个真实 PostgreSQL 集成用例 |
| PostgreSQL 并发契约 | 通过 | 竞争准入、共享额度、幂等、重复领取/完成、Outbox 跳锁、池等待上限与锁超时恢复 |
| 导入工具 | 通过 | 旧登录/历史/来源保留、重复导入、非空目标拒绝、失败原子回滚、活动任务拒绝及内容篡改检测 |
| 最终 Python 3.13 镜像 + PostgreSQL 17 | dev 80/80、冻结 test 40/40 | 完整 gomate-public-v1.1 模拟功能集；原数据文件与摘要未修改 |
| 最终镜像 + PostgreSQL 安全集 | mock 12/12 | 只验证消息结构与权限，不评分真实模型抗注入能力 |
| PostgreSQL + 独立测试 RabbitMQ | 通过 | 实际镜像中的独立 Worker 进程、API 关闭/重启、重复投递只执行一次、观测持久化 |
| 业务 Compose 冒烟 | 通过 | 页面、登录、资料引用、注销、私有指标隔离、API 容器重启后数据/登录仍有效 |
| PostgreSQL 备份恢复 | 通过 | pg_dump 自定义格式导出，恢复至临时服务器的新空库；8 个会话、66 条消息和 35 个任务匹配，随后删除测试恢复库 |

本地切换前暂停入口、确认未完成任务为 0，SQLite backup API 生成 `/app/data/backups/pre-postgres-20261130.db`。导入及恢复写入前复核均逐表匹配 12 张业务表的行数和内容摘要。原 SQLite 主库和快照保留，迁移后 API / Worker 共同使用 PostgreSQL 的 `gomate` schema。

实际应用角色的超级用户、建库、建角色、复制与绕过 RLS 属性均为 false。网站仍位于 `http://127.0.0.1:8081`，`/health/ready` 返回 postgresql；API、Worker、PostgreSQL、RabbitMQ、前端健康。为本地 `.env` 生成了独立管理员/应用密码，并保留修改前备份；原模型、地图、搜索配置未改写。这些凭证和备份不纳入 Git。

最终镜像评测报告保存在忽略的 `eval/reports/postgres-image-{dev,test,security}`。测试仅存在既有 TestClient 依赖弃用提示；此次没有使用真实模型或地图 API 评测推荐质量。CI 配置已加入真实 PostgreSQL/RabbitMQ 服务、迁移测试及评测 artifact，尚未推送，因此不宣称远程 CI 已通过。

本阶段验证数据库并发正确性与恢复能力，不构成生产吞吐量、故障容灾等级或费用承诺。接单仍有短串行决策点；模型执行预算仍是单次任务进程内计数。跨实例供应商限流、成本账本及完整容量压测属于后续阶段。
