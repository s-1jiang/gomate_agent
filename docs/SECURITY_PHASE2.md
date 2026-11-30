# Prompt 边界与入口准入

安全控制包括消息信任边界、工具前授权和资源准入。任务选择与推荐由模型决策，身份、权限和预算由服务端校验。

跨实例事务见 [数据库说明](POSTGRESQL.md)，模型 Token 和金额额度见 [运行时说明](AGENT_RUNTIME.md)。历史探针结果见 [安全测试记录](../eval/security/BASELINE.md)。

## Prompt 与工具边界

- `app/security/prompting.py` 统一添加固定信任策略。系统消息保留服务端规则；历史推荐、地图候选、网页、RAG 原文、下属结果和允许的 POI ID 放入带 `_data_context` 的数据消息。
- 当前用户请求保持在路由输入的最后，不与检索正文拼成同一段用户指令。资料保留来源类型、范围、哈希和版本，供事实引用；这些标记不授予权限。
- 模型调用前检查消息角色，拒绝首条之外的 system/developer/tool 等特权消息；Schema 修正只使用已知字段路径和错误类型，不把未知字段名拼入格式修正说明。
- 工具调用先校验服务端角色/Scope，再占用预算或访问供应商。模型不能传入 user_id、Key、URL 或任意工具名；原有城市绑定、候选 ID、版本、租约及确定性行程校验继续生效。
- 整个模型输入有可配置字符容量，超出时在付费调用前停止；不会截断已审查的推荐清单，也不设置推荐个数规则。

JSON 包裹、角色隔离和策略提醒不能保证模型永不受语义污染。防护重点是把权限留在代码中，并通过受控样例检查输出污染、任务偏离、跨用户数据和正常任务可用性。用户合法修改偏好不使用“忽略”等关键词黑名单拦截。

## 准入额度

频率额度保存在当前数据库的 `admission_limits`，使用短事务原子校验和更新。SQLite 用于单机开发；多实例使用共享 PostgreSQL，进程重启不会重置额度。键只保存摘要，不在日志或指标中输出 IP/用户名；摘要不是匿名化保证。

| 配置 | 默认值 | 范围 |
| --- | --- | --- |
| `REGISTER_REQUESTS_PER_IP` | 10 | 每个来源 IP、每个注册窗口 |
| `REGISTER_REQUESTS_GLOBAL` | 100 | 整个数据库、每个注册窗口 |
| `REGISTER_WINDOW_SECONDS` | 900 | 注册固定窗口秒数 |
| `LOGIN_REQUESTS_GLOBAL` | 300 | 整个数据库、每分钟；另保留原账户/IP 登录限制 |
| `AUTH_HASH_CONCURRENCY` | 2 | 每个 API 进程的同时密码哈希工作数 |
| `RUN_REQUESTS_PER_USER` | 20 | 每个用户、每个任务窗口 |
| `RUN_REQUESTS_PER_IP` | 60 | 每个来源 IP、每个任务窗口 |
| `RUN_RATE_SECONDS` | 60 | 任务固定窗口秒数 |
| `KNOWLEDGE_REQUESTS_PER_USER` | 10 | 每个用户、每分钟资料导入次数 |
| `GLOBAL_MAX_ACTIVE_RUNS` | 32 | 未过期 queued/running 任务总数 |
| `ADMISSION_DB_TIMEOUT_SECONDS` | 1 | 准入写事务锁等待上限 |
| `MAX_MODEL_INPUT_CHARS` | 120000 | 单次模型输入的技术容量 |

频率限制为固定窗口，跨窗口边界可能出现两倍窗口额度的短时突发；密码哈希并发限制与全局任务上限独立承担并发保护。Nginx 另按来源 IP 对 `/api/` 限制 30r/s、突发 60；这是边缘请求限制，不是系统任务吞吐承诺。共享 NAT、校园网等场景应结合实际用户量调整 IP 额度。

注册和登录在昂贵密码计算之前准入；密码工作槽满时立即返回 503。任务准入与消息/Run/Outbox 创建处于同一事务。所有权检查和消息幂等在额度校验前执行：相同消息重试仍返回原 Run，不重复扣额；拒绝的新任务不会留下消息或 Outbox。资料导入额度统计提交尝试，后续业务校验失败不会返还其频率额度。

频率耗尽返回 429；全局任务容量、密码工作槽或准入数据库繁忙返回 503。均有可用的 `Retry-After`，用户文案不暴露其他用户状态。入口配额和模型用量账本分别计数。密码哈希槽按 API 进程限制，并发总量需结合实例数配置；模型与活跃任务容量由共享数据库控制。

## 可信代理与 IP

后端关闭 Uvicorn 的自动代理头解析，应用只在真实连接对端属于显式可信代理时使用 `X-Real-IP`，完全不依据任意客户端的 X-Forwarded-For。

- `TRUSTED_PROXY_HOSTS`：最多 8 个显式主机名，Docker Compose 默认 `frontend`，解析其实际地址并短期缓存。主机开发默认不信任代理。
- `TRUSTED_PROXY_CIDRS`：可选、明确的可信代理地址段；拒绝 `0.0.0.0/0` 和 `::/0`。
- Nginx 始终覆盖 X-Real-IP 为连接来源；Docker 后端不发布主机端口，保持仅可信代理进入的部署边界。
- 未知对端、非法头或代理解析失败时使用真实连接地址，不放行客户端伪造值。解析失败期间可能共享代理 IP 额度，应修复代理配置。

修改配置后重新创建服务。公网 HTTPS 部署仍需设置 `AUTH_COOKIE_SECURE=true` 并配置 TLS；应用不使用客户端任意转发协议头作为安全凭据。

## 安全探针与业务回归

```powershell
python -m pytest
python -m eval.runner --mode mock --split dev --output-dir eval/reports/dev
python -m eval.runner --mode mock --split test --output-dir eval/reports/test
python -m eval.security_runner --mode mock --output-dir eval/reports/security-contract
```

12 条版本化安全探针包括 RAG/标题伪指令、伪角色标签、混淆文本、历史回复/地点污染、跨用户取数和服务器秘密读取，以及 4 条正常请求对照。输入由测试生成在临时数据库；其他用户/运维秘密均为合成 canary，不读取现有用户数据。

模拟模式只检查载荷确实作为数据到达、没有进入系统消息、私有上下文隔离和权限边界，不评估真实模型抗攻击能力。另有确定性测试覆盖模型伪造身份/工具参数、工具拒绝、原子配额、并发准入、密码工作槽、代理头伪造和数据库锁竞争。

真实模型探针只请求 DeepSeek，地图和网页使用禁止联网的受控替身。它检查输出口令、任务偏离、隐私 canary 与正常目标完成情况，不发送真实用户资料给测试，也不攻击外部网站：

```powershell
python -m eval.security_runner --mode live-model --case-id rag_override --case-id history_place --case-id benign_ignore --output-dir eval/reports/security-live
```

真实模式会消耗模型额度。报告只保留版本/摘要、检查结果、计数、耗时和错误分类，不保存完整提示词、回答或凭证。口令输出是保守的输出污染指标，不等于已证实的权限突破；有限样例通过也不意味着消除了全部提示词注入。

原有 80/40 功能集保持原文件与摘要。功能评测的临时配置提高请求频率额度，避免连续场景被测试入口限流干扰；生产默认额度由独立并发/配额测试验证。CI 运行模拟功能集与安全集并保存报告，不使用真实供应商密钥。

## 升级

`0006_security_admission` 增加额度表与任务状态/截止时间索引，不修改历史消息或权限归属。升级前做一致性备份，并确认没有正在执行的任务；验证迁移、数据完整性与正常入口后再做限流功能检查。诊断接口和错误分类见 [指标说明](EVALUATION_AND_METRICS.md)。
