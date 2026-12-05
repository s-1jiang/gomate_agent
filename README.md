# 逛搭 GoMate

GoMate 是一个本地生活推荐与同城行程规划项目。用户通过对话查找地点、比较店铺或安排出行，系统结合地图、网页资料和私有知识库，返回带来源的推荐与行程。

后端使用 Python / FastAPI，前端使用 React / TypeScript。模型接入 DeepSeek，地点与路线接入高德，网页检索可选 Tavily。

## 功能

- **地点推荐**：按城市、区域或校区查找餐饮与活动地点，支持在后续对话中补充条件、追加推荐。推荐数量由模型结合用户要求和候选结果决定。
- **行程规划**：生成同城一至三天的时间轴，展示每站玩法、停留时长、逐段交通、返程和地图。路线与时间冲突会退回修改。
- **私有知识库**：导入 Word（DOCX）、TXT / Markdown，保存时生成短摘要，Supervisor 按需触发 BM25、向量召回、RRF 融合与重排，按用户或会话范围过滤，回答附带资料名称、行号和原文片段。
- **后台执行**：RabbitMQ 与独立 Worker 执行任务，切换会话或关闭网页后继续处理。检查点支持有限故障恢复，结果未知的模型请求停止自动重试。
- **运行管理**：持久化任务、来源和用量，提供共享模型额度、失败熔断、取消与超时处理，以及归属用户可读的执行诊断。

## 架构

```mermaid
flowchart LR
    Web[React / Nginx] --> API[FastAPI]
    API --> DB[(PostgreSQL / SQLite)]
    DB --> Outbox[Outbox 发布器]
    Outbox --> MQ[RabbitMQ]
    MQ --> Worker[Worker / Supervisor]
    Worker --> Agents[地点查询 / 攻略研究 / 交通策略 / 方案组合]
    Agents --> Review[Supervisor 审查]
    Review -->|修改| Agents
    Review -->|通过| DB
    Agents --> Gateway[授权 / 预算 / 检查点]
    Gateway --> Providers[DeepSeek / 高德 / Tavily]
```

Supervisor 负责理解需求、确认起终点、分派任务与最终审查。四类专家分别为 `places` 地点查询、`research` 攻略研究、`transport` 交通策略和 `itinerary` 方案组合。餐饮和游玩用任务的 `purpose` 区分，不再作为独立执行角色。候选不足时可返回查询阶段；路线、时间和来源由程序校验。职责与数据流见 [专家协作](docs/AGENTS.md)，检查点和共享预算见 [多 Agent 运行时](docs/AGENT_RUNTIME.md)。

## 快速启动

需要 Docker Engine 与 Compose v2；Windows 用户可使用 Docker Desktop 的 Linux containers 模式。

```bash
git clone https://github.com/s-1jiang/gomate_agent.git
cd gomate_agent
cp .env.example .env
```

PowerShell 中可使用 `Copy-Item .env.example .env`。已有 `.env` 时保留原文件。

编辑 `.env`，设置随机的 `RABBITMQ_PASSWORD` 和需要使用的供应商密钥，然后启动：

```bash
docker compose up -d --build --wait
docker compose ps
```

默认访问 [http://localhost:8080](http://localhost:8080)，接口文档位于 [/docs](http://localhost:8080/docs)。先在页面注册账号。端口冲突时修改 `.env` 的 `GOMATE_WEB_PORT` 并重建容器。

默认数据库为 SQLite，保存在 Docker 命名卷内。多实例部署使用共享 PostgreSQL，配置和旧数据导入见 [数据库文档](docs/POSTGRESQL.md)。原生开发步骤见 [开发指南](CONTRIBUTING.md)。

## 配置

完整配置见 [.env.example](.env.example)。

| 变量 | 用途 |
| --- | --- |
| `RABBITMQ_PASSWORD` | Docker 队列服务密码，启动前必填 |
| `DEEPSEEK_API_KEY`、`DEEPSEEK_MODEL` | 模型鉴权与型号 |
| `AMAP_WEB_SERVICE_KEY` | 后端地点搜索和路线查询 |
| `AMAP_JS_API_KEY`、`AMAP_JS_SECURITY_CODE` | 浏览器地图与服务端安全代理 |
| `TAVILY_API_KEY` | 可选网页检索，补充地点玩法与实用信息 |
| `RAG_API_KEY` | 硅基流动 Embedding 与重排；未配置时使用 BM25 |
| `DATABASE_URL` | 非空时使用 PostgreSQL；为空时使用 SQLite |
| `DEFAULT_CITY` | 默认搜索城市 |
| `GOMATE_WEB_PORT` | 网站端口，默认 `8080` |

供应商密钥仅在服务端配置，JS API Key 由鉴权接口提供给浏览器。申请方式与请求边界见 [供应商配置](docs/PROVIDERS.md)。修改配置后按 [Docker 文档](docs/DOCKER.md) 重新创建 API、Worker 和前端代理。

## 开发与检查

安装依赖后，在仓库根目录运行：

```bash
python -m ruff check app tests eval scripts
python -m ruff format --check app tests eval scripts
python -m pytest
python -m eval.runner --mode mock --split dev --output-dir eval/reports/dev
```

前端在 `frontend/` 下执行 `npm test` 和 `npm run build`。CI 覆盖后端、前端、PostgreSQL 和隔离队列测试；配置见 [Checks](.github/workflows/ci.yml)。模拟评测验证程序契约，真实供应商评测单独运行并计费，方法见 [评测指南](eval/README.md)。

## 代码与文档

| 目录 | 内容 |
| --- | --- |
| `app/agents`、`app/workflows` | 角色定义、任务分派、审查与行程流程 |
| `app/runtime`、`app/tools` | 检查点、用量账本、共享额度和工具授权 |
| `app/api`、`app/services`、`app/db` | HTTP 接口、应用服务与数据库 |
| `app/integrations`、`app/retrieval` | 供应商适配器与私有资料检索 |
| `app/jobs`、`app/worker.py` | Outbox、队列消费与任务维护 |
| `frontend` | 页面、地图、时间轴和前端测试 |
| `tests`、`eval`、`scripts` | 自动化测试、版本化评测与联调脚本 |
| `docs` | 配置、架构、功能和运维说明 |

文档入口：[文档索引](docs/README.md) · [实现状态](docs/IMPLEMENTATION_STATUS.md) · [行程规划](docs/ITINERARY.md) · [聊天与来源](docs/CHAT_AND_RAG.md) · [混合检索](docs/RAG.md) · [安全设计](docs/SECURITY_PHASE2.md)。

自动偏好抽取、MCP 服务、天气和实际预约尚未接入；费用与营业时间的校验范围见 [实现状态](docs/IMPLEMENTATION_STATUS.md)。历史测试结果见 [运行时测试记录](eval/AGENT_RUNTIME_BASELINE.md)，部署容量需在目标环境压测。
