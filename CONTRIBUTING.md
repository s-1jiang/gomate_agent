# 参与开发

功能问题可以直接提 Issue，附上复现步骤、预期结果、实际结果和错误码。提交代码前请运行与改动相关的检查，并在 PR 中说明验证结果。

## 开发环境

- Python 3.11+；CI 覆盖 Linux / Python 3.11 和 Windows / Python 3.13。
- Node.js 22.12+，CI 使用 Node.js 24。
- Docker 与 Compose v2，用于队列和 PostgreSQL 联调。本地单进程调试可以只用 SQLite。

以下命令从仓库根目录执行。容器运行方式见 [Docker 部署](docs/DOCKER.md)。

## 本地启动

PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Linux / macOS：

```bash
python -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
.venv/bin/python -m pip install -e ".[dev]"
test -f .env || cp .env.example .env
```

以上命令直接调用虚拟环境的解释器，无需激活环境。在 `.env` 中填写所需供应商密钥，本地单进程调试使用以下 SQLite 配置：

```dotenv
DATABASE_URL=
DATABASE_PATH=data/gomate.db
TASK_EXECUTION_MODE=inline
```

如果使用 PostgreSQL，填写本机可连接的地址；Compose 中的 `postgres` 服务名只在容器网络内解析。配置完成后启动 API：

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Linux / macOS 将解释器路径换为 `.venv/bin/python`。

后端启动时应用迁移，接口文档位于 `http://127.0.0.1:8000/docs`。另开终端启动前端：

```bash
cd frontend
npm ci
npm run dev
```

页面地址为 `http://127.0.0.1:5173`。Vite 默认代理到本机 `8000` 端口，目标由 `GOMATE_API_TARGET` 控制。验证后台任务和故障恢复时使用队列模式，配置见 [任务队列](docs/RUN_QUEUE.md)。

## 提交前检查

在仓库根目录执行后端检查。以下使用 PowerShell，Linux / macOS 将解释器路径换为 `.venv/bin/python`：

```powershell
.\.venv\Scripts\python.exe -m ruff check app tests eval scripts
.\.venv\Scripts\python.exe -m ruff format --check app tests eval scripts
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m pip check
```

前端改动在 `frontend/` 下执行 `npm test` 和 `npm run build`。工作流改动还可运行无外部请求的场景回归：

```powershell
.\.venv\Scripts\python.exe -m eval.runner --mode mock --split dev --output-dir eval/reports/dev
```

PostgreSQL 测试使用 `GOMATE_TEST_POSTGRES_URL`，评测使用 `GOMATE_EVAL_POSTGRES_URL`；均需指向独立测试库。队列故障脚本另需专用 RabbitMQ。测试会创建临时 schema，部分脚本会终止测试 Worker，配置见 [数据库文档](docs/POSTGRESQL.md) 和 [评测指南](eval/README.md)。`live`、`live-model` 模式访问供应商并消耗额度。

## 提交更改

- 一个 PR 处理一个明确问题，说明行为变化、验证命令及结果。
- 接口和配置变化同步更新文档、`.env.example` 及相关测试。
- 数据库变更追加迁移文件，已发布的迁移保持原样。
- Python 使用 Ruff 检查和格式化，文本文件使用 UTF-8、LF 换行。

`.env`、数据库和生成报告已由 `.gitignore` 排除。公开 Issue、PR 和日志中请移除凭证及私有对话；模型和 Web 服务密钥只在后端使用。工具授权与资源控制的实现见 [安全设计](docs/SECURITY_PHASE2.md)。
