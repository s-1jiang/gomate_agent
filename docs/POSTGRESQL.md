# PostgreSQL 与跨实例事务

`DATABASE_URL` 非空时 API 和 Worker 使用 PostgreSQL；为空时继续使用 `DATABASE_PATH` 的 SQLite。两种数据库沿用相同的 HTTP 接口、用户隔离和消息幂等逻辑。

## 连接与部署

依赖固定为 Psycopg 3.3.9、psycopg-pool 3.3.3。Docker 提供 PostgreSQL 17 的可选 `postgres` profile，使用独立 `postgres_data` 命名卷，不发布数据库主机端口。

在 `.env` 中设置：

```dotenv
COMPOSE_PROFILES=postgres
POSTGRES_PASSWORD=独立生成的管理员密码
POSTGRES_APP_PASSWORD=独立生成的应用密码
DATABASE_URL=postgresql://gomate:应用密码@postgres:5432/gomate
DATABASE_POOL_SIZE=8
DATABASE_POOL_MAX_WAITING=16
DATABASE_POOL_TIMEOUT_SECONDS=3
```

建议用 `python -c "import secrets; print(secrets.token_hex(32))"` 分别生成两个密码，只保存到本地 `.env`。如果自行使用包含特殊字符的密码，需要对 URL 密码部分进行百分号编码。URL 和密码都是凭证，不应提交或粘贴到日志。

首次空卷初始化时，`scripts/postgres_init.sh` 创建管理员 `gomate_admin` 和应用角色 `gomate`。应用角色没有超级用户、建库、建角色、复制或绕过 RLS 权限，只在自己的 `gomate` schema 中建表和迁移。初始化脚本只在空数据卷执行；修改环境变量不会自动修改已有数据库的密码或角色。应用仍拥有该 schema 的 DDL 权限，以便启动迁移；严格的生产环境可以再拆分迁移角色和仅 DML 的运行角色。

```powershell
docker compose config --quiet
docker compose up -d --build --wait
```

已有 SQLite 数据时先执行下节停服导入，不能直接创建一个空库替代旧数据。`/health/ready` 会返回实际数据库类型 `postgresql` 或 `sqlite`，不会展示连接地址或凭证。

本机直接运行 PostgreSQL 时，URL 的主机应指向本机实际数据库地址；`postgres` 这个服务名只在 Compose 网络内解析。需要继续使用本机 SQLite 时，将进程的 `DATABASE_URL` 设置为空。多 API / Worker 实例必须使用 `TASK_EXECUTION_MODE=queue` 和同一个 PostgreSQL、RabbitMQ；inline 只供单进程开发，启动时会中断旧的进程内任务。

## 连接池与事务

- 每个 API / Worker 进程独立持有有界同步连接池，默认最大 8 条连接、最多 16 个等待者。获取连接最多等待配置秒数，并受调用方更短 timeout 限制；队列满立即拒绝。容量规划需计算所有实例的池大小之和，并为运维连接预留空间。
- 每次 Repository 调用在短事务中完成；模型和地图请求不占用数据库事务。异常会回滚后归还连接，进程关闭时释放池。读事务设为只读，锁等待和单条 SQL 时间由事务局部设置限制，归还后不残留到下一个请求。这些设置不等同于整个业务任务的总时限。
- 池拥塞、数据库断连和锁等待异常返回不包含驱动详情的 503/Retry-After；不自动重放已消费模型额度的任务。其他驱动错误的 HTTP 响应不包含 SQL 或数据值。
- PostgreSQL 迁移位于 `app/db/postgres_migrations/`，当前版本为 `0009`。事务级迁移锁防止多实例同时执行 DDL，版本与内容摘要一起保存。已应用文件内容变化会拒绝启动，升级应追加迁移。epoch 时间使用 DOUBLE PRECISION，保留截止时间精度。
- Repository 使用应用内固定 SQL 和驱动绑定参数。适配层只转换内部 qmark 占位符、保留引号/注释中的问号，并适配行访问方式；不会接收用户 SQL，也不会将值拼接进语句。

## 并发保护

| 路径 | PostgreSQL 保护 |
| --- | --- |
| Run 接单 | 短事务级准入锁；所有权、幂等、会话忙、用户/全局容量与消息/Run/Outbox 原子提交 |
| IP / 用户 / 注册 / 登录额度 | 按稳定键排序获取事务级锁，保护尚不存在的额度行；重启及不同实例共用额度 |
| Outbox 发布 | `FOR UPDATE OF j SKIP LOCKED`，多个发布器可领取不同任务；确认令牌保护发布状态 |
| Worker 启动 / 完成 | 锁住 Run 和租约行，重复领取只允许一个开始；完成前再次验证状态、截止时间与 fencing token |
| 私有知识 | 按用户保护导入上限和删除/结果提交竞争，保留归属复合外键与提交前来源再授权 |
| 过期配额 | Worker 每次维护最多清理两类各 1000 行，跳过其他事务锁住的行 |

准入锁只覆盖短接单事务，接单决策仍有串行开销。Outbox 与消费去重提供至少一次投递下的幂等处理；数据库与 RabbitMQ 之间没有分布式事务。共享模型额度、用量账本和检查点恢复见 [运行时说明](AGENT_RUNTIME.md)。

## 旧数据迁移

迁移工具支持迁移记录完整的 `0006`、`0007`、`0008` 或 `0009` SQLite 快照。快照必须通过完整性和外键检查，且没有 queued/running 任务；目标库必须为空。

1. 构建新镜像，暂停前端入口，等未完成任务归零，再停止 API / Worker；保留所有数据卷。
2. 用 SQLite backup API 生成最终一致性快照。不要在运行时只复制 `.db` 主文件而忽略 WAL。以下示例在服务停止后运行，备份名应按实际时间调整，已存在时会拒绝覆盖：

```powershell
@'
import sqlite3
from pathlib import Path
path = Path('/app/data/backups/pre-postgres.db')
path.parent.mkdir(exist_ok=True)
assert not path.exists()
with sqlite3.connect('/app/data/gomate.db') as source, sqlite3.connect(path) as target:
    source.backup(target)
    assert target.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
'@ | docker compose run --rm --no-deps -T backend python -
```

3. 配置 PostgreSQL，先启动它，再检查、导入、复核：

```powershell
docker compose up -d --no-deps --wait postgres
docker compose run --rm --no-deps -T backend python -m app.db.transfer --source /app/data/backups/pre-postgres.db
docker compose run --rm --no-deps -T backend python -m app.db.transfer --source /app/data/backups/pre-postgres.db --apply
docker compose run --rm --no-deps -T backend python -m app.db.transfer --source /app/data/backups/pre-postgres.db --verify
docker compose up -d --no-deps --wait backend worker
docker compose up -d --no-deps --force-recreate --wait frontend
```

不带选项只检查源快照，不连接目标库。`--apply` 按依赖顺序导入快照中的表：`0006` 包含 12 张业务表，`0007` 另含 5 张运行时表，`0008` 再增加 5 张检索表，保留向量、索引任务和检索服务用量。用户、登录凭证摘要、消息、来源、租约、Outbox、观测和额度随快照保留。一次事务提交前逐表比对有序内容 SHA256，不仅比较行数；失败会回滚全部导入数据。相同快照重复导入会先验证原结果；其他非空目标直接拒绝。报告只包含计数和摘要，不输出原文、密码哈希或 Token。

`--verify` 用于恢复写入前验收；有新消息、登录、配额清理等合法写入后，目标已经与旧快照不同，不能再要求旧摘要完全相等。旧 SQLite 保留为切换时点备份；切换后不要让两个库同时接收业务写入。已经产生 PostgreSQL 新数据时，不能直接切回旧 SQLite 而假定新消息会同步回来。

## PostgreSQL 备份与回退

```powershell
docker compose exec -T postgres pg_dump -U gomate_admin -d gomate -Fc -f /tmp/gomate.dump
docker compose cp postgres:/tmp/gomate.dump ./data/gomate.dump
```

通过容器文件复制取出二进制备份，避免旧 PowerShell 管道重编码。备份包含私有数据，存放在忽略的 `data/` 下。恢复前停业务并保留当前库备份，在新空库或隔离恢复环境用 `pg_restore` 验证，再切换连接；不要直接覆盖正在写入的库。角色需要通过初始化脚本或单独的角色备份恢复。不要执行 `docker compose down -v`。

## 评测与证据

普通 `pytest` 继续验证 SQLite；额外的 PostgreSQL 用例必须显式指定独立测试库：

```powershell
$env:GOMATE_TEST_POSTGRES_URL='postgresql://测试账号:测试密码@127.0.0.1:5432/gomate_test'
$env:GOMATE_EVAL_POSTGRES_URL=$env:GOMATE_TEST_POSTGRES_URL
python -m pytest tests/postgres
python -m eval.runner --mode mock --database postgresql --split dev --output-dir eval/reports/postgres-dev
python -m eval.runner --mode mock --database postgresql --split test --output-dir eval/reports/postgres-test
python -m eval.security_runner --mode mock --database postgresql --output-dir eval/reports/postgres-security
```

测试和评测每次创建随机隔离 schema，结束后清理，不使用应用的 `DATABASE_URL`。未设置 PostgreSQL 测试 URL 时，对应用例跳过。功能数据集及模拟评测范围见 [评测指南](../eval/README.md)。

`python -m scripts.smoke_queue_postgres` 还需要独立测试 RabbitMQ 配置，覆盖独立 Worker、API 重启、重复投递与结果恢复；不要对业务 broker 运行。CI 使用 PostgreSQL / RabbitMQ 服务执行相应用例，并上传评测报告。

历史测试结果见 [PostgreSQL 测试记录](../eval/POSTGRES_BASELINE.md)。实现依据：[Psycopg 连接池](https://www.psycopg.org/psycopg3/docs/advanced/pool.html)、[PostgreSQL 事务锁](https://www.postgresql.org/docs/17/explicit-locking.html)、[SKIP LOCKED](https://www.postgresql.org/docs/17/sql-select.html)。

`0007_agent_runtime.sql` 保存节点检查点、模型用量、共享额度、对账审计和熔断状态。`0008_hybrid_retrieval.sql` 增加倒排、向量及索引任务，默认不要求安装 pgvector 扩展。升级流程、金额单位及恢复语义见 [执行架构说明](AGENT_RUNTIME.md)，可选原生向量部署见 [RAG 文档](RAG.md)。

`0009_knowledge_summaries.sql` 为资料增加短摘要及摘要算法版本。新资料同步生成本地摘要，旧资料由后台逐份补齐；不需要额外模型 Key，删除资料同时清理摘要。升级后 Supervisor 根据授权摘要按需触发检索。
