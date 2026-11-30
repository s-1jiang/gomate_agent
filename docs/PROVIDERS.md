# 供应商配置

模型使用 DeepSeek，地点与路线使用高德。Tavily 为可选网页检索来源。供应商响应在后端归一化，前端读取保存后的地点、来源和行程数据。

## DeepSeek

在 `.env` 中填写 `DEEPSEEK_API_KEY`，通过 `DEEPSEEK_MODEL` 选择账户可用型号。适配器位于 `app/integrations/deepseek.py`，默认地址为 `https://api.deepseek.com`，使用 `/chat/completions`。

所有角色共用供应商配置，由服务端分配上下文和工具权限。每次实际调用计入同一个 Run 的模型及外部请求预算，并通过持久网关进行额度预留。共享并发、Token、价格快照和熔断参数见 [运行时配置](AGENT_RUNTIME.md)。

`DEEPSEEK_THINKING` 默认为 `disabled`，可配置为 `enabled`。当前使用非流式响应，最终答案取回答字段，reasoning 内容不返回前端。私有检索接入独立的硅基流动 Embedding 与 Rerank，使用 `RAG_API_KEY`；配置和数据发送范围见 [混合检索](RAG.md)。

### 响应异常

适配器区分空回答、无效响应包、字段不匹配、截断、鉴权、限流与超时。空回答和字段不匹配合计最多补一次格式校正，沿用原预算和截止时间；网络、鉴权、拒答和超长失败不隐式重试。

日志记录固定错误码、Schema 名、已知字段路径和错误类型，过滤提示词、响应原文、密钥及额外字段名。已发送但结果未落库的请求进入未知状态，保留预留额度并停止自动重发。

## 高德

在 [高德控制台](https://console.amap.com/) 创建应用，分别申请以下凭证：

| 配置 | 平台类型与用途 |
| --- | --- |
| `AMAP_WEB_SERVICE_KEY` | Web 服务，后端地点搜索和路线查询 |
| `AMAP_JS_API_KEY` | Web 端 JS API，浏览器地图加载 |
| `AMAP_JS_SECURITY_CODE` | JS 安全密钥，保存在服务端固定代理中 |

Web 服务 Key 与 JS Key 分开使用。JS Key 按部署域名限制；安全密钥通过 `serviceHost` 对应的服务端代理使用，不返回给浏览器。代理只转发必要的 `/v4/map/styles` 到固定高德目标，业务查询仍由工具网关发起。

| 能力 | 实现 |
| --- | --- |
| 关键词与周边搜索 | POI 2.0；周边中心取自已查到的地点，半径 `2000` 米 |
| 位置确认 | 在真实候选中匹配名称、城市与校区；必要时确认重名地点 |
| 步行、公共交通、驾车 | 路径规划 2.0；保留距离、耗时、轨迹与查询时间 |
| 地点详情、天气 | 尚未接入工作流 |

候选池按每页最多 25 条分页，每次查询最多读取 200 条，受 Run 预算约束。最终推荐数量由模型依据用户要求与实际候选判断。公交无路线时可查询受距离约束的真实步行衔接；详见 [行程规划](ITINERARY.md)。

地图数据统一使用 `GCJ02`；距离为整数米，时长为整数秒，未知费用保留 `null`。保留 provider、POI ID、查询时间与来源。HTTP 200 响应仍需校验业务状态码，权限、配额、无结果与临时故障分别处理。

地点、路线和页面地图使用同一份归一化数据。模型不能补造坐标，前端只绘制实际返回的路线片段。完整费用、营业时间和未来交通变化仍需额外核实。

## Tavily

从 [Tavily 控制台](https://app.tavily.com/) 获取 Key，填写 `TAVILY_API_KEY`。`WEB_SEARCH_TIMEOUT_SECONDS` 默认 `12` 秒。

适配器使用固定搜索接口，发送公开的城市和地点关键词，不发送私有资料、完整会话、住址或用户身份。网页片段保留链接、标题、查询时间和对应地点，作为不可信资料提供给模型。

未配置或可选检索失败时继续提供建议，开放与预约信息保留出发前核实提醒。预算耗尽、取消和 Run 超时仍会终止任务。接口细节与显示方式见 [行程来源](ITINERARY.md)。

## 更新与排查

配置只在服务端读取。修改后同时重新创建 backend 与 worker，再重建 frontend；命令见 [Docker 更新](DOCKER.md)。高德权限与配额以账户控制台为准。

通过 `GET /api/v1/agents/capabilities` 查看工具的实现和配置状态，通过归属用户的 Run 诊断接口查看固定错误码。联调脚本及历史结果见 [评测指南](../eval/README.md)。

## 参考

- [DeepSeek API](https://api-docs.deepseek.com/)、[JSON 输出](https://api-docs.deepseek.com/guides/json_mode/)
- [高德 POI 2.0](https://lbs.amap.com/api/webservice/guide/api-advanced/newpoisearch)、[路线规划 2.0](https://lbs.amap.com/api/webservice/guide/api/newroute)
- [JS 安全密钥](https://lbs.amap.com/api/javascript-api-v2/guide/abc/jscode)、[高德错误码](https://lbs.amap.com/api/webservice/guide/tools/info)
