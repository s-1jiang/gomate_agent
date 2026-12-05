# 混合检索

私有知识库采用 BM25 关键词召回与向量召回，经 RRF 融合后调用重排模型，最终将最多 5 个片段提供给回答模型。Word（DOCX）先提取正文供用户确认，再与 TXT / Markdown 一样分块和索引，导入说明见 [聊天与来源](CHAT_AND_RAG.md)。用户和会话权限在召回、外部请求和结果使用时校验，来源使用 `[R1]` 等标签。

聊天按需检索：每份资料保存时生成本地抽取式短摘要；Supervisor 在现有路由调用中结合摘要目录决定 `knowledge_needed`。目录只读授权元数据，不执行关键词或向量检索；跳过时不调用任何检索供应商。需要时检索原文，再进行回答或任务分发。摘要只用于相关性判断，不生成 R 来源，不替代原文证据。

## 数据流程

```mermaid
flowchart TD
    Upload[TXT / Markdown] --> Chunk[分块与来源行号]
    Upload --> Summary[本地抽取摘要]
    Chunk --> BM25[(关键词倒排记录)]
    Chunk --> Job[持久化索引任务]
    Job --> Embedding[硅基流动 Embedding]
    Embedding --> Dense[(向量与模型版本)]
    Query[当前会话查询] --> Gate[Supervisor 根据授权摘要判断]
    Summary --> Gate
    Gate -->|需要原文| ACL[用户与会话过滤]
    Gate -->|不需要| Direct[普通回答或专家任务]
    ACL --> BM25
    ACL --> QueryEmbedding[查询向量]
    QueryEmbedding --> Dense
    BM25 --> RRF[RRF 融合]
    Dense --> RRF
    RRF --> Rerank[重排]
    Rerank --> Evidence[重新校验来源 / Top K]
    Evidence --> Answer[DeepSeek 回答与引用]
```

### 关键词召回

中文按相邻双字、英文按单词建立倒排记录，BM25 使用 `k1=1.2`、`b=0.75`。词频、文档频率和长度统计只使用当前用户可见的分块，避免其他用户或其他会话的资料影响排序。查询最多使用 256 个词项。

新资料在入库事务内建立关键词索引，提交后即可使用。旧资料首次查询时分批补齐倒排记录；正常查询读取索引，不重新扫描全部正文计算词频。

### 向量召回

默认模型为 `BAAI/bge-m3`，维度 `1024`。标题与片段正文一起编码，向量校验维度、有限数值与非零范数后归一化。每个索引配置按服务地址、模型、维度和输入格式生成 profile，查询不会混用其他 profile 的向量。

向量后台任务按批持久化，队列模式由 Worker 处理，inline 开发由 API 处理。领取和写回受租约及 fencing token 约束，已完成批次保留。旧资料、模型变更和失败任务可通过知识库页面的“准备语义检索”或“重新处理资料”触发。

未配置 Key、向量未就绪或服务异常时保留 BM25。部分资料已索引时，向量侧使用已就绪片段，诊断返回覆盖数量。权限错误、Run 取消、总预算耗尽及来源变化继续终止任务。

### RRF 与重排

RRF 对两路排名分别累加 `1 / (k + rank)`，排名从 1 开始，默认 `k=60`。同一分块在一个通道只计一次，跨通道按分块 ID 合并；不将 BM25 分数和余弦相似度直接相加。

融合后默认最多取 30 个候选，交给 `BAAI/bge-reranker-v2-m3`。只接受合法且不重复的原始候选下标和有限分数，返回正文不能替换本地资料。重排不可用或响应不合法时保留融合顺序，并记录回退原因。最后重新确认资料可见性，重新编号来源。

RRF 和向量相似度的参考实现见 [pgvector](https://github.com/pgvector/pgvector) 与 [RRF 公式](https://www.elastic.co/docs/reference/elasticsearch/rest-apis/reciprocal-rank-fusion)。

## 配置硅基流动

从 [硅基流动控制台](https://cloud.siliconflow.cn/) 获取 Key，在 `.env` 添加：

```dotenv
RAG_API_KEY=填写你的硅基流动Key
RAG_MODE=hybrid
RAG_PROVIDER_BASE_URL=https://api.siliconflow.cn/v1
RAG_EMBEDDING_MODEL=BAAI/bge-m3
RAG_EMBEDDING_DIMENSIONS=1024
RAG_RERANK_MODEL=BAAI/bge-reranker-v2-m3
RAG_RERANK_ENABLED=true
RAG_VECTOR_BACKEND=exact
```

DeepSeek Key 与此 Key 分开配置。启用后，资料标题、正文分块、查询及重排候选会发送给硅基流动；只处理所属用户的资料，不发送其他会话专属内容。模型是否可用、配额与费用以账户为准。

修改后重新创建 backend 和 worker，再重建 frontend。命令见 [Docker 更新](DOCKER.md)。已有资料需要在知识库页面触发索引；也可调用 `POST /api/v1/knowledge/documents/{id}/index`。新资料会自动排入后台处理，期间关键词检索继续可用。

协议依据：[Embedding API](https://docs.siliconflow.cn/docs/api/embeddings-post)、[Rerank API](https://docs.siliconflow.cn/docs/api/rerank-post)。适配器不自动重试已发出的请求。

## 存储与 pgvector

`RAG_VECTOR_BACKEND=exact` 将归一化向量保存在现有 SQLite/PostgreSQL 中，对授权集合执行精确余弦检索。默认最多读取 2000 个已索引向量，超过后回退 BM25 并记录 `RAG_VECTOR_CAPACITY`；该模式适用于小型知识库。

`pgvector` 模式将排序放到 PostgreSQL。现有 Compose 的 `postgres:17-alpine` 没有预装扩展；需要先准备安装了兼容 pgvector 的 PostgreSQL 17 实例，由管理员在应用数据库执行 `CREATE EXTENSION vector WITH SCHEMA public`。更换数据库发行版时采用备份恢复迁移，保留旧卷，不直接复用跨发行版的数据目录。

扩展就绪后，运行预览与应用：

```powershell
docker compose exec -T backend python -m app.retrieval.vector
docker compose exec -T backend python -m app.retrieval.vector --apply
```

命令为应用表增加原生向量列，并从已有 JSON 向量回填。完成后设置 `RAG_VECTOR_BACKEND=pgvector` 并重建 backend/worker。默认在授权集合内进行精确排名。

较大集合可显式建立 HNSW 并启用近似检索：

```powershell
docker compose exec -T backend python -m app.retrieval.vector --apply --hnsw
```

再设置 `RAG_PGVECTOR_APPROXIMATE=true`。该模式要求支持 iterative scan 的 pgvector 版本，CI 使用 `0.8.7`，查询启用 `strict_order`，继续保留 SQL 权限条件。近似索引可能降低召回，需在实际资料与权限分布上评测；高过滤比例尤其需要关注。当前 HNSW 建立命令支持最多 2000 维。

## 额度、恢复和诊断

| 配置 | 默认值 | 含义 |
| --- | --- | --- |
| `RAG_LEXICAL_CANDIDATES` / `RAG_DENSE_CANDIDATES` | 30 / 30 | 两路候选窗口 |
| `RAG_RRF_K` | 60 | RRF 排名常数 |
| `RAG_RERANK_CANDIDATES` | 30 | 重排候选上限 |
| `RAG_MIN_COSINE` | 0.15 | 向量最低相似度，需按业务评测调整 |
| `RAG_MIN_RERANK_SCORE` | 0 | 重排最低分数 |
| `RAG_EMBEDDING_BATCH_SIZE` | 16 | 后台每批分块数 |
| `RAG_TIMEOUT_SECONDS` | 10 | 单次供应商请求超时 |
| `RAG_GLOBAL_CONCURRENCY` | 4 | 跨 API/Worker 的共享请求租约 |
| `RAG_REQUESTS_PER_MINUTE` | 120 | 共享固定分钟窗口请求数 |
| `RAG_USER_DAILY_INPUT_LIMIT` | 2000000 | 用户 UTC 日输入额度 |
| `RAG_GLOBAL_DAILY_INPUT_LIMIT` | 20000000 | 全局 UTC 日输入额度 |
| `RAG_SEARCH_REQUESTS_PER_USER` | 60 | 用户每分钟诊断检索请求数 |

输入额度按 UTF-8 字节数加封装余量预留，有合法 usage 时按实际 Token 结算；它是独立于 DeepSeek 的保守用量分配，不是货币账单。未知用量保留额度，已发送但未确认结果的索引任务停止自动重试；手动重新处理可能产生额外费用。账本仅保存用户 ID、操作、用量和错误码，删除资料不退还已发生的用量。

对话查询中的 Embedding 与重排同时消耗原 Run 的 external 预算，并遵守取消和截止时间。完整检索结果作为私有检查点保存，恢复时复用并再次授权；检索配置改变后拒绝复用旧执行。

- `POST /api/v1/knowledge/search`：兼容的来源列表。
- `POST /api/v1/knowledge/search/details`：来源及 BM25/向量数量、覆盖情况、RRF 参数、重排状态和回退原因。
- `GET /api/v1/runs/{id}/retrieval`：归属用户的该轮检索诊断。
- `GET /api/v1/knowledge/documents`：返回当前 profile 的索引处理状态。

来源保留各通道排名、RRF 分数和重排分数；正常聊天页面继续显示资料来源与原文，不展示内部检索说明。引用标记只证明使用了哪份资料，语义支持程度仍需评测。

迁移 `0008` 增加倒排记录、向量、索引任务和检索服务用量表。旧 SQLite `0006/0007` 与新 `0008` 快照均支持导入，迁移会保留已有向量及用量账本；原生 pgvector 列可从 JSON 再次回填。迁移前应停止索引任务并备份，步骤见 [数据库文档](POSTGRESQL.md)。

## 检索评测

`eval/retrieval/cases.json` 包含独立编写的虚构资料与 12 条带相关文档标注的查询。检索评测使用临时数据库，输出 Hit@K、Recall@K 和 MRR，不使用现有用户资料：

```powershell
python -m eval.retrieval_runner --mode lexical --k 3 --output-dir eval/reports/retrieval-lexical
python -m eval.retrieval_runner --mode hybrid --k 3 --output-dir eval/reports/retrieval-hybrid
```

第二条命令需要真实 Key，会产生 Embedding 和重排费用。报告应结合逐条回退状态判断哪些查询实际使用了混合检索。该小数据集用于回归和对照，不能外推生产效果。
