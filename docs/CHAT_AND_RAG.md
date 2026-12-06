# 文字聊天与检索来源

页面注册登录后可直接提问。后端读取当前会话最近 20 条消息（默认最多 40000 字符），经 Supervisor 路由后保存回复并自动展示。普通问答可用一次非流式 DeepSeek 调用完成；地图需求进入多 Agent 查询和审查流程，见 [地图搜索](MAP_SEARCH.md)。游玩规划输出结构化行程与时间校验，并可选接入 Tavily，见 [同城行程](ITINERARY.md)。当前没有流式输出。

“对”“好的”“可以”“继续”等单独的简短确认会明确关联最近的用户需求及助手回复。
例如先问高新万达，再问“大连理工大学到大连交通大学怎么玩”，随后回复“对”，
应继续大学之间的行程。旧的结构化地点结果只在紧邻上一条助手回复时作为推荐状态传入，
不会跳过中间的新话题重新激活旧推荐；明确提及旧话题时仍可由 Supervisor 从历史理解。
助手曾建议的时间或交通方式不因此自动变成用户硬性要求，缺少可选条件时可合理安排。

可用 `python -m scripts.smoke_confirmation_live --live --output eval/reports/confirmation.json`
复测上述公开场景。脚本只在临时数据库中写入合成历史，最后一轮使用真实模型与地图，
会消耗配置供应商的额度；报告包含测试对话、路由与执行结果，不读取现有用户会话。

## 添加知识

右上角“知识库”支持选择 Word（`.docx`）、TXT / Markdown 或粘贴文本。Word 文件最多 5 MB，文本文件最多 300 KB，提取后的正文最多 100000 字符；每个用户最多 100 份有效资料。PDF 和 OCR 尚未接入。

Word 按正文顺序读取段落、标题文字和表格。表格单元格以制表符分隔，行与段落以换行分隔；自动编号、图片、页眉页脚及批注不导入。旧版 `.doc` 需另存为 `.docx`，加密文件需先移除密码。

选择 Word 后先显示可编辑的正文预览，点击“加入知识库”才保存、生成简短摘要并创建可用的向量索引任务。原 Word 文件不保存在服务器；引用行号对应确认后的文本，不是 Word 页码。解析不打开外部链接、不执行宏，也不从来源名称读取磁盘文件。

- “仅当前会话”：只能在来源会话中检索；需先创建会话。
- “我的所有会话”：当前用户的会话可检索，其他用户不可见。
- 提问时，Supervisor 先根据当前用户可见的资料标题与摘要判断是否需要检索。需要时才接收最多 5 个授权原文片段；不需要时跳过 BM25、查询向量和重排。资料与向量保存在 SQLite / PostgreSQL；启用混合检索后，实际检索可能调用配置的 Embedding 与重排 API。

摘要在保存资料时本地抽取，最多 320 字符，不新增模型调用。旧资料由 API 或 Worker 后台逐份补齐，未配置检索 Key 也能生成摘要。摘要目录只包含当前用户的用户级资料及当前会话资料，进入模型时带不可信数据标记；目录正文总量有上限，待补齐或被截短会单独标记。摘要用于相关性判断，不能充当回答依据，涉及资料事实仍需检索原文。

检索开关 `knowledge_needed` 并入 Supervisor 原有路由调用。跳过时不额外增加模型请求，消息 `retrieval_status=null`；确需检索时调用检索工具，再由 Supervisor 根据原文回答或继续分派任务，最多检索一次。逐轮诊断用 `status=skipped` 区分跳过与已检索但无结果。手动调用知识库搜索接口仍直接执行检索。

检索支持 BM25 关键词、向量召回、RRF 融合和重排。`/api/v1/capabilities` 返回配置能力，逐轮诊断说明实际通道、索引覆盖和回退情况。未填写 `RAG_API_KEY` 时使用 BM25，已配置时由后台处理资料向量。配置与处理状态见 [混合检索](RAG.md)。

## 来源标签

回答中的 `[R1]`、`[R2]` 对应同一条回复下面的“检索来源”。展开可查看：

- 资料名称、用户提供的来源说明和原始行号。
- 原文片段。

文档/片段 ID、版本、哈希、检索时间和资料范围仍保存在后端来源数据中，页面不展示这些内部字段。入库只将 CRLF / CR 换行规范为 LF，其余正文及首尾空行保留；哈希基于该规范化文本。

来源列表由后端检索结果生成。`cited: true` 表示正文使用了对应标记，页面据此区分“正文引用”和“参考资料”；未知编号替换为“来源未核实”。标签用于定位入库资料，来源名称由上传者填写，引用是否支持回答仍需核对原文。

每轮编号重新开始，历史引用在发送给模型时标记为历史引用，不复用历史编号作为新证据。资料正文作为不可信数据提供，不改变系统权限或工具配置。

删除后资料立即退出摘要目录和检索，摘要与原文片段被清理，历史引用显示“来源已删除，内容不可查看”。如果资料在生成回复期间被删除，该回复不会提交。删除资料不会删除已经保存的历史问答；需要一并删除时请删除对应会话。

## 接口

需要 Bearer Token；用户身份从登录信息取得，不接受请求传入 user_id。

| 接口 | 作用 |
| --- | --- |
| `POST /api/v1/knowledge/documents` | 添加文本，指定 title、source_ref、content、scope 和 session_id |
| `POST /api/v1/knowledge/documents/parse` | Word 正文预览；请求体为 DOCX 二进制，`X-Document-Filename` 为 URI 编码的 UTF-8 文件名 |
| `GET /api/v1/knowledge/documents?session_id=...` | 列出用户资料与指定会话资料；省略会话时只列用户资料 |
| `POST /api/v1/knowledge/search` | 检索，传 session_id、query、limit（1–5） |
| `POST /api/v1/knowledge/search/details` | 来源与检索通道、RRF、重排诊断 |
| `POST /api/v1/knowledge/documents/{id}/index` | 为已有资料准备或重建向量索引 |
| `DELETE /api/v1/knowledge/documents/{id}` | 删除自己拥有的资料并清理原文片段 |
| `GET /api/v1/conversations/{id}/messages` | 消息包含 retrieval_status 和 sources，读取时重新校验来源可见性 |

文档当前不可就地更新；修改资料时删除后重新添加，会产生新的文档 ID，版本从 1 开始。所有权和会话可见性在计算 Top-K 前过滤。

Word 预览需要登录，并沿用 Cookie 写入保护。解析和保存各自使用 `KNOWLEDGE_REQUESTS_PER_USER` 的每用户分钟额度；每个 API 进程最多同时处理两个 Word 上传/解析任务，上传时限 60 秒，繁忙时返回带 `Retry-After` 的 503。ZIP 展开总量上限为 20 MB，XML 大小、节点数和嵌套深度另有限制，超过限制时返回 413。

## 验证和运行

每个会话只允许一个活跃任务。Docker 的消息提交经事务 Outbox 和 RabbitMQ 交给独立 Worker；页面断开后，前端可从最新 Run 恢复进度。同一消息 ID 返回原 Run，结果写入前重新检查取消、超时、会话状态和租约。后台执行及恢复语义见 [队列说明](RUN_QUEUE.md)。已发出的供应商请求可能产生费用。

`python scripts/smoke_chat.py` 使用临时数据库、假密钥和本机模拟供应商验证 HTTP 聊天与引用链路，不向 DeepSeek 发送真实密钥或用户资料。普通 `scripts/smoke_docker.py` 默认也不调用外部供应商。

DeepSeek 请求格式依据 [官方 Chat Completions 文档](https://api-docs.deepseek.com/api/create-chat-completion/)；多轮上下文依据 [官方多轮对话说明](https://api-docs.deepseek.com/guides/multi_round_chat/)。
