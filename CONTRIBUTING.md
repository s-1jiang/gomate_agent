# 开发指南

## 环境

- Python 3.11 或以上。
- Node.js 22.12 或以上，建议与 CI 一致使用 Node.js 24。
- Docker Engine / Desktop 与 Compose v2，用于队列、PostgreSQL 和容器联调。

以下 PowerShell 命令均从仓库根目录执行。

## 本地运行

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

在 `.env` 中填写供应商配置。原生开发可使用 SQLite 和进程内任务模式，避免引用 Docker 网络中的 `postgres` 主机名：

```powershell
$env:DATABASE_URL = ''
$env:TASK_EXECUTION_MODE = 'inline'
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

启动时会应用数据库迁移。接口文档位于 `http://127.0.0.1:8000/docs`。另开终端启动前端：

```powershell
cd frontend
npm ci
npm run dev
```

访问 `http://127.0.0.1:5173`。Vite 默认将 API 转发到本机 `8000` 端口，可用 `GOMATE_API_TARGET` 修改目标。进程内模式适合单进程调试；验证 Worker 恢复和队列行为时使用 [Docker 部署](docs/DOCKER.md)。

## 检查

在仓库根目录运行：

```powershell
.\.venv\Scripts\python.exe -m ruff check app tests eval scripts
.\.venv\Scripts\python.exe -m ruff format --check app tests eval scripts
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m eval.runner --mode mock --split dev --output-dir eval/reports/dev
```

前端检查：

```powershell
cd frontend
npm test
npm run build
```

PostgreSQL 测试需要显式设置 `GOMATE_TEST_POSTGRES_URL`，评测使用 `GOMATE_EVAL_POSTGRES_URL`。它们应指向独立测试库，测试会创建并清理随机 schema。队列脚本还需要专用 RabbitMQ；不要指向业务 broker。详细配置见 [数据库文档](docs/POSTGRESQL.md) 和 [评测指南](eval/README.md)。

真实供应商测试需显式选择 `live` 或 `live-model`，会产生调用费用。评测数据版本、文件摘要和评分逻辑应分别评审，避免为通过测试而调整冻结测试集。

## 修改约定

- Python 使用 Ruff，前端使用 TypeScript；新文件使用 UTF-8 与 LF 换行。
- 数据库升级追加迁移文件，不修改已经发布的迁移内容。
- 保留工具前授权、Run 预算、取消和 fencing 校验；模型输出仍需结构及业务约束校验。
- 接口、配置和运行行为变化时同步修改相关文档。
- 提交说明使用简短英文，例如 `Fix route fallback`。PR 描述说明问题、行为变化和验证结果。
- `.env`、数据库、评测运行报告、私有资料和编辑器配置留在本地。模型密钥不得写入前端环境变量或镜像。

报告问题时附上复现步骤、预期与实际结果，以及脱敏后的版本和错误码。凭证、Token、完整私有对话和数据库备份不应附在公开 Issue 中。
