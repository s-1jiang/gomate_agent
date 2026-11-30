# PostgreSQL 测试记录

日期：2026-11-30（Asia/Shanghai）。对应提交：`5ebeab2`，基于 `cfc7262`。以下为该版本在本地环境的测试结果。

被测 app/eval 源码 SHA256：`abb185dbbf5626f4cf5a2832febc21796a487cb434620164dc70e2670900de48`，本地源码与安装镜像摘要一致。报告生成于提交前，Git 字段为父提交；镜像内该字段为空，以源码摘要对应测试版本。

| 检查 | 结果 | 说明 |
| --- | --- | --- |
| pip check、Ruff 检查/格式 | 通过 | 固定 PostgreSQL 驱动、二进制包、连接池与 Windows 时区依赖 |
| 完整 pytest，Windows / Python 3.11 | 293 通过 | 原 SQLite 回归、6 个适配单测及 16 个真实 PostgreSQL 集成用例 |
| PostgreSQL 并发契约 | 通过 | 竞争准入、共享额度、幂等、重复领取/完成、Outbox 跳锁、池等待上限与锁超时恢复 |
| 导入工具 | 通过 | 旧登录/历史/来源保留、重复导入、非空目标拒绝、失败原子回滚、活动任务拒绝及内容篡改检测 |
| Python 3.13 镜像 + PostgreSQL 17 | dev 80/80、冻结 test 40/40 | gomate-public-v1.1 模拟功能集 |
| 最终镜像 + PostgreSQL 安全集 | mock 12/12 | 只验证消息结构与权限，不评分真实模型抗注入能力 |
| PostgreSQL + 独立测试 RabbitMQ | 通过 | 实际镜像中的独立 Worker 进程、API 关闭/重启、重复投递只执行一次、观测持久化 |
| 业务 Compose 冒烟 | 通过 | 页面、登录、资料引用、注销、私有指标隔离、API 容器重启后数据/登录仍有效 |
| PostgreSQL 备份恢复 | 通过 | pg_dump 自定义格式导出，恢复至临时服务器的新空库；8 个会话、66 条消息和 35 个任务匹配，随后删除测试恢复库 |

切换测试先停写并通过 SQLite backup API 生成一致性快照。导入及恢复写入前，12 张业务表的行数与内容摘要逐表匹配。迁移后 API / Worker 使用同一 PostgreSQL schema，原 SQLite 和快照保留。应用角色的超级用户、建库、建角色、复制与绕过 RLS 属性均为 false。

镜像报告位于 `eval/reports/postgres-image-{dev,test,security}`，由运行器生成，不纳入 Git。此次使用模拟模型和地图响应；CI 包含独立 PostgreSQL、RabbitMQ、迁移测试及评测报告上传。

该版本验证数据库并发正确性与数据恢复，接单保留短串行决策点，模型预算仍在单次任务进程内计数。后续共享模型额度与成本账本见 [运行时说明](../docs/AGENT_RUNTIME.md)。生产吞吐量和容灾能力需另行测试。
