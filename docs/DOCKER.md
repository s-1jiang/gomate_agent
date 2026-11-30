# Docker 部署

## 启动

使用 Docker Engine 与 Compose v2。Windows 上的 Docker Desktop 需启用 Linux containers。

在仓库根目录创建 `.env`，填写随机 `RABBITMQ_PASSWORD` 和所需供应商配置：

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
docker compose config --quiet
docker compose up -d --build --wait
docker compose ps
```

默认页面为 `http://localhost:8080`，接口文档为 `/docs`，健康检查为 `/health/ready`。`GOMATE_WEB_PORT` 控制宿主机端口。前端绑定 `0.0.0.0`，局域网设备可通过宿主机 IP 与该端口访问，需允许防火墙入站。

## 服务与数据

| 服务 | 运行环境 | 用途 |
| --- | --- | --- |
| frontend | Node.js 24 构建、非 root Nginx | 静态页面与同源代理，容器端口 `8080` |
| backend | Python 3.13 / FastAPI | 接口、数据库迁移与 Outbox 发布 |
| worker | 与 backend 共用镜像 | RabbitMQ 消费与 Supervisor 工作流 |
| rabbitmq | RabbitMQ 4 | 持久化队列、发布确认与手动 ACK |
| postgres | PostgreSQL 17，可选 profile | 共享数据库与跨实例事务 |

只有 frontend 发布宿主机端口。API、队列和 PostgreSQL 通过 Compose 私有网络连接。前端、API 和 Worker 使用只读根文件系统及临时 tmpfs。

默认 SQLite 位于命名卷 `gomate_data` 的 `/app/data/gomate.db`，与原生开发的 `data/gomate.db` 相互独立。PostgreSQL 使用 `postgres_data`，RabbitMQ 使用 `rabbitmq_data`。启用 PostgreSQL 和导入旧数据见 [数据库文档](POSTGRESQL.md)。

```powershell
docker compose logs -f --tail=100 backend worker
docker compose stop
docker compose start
```

`stop` 和 `down` 保留命名卷；`down -v` 会删除业务数据库和队列数据。SQLite 备份使用 backup API 或停服后的一致性快照，PostgreSQL 使用 `pg_dump`。备份步骤见数据库文档。

## 更新

修改 `.env` 后重新创建 backend 和 worker，再重建 frontend 以更新 Nginx 的后端解析：

```powershell
docker compose up -d --no-deps --force-recreate --wait backend worker
docker compose up -d --no-deps --force-recreate --wait frontend
```

普通 `restart` 不更新容器环境变量。代码升级先构建新镜像；涉及数据库或执行流程时，等待活跃任务结束并备份，再按 [运行时升级流程](AGENT_RUNTIME.md) 协调更新 API 与 Worker。

后端依赖由 `requirements.runtime.lock` 锁定，前端使用 `npm ci`。构建上下文排除 `.env`、Git 元数据、数据库和本地虚拟环境。供应商凭证在容器运行时注入，修改 Compose 配置时用 `config --quiet` 检查，避免输出展开后的密钥。

本地 HTTP 的 `AUTH_COOKIE_SECURE` 默认 `false`；公网部署需要 TLS 并设置为 `true`。入口限流、可信代理与凭证配置见 [安全设计](SECURITY_PHASE2.md) 和 [登录说明](LOGIN.md)。

## 联调

```powershell
python -m scripts.smoke_docker --base-url http://localhost:8080
python -m scripts.smoke_browser_session --base-url http://localhost:8080
```

脚本经前端代理检查注册、登录、私有资料检索、来源和 Cookie 恢复，使用随机测试账号，不调用外部模型。测试资料、会话和登录凭证会清理，空测试账号保留。

`smoke_docker --check-restart` 另会重启 backend，应在没有活跃任务时运行。完整聊天与行程的隔离测试可分别运行 `python -m scripts.smoke_chat` 和 `python -m scripts.smoke_itinerary`，使用临时数据库与模拟供应商。
