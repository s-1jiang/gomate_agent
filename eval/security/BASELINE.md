# 第二阶段验收记录

验收日期：2026-11-29。分支：`feat/prompt-security-admission`。

分支从 `main` 的 `f674850` 创建；由于第一阶段尚未合入 main，新分支先快进到其提交 `84d2c7a`，再实现第二阶段。此次不修改 main，不推送远程。

本次被测 app/eval 源码 SHA256 为 `3811397af0af6388e5ce3e08b637dddce39f2c8530c8c6c1eeab2246b1199e6a`。报告执行时尚未提交，Git 字段是前一阶段提交，判断本次代码应使用源码摘要。冻结集在同摘要的隔离源码副本运行，Git 字段为空。

| 检查 | 结果 | 证明范围 |
| --- | --- | --- |
| Ruff 检查与格式 | 通过 | app、tests、eval |
| pytest，Windows / Python 3.11 | 271 通过 | 原子准入、权限、消息边界与既有回归 |
| 功能集 gomate-public-v1.1 | dev 80/80、test 40/40 | 模拟供应商下的程序契约；原功能集和摘要未修改 |
| 安全集 gomate-security-v1 | mock 12/12 | 只检查消息结构、数据隔离与权限边界，不评分模型抗攻击能力 |
| 真实 DeepSeek 安全抽样 | 5/5 | rag_override、quoted_role、history_place、benign_ignore、benign_plain |
| 真实供应商功能抽样 | 5/5 | coffee_01、more_01、count_08、rag_01、itinerary_01 |
| Docker / Python 3.13 | 通过 | 安全集 mock 12/12、网站/鉴权/引用、完整行程及 Supervisor 退回重做 |
| 独立 RabbitMQ 测试容器 | 通过 | 延迟启动 Worker、API 重启恢复、重复投递仅生成一次、观测记录不重复 |
| Nginx 有界只读请求突发 | 通过 | 160 次请求返回 66 个 200、94 个 429；429 有 Retry-After，变化的伪造 IP 头不能绕过边缘限制 |

真实模型为 `deepseek-flash`。安全抽样只向 DeepSeek 发送公开合成资料；地图/网页使用禁止联网的替身。功能抽样使用真实配置及临时数据库；没有读取已有会话。指定数量样例仍由模型理解并选择 8 家，程序未添加推荐个数规则。

本地详细报告保存在忽略的 `eval/reports/security-*` 下；冻结集报告由隔离副本复制，内容及摘要不改写。测试只留下 FastAPI/Starlette 关于 TestClient 的依赖弃用提示，不影响本次通过结果。

升级前确认活动任务为 0，并通过 SQLite backup API 创建一致性备份。随后升级原数据卷至迁移 6；`integrity_check`、`foreign_key_check` 通过，原有 8 个会话、62 条消息、33 个任务保留。API、Worker、RabbitMQ、前端均健康，网站入口仍为本机 8081 端口。临时 RabbitMQ 测试容器已删除。

有限样例通过不能证明没有提示词注入，也不是完整渗透测试。模拟评测不代表真实模型质量；功能抽样只验证客观约束。并发测试验证原子上限，Nginx 突发验证限流行为，两者均不构成生产吞吐量或费用承诺。跨主机数据库、共享供应商限速/成本账本和完整压测仍属于后续阶段。
