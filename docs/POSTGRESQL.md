# 第三阶段：PostgreSQL 与跨实例事务

`DATABASE_URL` 非空时 API 和 Worker 使用 PostgreSQL；为空时继续使用 `DATABASE_PATH` 的 SQLite。HTTP 接口、用户隔离、消息幂等和推荐逻辑保持一致。本阶段没有设置推荐数量规则。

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
- PostgreSQL 使用专用的 `app/db/postgres_migrations/0001—0006`，事务级迁移锁防止多实例同时执行 DDL；版本与内容摘要一起保存。已应用文件内容变化会拒绝启动，后续升级应追加迁移。epoch 时间使用 DOUBLE PRECISION，避免 REAL 的单精度损坏截止时间。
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

准入锁只覆盖短接单事务，不跨模型执行持有；它仍是接单决策的串行点，不应据此宣称无限扩展。Outbox 与消费去重减少重复执行，但数据库与 RabbitMQ 不组成“恰好一次”分布式事务。供应商限速、持久化费用账本和中途工作流恢复仍属于后续阶段。

## 旧数据迁移

迁移工具只接受版本 0001—0006 齐全、完整性/外键检查通过且没有 queued/running 任务的 SQLite 快照。它只向空目标导入，不提供覆盖参数。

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

不带选项只检查源快照，不连接目标库。`--apply` 按依赖顺序导入 12 张业务表，包括用户 ID、密码哈希、登录 Token 摘要、来源 JSON、租约、Outbox、观测和额度。一次事务提交前逐表比对有序内容 SHA256，不仅比较行数；失败会回滚全部导入数据。相同快照重复导入会先验证原结果；其他非空目标直接拒绝。报告只包含计数和摘要，不输出原文、密码哈希或 Token。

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

测试和评测每次创建随机隔离 schema，并在结束后删除自己创建的 schema，不使用应用的 `DATABASE_URL`。未显式设置 PostgreSQL 测试 URL 时，对应用例跳过；模拟模式只检查程序契约，不证明模型推荐质量或生产吞吐量。功能数据集保持 gomate-public-v1.1，未修改冻结测试文件。

`python -m scripts.smoke_queue_postgres` 还需要独立测试 RabbitMQ 配置，覆盖独立 Worker、API 重启、重复投递与结果恢复；不要对业务 broker 运行。CI 新增真实 PostgreSQL / RabbitMQ 服务和独立报告 artifact；远程运行结果以实际 GitHub Actions 为准。

本次验收见 [第三阶段验收记录](../eval/POSTGRES_BASELINE.md)。实现依据：[Psycopg 连接池](https://www.psycopg.org/psycopg3/docs/advanced/pool.html)、[PostgreSQL 事务锁](https://www.postgresql.org/docs/17/explicit-locking.html)、[SKIP LOCKED](https://www.postgresql.org/docs/17/sql-select.html)。

后续执行架构增强新增 `0007_agent_runtime.sql`，保存节点检查点、模型用量、共享额度、对账审计和熔断状态；旧迁移文件保持不变。SQLite 导入支持原 `0006` 快照与包含运行时表的 `0007` 快照，目标仍须为空库，旧快照只核对其已有列。升级、金额单位及恢复边界见 [执行架构说明](AGENT_RUNTIME.md)。
