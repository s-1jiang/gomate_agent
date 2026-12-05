# 场景评测

`gomate-public-v1.2` 包含 120 条公开场景：开发集 80 条、冻结测试集 40 条。十类场景分别为普通问答、缺少位置、咖啡馆推荐、其他地点、多校区周边、多轮追加、明确数量、完整行程、私有资料引用和供应商/模型故障。每类按 8/4 划分，场景 ID 不重叠。

```powershell
python -m eval.runner --mode mock --split dev --output-dir eval/reports/dev
python -m eval.runner --mode mock --split test --output-dir eval/reports/test
```

模拟模式使用临时 SQLite 和固定的虚构供应商资料，不请求外网、不读现有用户会话。模拟模型按独立 fixture 脚本返回结构化结果，不读取评分期望；它验证程序的编排、来源、数量保留、时间校验和错误处理契约，不代表 DeepSeek 的实际推荐质量。

真实评测读取当前供应商配置，访问真实 API 并消耗额度；同样只使用临时数据库与公开场景。建议先选择少量开发集样例：

```powershell
python -m eval.runner --mode live --split dev --case-id coffee_01 --case-id more_01 --output-dir eval/reports/live
```

真实模式跳过需要注入故障的模拟场景，并单独报告跳过数量。真实结果只代表对应场景的客观约束检查，不是主观满意度、事实蕴含准确率或并发容量测试。

每次执行输出 `report.json` 和 `report.md`，包含模式、数据集版本/摘要、代码摘要、Git 提交、模型、逐场景检查、业务结果、错误分类、P50/P95、模型调用及供应商操作信息。报告不包含提示词、完整回答、凭证或供应商原始响应；生成报告不纳入 Git。

默认通过率门槛为 1，可用 `--min-pass-rate 0.9` 显式调整；低于门槛或全部场景被跳过时返回非零退出码。模拟开发集作为 CI 回归门禁，报告通过 CI artifact 保存。`--limit` 限制场景数，`--case-id` 可重复指定。

`datasets/manifest.json` 记录数据集 SHA256，读取时校验摘要和数量。数据集修改时一并更新版本及清单。开发集用于调参，冻结测试集用于独立验收；评测样例与在线知识库分开保存。

v1.1 的追加推荐评分检查是否补充新地点；用户明确要求“不重复”时再检查全部不重复，明确数量时按该数量评分。比较历史结果时需使用相同版本及评分口径。

v1.2 随部分交付协议更新开发集 failure_11：路线服务不可用时要求保留至少一处已查地点、标记 partial 和缺项，禁止发布未核实时间表或伪造候选。冻结测试集内容不变。新评分同时检查候选来源、缺项说明及未填入虚构停留时长，不将 partial 算作完整行程成功。

运行器在临时应用中使用 inline 模式。默认 SQLite；显式 `--database postgresql` 使用 `GOMATE_EVAL_POSTGRES_URL` 的随机隔离 schema，配置见 [数据库文档](../docs/POSTGRESQL.md)。报告耗时包含实际调用和 API 检查，不包含生产队列等待或并发压力；模拟 Token 来自 fixture。完整口径见 [指标说明](../docs/EVALUATION_AND_METRICS.md)。

独立的文档级检索基线见 [RAG 评测](../docs/RAG.md)，使用公开虚构资料，支持 BM25 与真实混合检索对照。

功能场景运行器在临时配置中提高入口频率额度，避免连续场景被限流干扰；入口默认额度由独立准入测试验证。安全集另见 `python -m eval.security_runner --mode mock` 与 [安全说明](../docs/SECURITY_PHASE2.md)，不修改或混入冻结功能测试集。
