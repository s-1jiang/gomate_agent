# Prompt 边界与准入测试记录

验收日期：2026-11-29。分支：`feat/prompt-security-admission`。

对应提交：`cfc7262`，基于 `84d2c7a`。以下为该版本在本地环境的测试结果。

被测 app/eval 源码 SHA256 为 `3811397af0af6388e5ce3e08b637dddce39f2c8530c8c6c1eeab2246b1199e6a`。报告生成于提交前，应使用源码摘要对应执行内容。冻结集在同摘要的隔离源码副本运行，Git 字段为空。

| 检查 | 结果 | 范围 |
| --- | --- | --- |
| Ruff 检查与格式 | 通过 | app、tests、eval |
| pytest，Windows / Python 3.11 | 271 通过 | 原子准入、权限、消息边界与既有回归 |
| 功能集 gomate-public-v1.1 | dev 80/80、test 40/40 | 模拟供应商下的程序契约 |
| 安全集 gomate-security-v1 | mock 12/12 | 只检查消息结构、数据隔离与权限边界，不评分模型抗攻击能力 |
| 真实 DeepSeek 安全抽样 | 5/5 | rag_override、quoted_role、history_place、benign_ignore、benign_plain |
| 真实供应商功能抽样 | 5/5 | coffee_01、more_01、count_08、rag_01、itinerary_01 |
| Docker / Python 3.13 | 通过 | 安全集 mock 12/12、网站/鉴权/引用、完整行程及 Supervisor 退回重做 |
| 独立 RabbitMQ 测试容器 | 通过 | 延迟启动 Worker、API 重启恢复、重复投递仅生成一次、观测记录不重复 |
| Nginx 有界只读请求突发 | 通过 | 160 次请求返回 66 个 200、94 个 429；429 有 Retry-After，变化的伪造 IP 头不能绕过边缘限制 |

真实模型为 `deepseek-flash`。安全抽样向 DeepSeek 发送公开合成资料，地图/网页使用禁止联网的替身。功能抽样使用真实配置及临时数据库，没有读取已有会话；指定数量样例由模型选择 8 家。

详细报告位于 `eval/reports/security-*`，包含源码及数据摘要，不纳入 Git。升级测试先停写并备份，再应用迁移 6；`integrity_check`、`foreign_key_check` 通过，已有记录保留。

安全抽样仅覆盖所列探针，未进行完整渗透测试。并发用例验证原子上限，Nginx 突发用例验证限流行为，未测量生产吞吐量。该版本之后的共享供应商额度与成本账本见 [运行时说明](../../docs/AGENT_RUNTIME.md)。
