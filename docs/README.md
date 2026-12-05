# 文档索引

## 运行与配置

| 文档 | 内容 |
| --- | --- |
| [快速启动](../README.md) | Docker 启动、主要配置与代码入口 |
| [参与开发](../CONTRIBUTING.md) | 本地启动、提交检查与问题反馈 |
| [Docker](DOCKER.md) | 服务、端口、数据卷、重启与联调 |
| [PostgreSQL](POSTGRESQL.md) | 连接池、并发事务、迁移与备份 |
| [供应商](PROVIDERS.md) | DeepSeek、高德和 Tavily 配置 |

## 功能与架构

| 文档 | 内容 |
| --- | --- |
| [实现状态](IMPLEMENTATION_STATUS.md) | 已有模块、限制和待办 |
| [专家协作](AGENTS.md) | 地点查询、攻略研究、交通策略、方案组合的职责与数据流 |
| [多 Agent 运行时](AGENT_RUNTIME.md) | 规划审查、检查点、预算、熔断与对账 |
| [任务队列](RUN_QUEUE.md) | Outbox、RabbitMQ、Worker 和故障恢复 |
| [行程规划](ITINERARY.md) | 时间轴、交通、玩法与来源 |
| [地图搜索](MAP_SEARCH.md) | 地点推荐、周边搜索与地图展示 |
| [聊天与检索](CHAT_AND_RAG.md) | 私有资料、引用与权限范围 |
| [混合检索](RAG.md) | BM25、向量、RRF、重排与索引处理 |
| [登录](LOGIN.md) | 凭证、持久登录和浏览器密码管理 |
| [前端](../frontend/README.md) | 页面开发与构建 |

## 评测与设计记录

- [评测指南](../eval/README.md)：数据集、评分、模拟和真实模式。
- [指标与诊断](EVALUATION_AND_METRICS.md)：错误分类、个人诊断与内部指标。
- [安全设计](SECURITY_PHASE2.md)：提示词信任边界、工具授权和入口准入。
- [设计说明](../GOMATE_PROJECT_FRAMEWORK.md)：产品目标、协作流程、主要取舍与后续方向。

历史测试记录保存在 `eval/*BASELINE.md` 和 `eval/security/BASELINE.md`。记录中的日期、样例和环境用于复现当时结果，当前版本的测试状态以 CI 与重新运行的报告为准。
