# P2 体验面报告（2027-01-01，追加式）

> 基线：`57ee9d3`（484 passed，P0+P1 完成）。三批逐项落地、逐批
> 全量测试后推送。不改上游文件、不改端口签名、不改记忆算法参数；
> SQL 只在 `livingmemory/storage/**`、faiss 只在
> `livingmemory/vector/**`。示例数据全部虚构。

## 1. 独立版 Web UI 可编辑

- Dashboard 从只读升级为可编辑（`livingmemory/dashboard.py`）：
  记忆增删改、搜索、图谱视图。轻量实现取舍：纯 stdlib 服务端渲染
  HTML 表单 + 内联 SVG 图谱，**不引前端框架、无 JS bundle**；
  代价是整页刷新而非 SPA 交互，换来零构建、零新增依赖、CSP
  `default-src 'none'` 不变。
- 简易/极客双模式（与 setup/settings 同词汇，默认跟随
  `lm-config.json` 的 mode，`?mode=` 可切换）：简易只露搜索、新增、
  编辑文本、归档/删除、图谱概要；极客另有 Health/统计表、
  route/k 召回诊断、importance/topics/status 编辑、批量归档/删除、
  图谱节点/边表、跨域审计入口。模式是展示偏好不是权限边界：
  服务端按模式校验字段（简易模式提交极客字段直接 400），危险操作
  两模式同等确认。
- 危险操作二次确认 + 服务端校验：删除/归档（单条与批量）必须带
  `confirm=DELETE:<id,...>` / `ARCHIVE:<id,...>` 精确口令，批量另需
  `confirm_count`；HTML 流程先渲染确认页（列出将受影响的记忆），
  第二次提交才执行；status 改动同理需 `STATUS:<id>`。文本长度、
  importance 范围、topics 条数/长度、批量上限 50、body 上限均
  服务端校验，确认缺失/错误时什么都不改。
- 权限按 grant/namespace 隔离：HTTP 挂载时 Dashboard 拿到
  AuthMiddleware 解析出的真实 identity，读需 `can_read`、写需
  `can_write`（按请求 namespace），引擎内再按记忆自身 space 复核；
  伪造「可写 namespace + 他人 id」回 404 且不改数据，批量含跨域
  id 时整批不执行。无 identity 时走 `authorize`/`authorize_write`
  钩子，无写钩子默认拒绝写入（不从读权限推导写权限）。
  AuthMiddleware 对 dashboard/settings 请求补了限流（POST 按写、
  其余按读），此前只有 MCP tools/call 被限流。
- 图谱视图：`storage/graph_store.graph_snapshot`（SQL 在 storage
  层）按源文档 `space_id` 收口返回节点/边，`/api/graph` JSON +
  页面 SVG（环形布局、确定性、无 JS）；极客模式另有节点/边表。
- API：`POST /api/memories`（201）、`/api/memories/update`、
  `/api/memories/delete`、`/api/memories/archive`，表单版
  `POST /memories*`（303 回列表）；`GET /api/memory` 详情
  （极客模式透出白名单 metadata 子集）。
- 测试：`tests_new/mcp/test_dashboard_edit.py` 新增 9 项（CRUD、
  写权限隔离、模式字段门控、status/删除/归档确认、批量确认与
  跨域整批拒绝、服务端校验、图谱 namespace 收口、页面双模式冒烟
  + 表单两步删除、钩子授权 + ASGI POST）；旧只读测试同步更新
  （默认简易模式、写默认拒绝、示例改虚构）。

未达/限制：

- 浏览器直接打开仍需能带 Bearer token 的通道（扩展/反代注入）；
  本模块不做 cookie 登录（与既有鉴权模型一致，未在本批引入会话）。
- 图谱 SVG 为静态环形布局，无拖拽/缩放/力导向；节点上限页面 30、
  API 200。
- 编辑不提供 metadata 原始 JSON 编辑（极客也只给白名单字段），
  避免绕过域/敏感级标签；改标签仍走 MCP/admin 路径。

## 2. 三机 ZeroTier 边界本地模拟验证

- 可重复运行脚本 `scripts/verify_multi_agent_boundary.py`
  （`--json` / `--db` 可选，失败 exit 1）：单机模拟三台主机共用
  一个服务——code-alpha / code-beta（code）+ chat-gamma（chat），
  各自独立 token、独立 MemoryTools 实例，身份经
  `AuthStore.resolve_sync` 从 token 解析（与 HTTP AuthMiddleware
  同一路径），模板 `code-pair-chat-isolated`。23 项检查全过：
  代码双机原文互通、chat 只得进度投影且实现细节不可见、闲聊流水
  code 侧不可见、secret（code/chat/shared 三种）跨域不可见、
  shared 原文三方互通、直接指定对方 namespace 不绕过投影、
  投影字段白名单+标题/摘要截断、跨域写/删被 grant 拒绝且数据
  未动、跨域审计有投影记录且不含内容、token 吊销即失效、
  伪造 token 被拒。示例全部虚构。
- 测试 `tests_new/mcp/test_multi_agent_simulation.py` 3 项：
  脚本场景全过、CLI 连跑两次可重复、真实 HTTP（uvicorn）三
  token 走 MCP remember/recall（双机原文、chat 投影）+ Dashboard
  同 token 写权限（chat 写 code 403、写 chat 201、无 token 401）。
- **未真机**：ZeroTier 网络本身（成员授权、隧道加密、防火墙、
  跨机延迟/断线重连、三台真实框架客户端配置）未验证。真机步骤
  清单见 `multi-agent-beta.md` 追加节，照单执行后把结果回填。

## 3. 召回延迟优化

热点剖析（本地合成语料，见下口径）：

- BM25 路约 5ms，不是瓶颈；呈现层（evidence 压缩/premise 标注/
  due 浮现门控）本地可忽略（重复查询整路 27ms 里 graph keyword
  占大头）。
- embedding 调用是主导项：hybrid+graph 一次召回要 embed 同一
  query 两次（document vector + graph vector），且两路此前串行，
  等于两次远程调用背靠背。测评口径 mean 1.71s（含 embedding）
  与本地剖析一致指向远程 embedding 耗时，本地无法复现其绝对值。
- graph keyword 的 FTS + 节点匹配各约 19ms 墙钟（单 aiosqlite
  连接串行化，并行发查询不降墙钟）；graph vector 每查全量拉
  in-scope entries 的 content/metadata（600 条约 9ms，ids-only
  约 1ms）。

移植层优化（不改算法参数：RRF k、候选倍数、权重、TTL 均未动）：

- `CachingEmbeddingProvider`（`vector/embedding.py`，service 组合
  根默认包装）：LRU 512 + TTL 300s + singleflight，key 为
  SHA-256(model+text) 不存原文，错误不缓存。同一 query 的两条
  vector 腿并发时只发一次 provider 调用；重复查询直接命中。
  配置 `embedding_cache_size` / `embedding_cache_ttl_seconds`。
- `MemorySearch.search` 各路并发（hybrid vs graph、显式
  bm25/vector/graph），结果按 route 顺序重组、融合与异常语义
  不变（首个 route 序异常在全部 settle 后抛出）。可选
  `route_timeout_seconds`：超时路线降级为空并记 diagnostics
  `route_timeouts`；默认不设（不改变既有超时行为，hybrid/graph
  内部已有 retrieval timeout）。
- aggregate 二跳实体查询并发后按实体序合并（上限/噪声门控/
  首失败停止语义不变）；graph keyword 的 FTS 与节点匹配、
  entries 展开与邻居查询并发。
- graph vector 改 ids-only scope 预过滤 + 命中后按 id 取详情
  （`storage/graph_store.list_vector_entry_ids/get_vector_entries`，
  SQL 仍只在 storage 层），scope 语义与全量版一致并在取详情时
  复核。

基准（`scripts/bench_recall_latency.py`，口径：本地合成虚构语料
600 条、单 namespace、k=5、builtin 分词、HashingEmbedder +
人为固定延迟 120ms/次调用模拟远程 embedding、每 phase 30 个
互不相同查询串行单发；与测评 1.71s 口径不可直接比较）：

| routes | 优化前 mean | 优化后 mean | embedding 调用/30 查询 |
| --- | --- | --- | --- |
| bm25 | 5.31ms | 6.59ms | 0 → 0 |
| hybrid | 130.27ms | 130.39ms | 30 → 30 |
| hybrid+graph | 266.84ms | 132.45ms（-50%） | 60 → 30 |
| graph | 137.92ms | 143.10ms | 30 → 30 |
| hybrid+graph 重复查询 | — | 27.30ms | 0（全缓存命中） |

p50/p95 同步减半（hybrid+graph p50 266.42→132.19ms，
p95 270.14→133.57ms），hits 总数不变（每 phase 150）。
bm25/graph 单路小幅波动为本机噪声+查询盐差异，未声称优化。

测试：`tests_new/engine/test_recall_latency.py` 5 项
（singleflight 合并、缓存命中/批量部分命中、TTL/LRU 淘汰、
错误不缓存、hybrid+graph 并发墙钟、route 超时降级、route
异常仍传播）。

未达/限制：

- 真实远程 embedding 的绝对延迟未实测（无真实 key）；本地
  120ms 为模拟值，优化收益随真实单次调用耗时等比放大。
- `touch_access` 访问计数写、各路重复 `get_many` 水合、
  allowed_ids 全量 id 扫描（600 条约 1ms，随语料线性增长）
  未动：前两者改语义/需请求级缓存设计，后者需失效策略，
  留待有真实大语料数据再定。
- graph keyword FTS 候选成本未动（改 limit 属算法参数）。
