# LivingMemory MCP 审计轮：问题清单（2027-01-02）

只读审计，未改业务代码。故障注入只用临时库（`/tmp` 下新建 SQLite），未碰真实数据。
基线与语义对照见 `02-semantic-parity.md`，修复排期见 `03-roadmap.md`。

## 0. 基线（数字）

| 项 | 值 |
|---|---|
| 分支 | `standalone/mcp-service`，工作区干净 |
| HEAD | `77ae161ae496278048fd8f5d942015dc761035db`（= `origin/standalone/mcp-service`，fetch 后核实） |
| `origin/master` | `bc3d7f07a6f836cf48d1d5e5b793b1a39dd145a8` |
| merge-base | `bc3d7f0`（即 master 本身） |
| ahead / behind | standalone 领先 85 个提交，落后 0 |
| diff 规模 | 222 文件，+53605 行，0 删除行；220 新增、2 修改 |
| 修改的上游文件 | 仅 `.coveragerc`（+4 行 omit）、`README.md`（顶部 +58 行修改版声明）。`core/`、`storage/`、上游 `tests/` 零改动——硬约束成立 |

diff 分类（方法：与上游同名文件 difflib 行相似度 + 人工核对；同名口径会低估
`storage/graph_store.py` 这类"上游拆多文件、新版合一文件"的适配量，故单列说明）：

| 类别 | 文件数 | 说明 |
|---|---:|---|
| 不变（上游原样保留） | 485 / 487 | 上游 487 文件中 485 个未动 |
| 搬运（同名相似度 ≥85%） | 5 | `kernel/graph_extractor.py`(98%)、`models/memory_atom.py`(97%)、`engine/retrieval/rrf_fusion.py`(93%)、`models/graph_models.py`(93%)、`kernel/entity_resolver.py`(90%) |
| 适配（35–85%） | 9 | route_execution、graph_retriever、json_utils、hybrid_retriever、text_processor、graph_keyword_retriever、schema、graph_vector_retriever、bm25_retriever |
| 全新（<35% 或无同名） | 63 | ports(13)、storage(14)、migrations(7)、vector(6)、engine 编排层、auth/dashboard/mcp_server/multi_agent/ingestion/config 等。其中 storage 与 engine/write、search 实为"按上游语义重实现"，非逐行搬运 |
| 测试 | 94 | `tests_new/`，约 18343 行 |
| 文档 | 33 | `docs/standalone/` + NOTICE + README 改动，约 5138 行 |
| 构建/脚本 | 18 | Dockerfile、CI、scripts/、spikes/ |

`livingmemory/` 代码约 25497 行（77 文件）。

## 1. 三块深查结论速览

### 1a 数据一致性

写入事务边界（调用链 `MemoryTools.remember` → `MemoryWriter.write`
`livingmemory/engine/write.py:290`）：

| 步骤 | 事务内/外 | 证据 |
|---|---|---|
| 入参校验、图谱抽取、atoms 预备、due 标注 | 事务外（抽取失败降级 `graph_degraded`，文档照常落） | write.py:310-380、521-546 |
| documents 行 + FTS 行 | **同一事务** | write.py:408-412 `_write_set`；document_store.py:828-872 `_upsert_core`（FTS upsert 同连接） |
| atoms、graph 节点/边/条目/条目 FTS、source | **同一事务**（同一 `_write_set`、同一 handle） | write.py:613-657 |
| 文档向量（FAISS） | 事务外，提交后；失败只记日志，`vector_indexed=False` | write.py:275-288、413-415 |
| 图向量 + `vector_doc_id` 回写 | 事务外，提交后；两步非原子（先 FAISS 后 SQL 回写） | write.py:568-595 |
| 冲突取代（supersede 旧记忆） | 事务外，逐条独立事务，失败吞掉 | write.py:431-478 |
| forget：软删 + FTS 删 + atoms/graph/source 清理 | **同一事务**，已 deleted 重调用仍补删残留 | write.py:899-947；故障注入验证重试返回 0 且残留为 0 |
| forget 图向量删除 | 提交后 best-effort | write.py:597-611、922 |
| forget 文档向量删除 | **缺失**（见 LM-006） | write.py 全文无 `vector_index.remove` 调用 |
| update：文档+FTS+图谱删后重抽 | 同一事务；atoms/source **不**更新（见 LM-014） | write.py:800-841 |

事务机制本身扎实：单写连接 + `BEGIN IMMEDIATE` + asyncio.Lock，
`_WriteTransaction`（document_store.py:501-560）提交失败回滚、句柄绑定
store/task/generation，tx=None 的单写方法走 `_atomic_write` 等待串行化。
故障注入（临时库，monkeypatch `store_graph_structure` 抛错）：整单回滚，
documents/FTS 均无残留——原子集成立。

FAISS 恢复：journal 先行 fsync（vector/journal.py:93-114，长度+CRC32
分帧、撕裂尾截断、按 id 幂等重放），checkpoint 原子写
（faiss_index.py:92-113 临时文件+fsync+os.replace+目录 fsync），
节流 checkpoint（op 数/字节/年龄）+ close 刷盘。这一层设计与实现一致，
`tests_new/vector/test_journal_checkpoint.py` 等通过（本轮抽跑
graph review + storage transactions + journal checkpoint 共 42 项全过）。
缺口在 journal 之外：向量缺失/孤儿的 reconcile 无生产调用方（LM-007），
索引文件丢失时 journal 被清（LM-016）。

迁移：源只读三层（mode=ro URI + query_only + 只发 SELECT，
migrations/legacy_reader.py:103-127）；dry-run 只扫描不建目标
（cli.py:357-377）；resume 按 doc_id 跳过已导入
（documents_importer.py:481-510）；runtime 表 resume 靠唯一键冲突跳过
（runtime_importer.py:510）。缺口：源=目标无守卫、resume 不验内容、
WAL 源校验和不完整（LM-013）。

### 1b 跨入口权限

grant 主干成立：HTTP 每请求 `resolve_sync` 现查 token/grant/禁用状态
（storage/auth_store.py:272-332），撤销 token、禁用 agent、改 grant
**下一请求即生效**；中间件按 namespace 做 read/write 授权并剥离伪造
`agent_id/space_id` 参数（auth.py:284-369）；工具层与引擎层再查一遍
（mcp_server.py:226-237、ports/context.py `check_read/check_write`）；
图谱节点/边/hub 度数有 space/persona/status 结构层过滤
（graph_store.py:207-307）；审计日志（auth.py:133-193 JSONL 与
storage/audit_store.py 跨域表）只记 agent/token/action/space/status/
memory_id/域/敏感级，**不记原文、不记 token 明文**——此项通过。

但多 Agent 域/敏感级边界只在 MCP 呈现层 `_present`
（mcp_server.py:186-211）执行，其余入口与标签来源有多处绕过：
Dashboard 全绕（LM-001）、空角色 fail-open（LM-003）、
process_ingestion 跨 namespace（LM-004）、domain/kind 标签客户端可伪造
（LM-005）、角色缓存永不失效（LM-008）。namespace 指定本身不能绕 grant
（中间件+工具层+引擎层三查），但 `legacy:<umo>` 别名与真实 space
同名碰撞可串图谱（LM-011）。

### 1c 上游语义对照

要点见 `02-semantic-parity.md`。一句话：搬运件与数值参数基本对齐，
但默认召回不含图谱路、双路融合权重未移植、0.92 去重未实现、
decay_rate 有效默认值与上游配置口径不一致、双时态只有字段没有
as-of 查询——"参数没漂移"成立，"行为等价"不成立。

## 2. 问题清单（P0–P3）

格式：ID / 严重度 / 可信度 / 位置 / 调用链 / 预期 vs 实际 / 复现 /
根因 / 影响 / 建议修复 / 回归测试。可信度"实证"=临时库探针复现；
"代码"=静态追踪确凿，未跑探针。

### LM-001 Dashboard 绕过多 Agent 域/敏感级边界，secret 原文与图谱标签全可见
- 严重度 P0 / 可信度 实证
- 位置：`livingmemory/dashboard.py:229-397`（`_ctx` 只查 grant；
  `_memories_payload/_detail_payload/_recall_payload/_graph_payload`
  直接返回全文与节点标签）；对照 `livingmemory/mcp_server.py:186-211`
  `_present` 的 visibility/投影只在 MCP 工具层
- 调用链：HTTP Bearer → AuthMiddleware → `_router`（mcp_server.py:582-590）
  → Dashboard → `service.search.list/get/search` + `graph_snapshot`
- 预期 vs 实际：模板 grant 给 code/chat 双方对方域的 read 权，靠呈现层
  投影/隐藏守 secret 与跨域原文。Dashboard 不过呈现层：chat 角色凭
  code namespace 的 read grant 直接读到 secret 全文，图谱节点值即
  全文 summary；stats 计数、detail、recall 同理。写侧 create/update/
  remove 也不查 domain/sensitivity，可改/删跨域条目（有 write grant 时，
  open-shared 模板双方都有）
- 复现：临时库开 `LM_MULTI_AGENT=1`，code 角色写 secret 条目，
  chat 身份调 Dashboard `_memories_payload(namespace=code)` 与
  `_graph_payload`，均返回原文（探针已复现）
- 根因：域边界实现为 MCP 呈现层过滤，未下沉到引擎/存储层，
  新入口默认不继承
- 影响：secret 不出域、跨域只给投影两条核心承诺在 Dashboard 面失效；
  三机部署只要开 HTTP+Dashboard 即中招
- 建议修复：visibility/投影下沉为引擎层统一呈现函数，Dashboard 与
  MCP 共用；graph_snapshot/stats 按域过滤或对 secret 域拒绝；
  或 Dashboard 在 multi-agent 模式下强制 admin 角色（二选一，前者正解）
- 回归测试：chat 身份经 Dashboard list/detail/recall/graph/stats
  均不见 secret 原文与标签；code 身份同域可见

### LM-002 /settings 任意有效 token 可改全部配置；/setup 未鉴权抢注
- 严重度 P0 / 可信度 代码
- 位置：`livingmemory/setup_page.py:120-171`（`handle` 不查身份/角色/
  grant）；`livingmemory/mcp_server.py:599-613`（无配置文件时 /setup
  免鉴权放行）；`livingmemory/auth.py:309-321`（中间件对
  /setup、/settings 只做限流，不做授权）
- 调用链：任意 Bearer（哪怕零 grant 只读 token）→ POST /settings →
  `save_config` 写 lm-config.json（含 db_path、host/port、
  embedding/summary 的 base_url 与 api_key，config.py:102-156）
- 预期 vs 实际：配置面应为 admin 专属。实际任何能登录的 agent 都能
  改库路径、把 embedding base_url 指向自有服务器（重启后记忆文本
  外发）、覆盖 api_key；首次部署窗口内未鉴权者可抢先 POST /setup
  落盘配置，之后鉴权恢复但配置已是攻击者的
- 根因：SetupApp 设计假设"外层鉴权=授权"，中间件只认证不授权此路径；
  首次放行无一次性令牌/本地限制
- 影响：配置接管 → 数据外发/服务劫持；与 LM-001 叠加为完整失守
- 建议修复：/settings 要求 admin 角色（或独立管理口令）；/setup
  免鉴权仅限 loopback 且加一次性随机令牌打印到服务端日志；
  secret 字段改动单独审计
- 回归测试：只读 token POST /settings 得 403；非 loopback 未鉴权
  /setup 得 401；admin 正常保存

### LM-003 空角色 fail-open：无 role 的 agent 看全部 secret 原文
- 严重度 P1 / 可信度 实证
- 位置：`livingmemory/multi_agent.py:167-170`
  （`role in (None,"","admin")` → full）；`storage/auth_store.py:109-131`
  （create_agent 默认 role=""，agent_role 查不到返回 ""）
- 调用链：admin 建号忘设 role → 发 grant → multi-agent 模式 recall/list
  → `_present` visibility 返回 full
- 预期 vs 实际：未知角色应最保守。实际等于 admin：探针中 norole
  agent 读到 code 域 secret 原文（chat 角色正确隐藏）
- 根因：把"未启用多 Agent 的旧 agent"与"admin"合并为 full，
  multi-agent 开启后未收紧
- 影响：建号漏设 role 即静默全权，且无任何告警
- 建议修复：multi-agent 模式下空/未知角色按 hidden 处理或拒绝服务
  并在 stats/health 告警；create-agent 在 multi-agent 部署下要求 role
- 回归测试：空 role agent recall secret/跨域均空；admin 不受影响

### LM-004 process_ingestion 跨 namespace 处理并回传他人 memory_id
- 严重度 P1 / 可信度 实证
- 位置：`livingmemory/mcp_server.py:388-399`（解析了 space 却不用）；
  `livingmemory/ingestion.py:580-640`（`process_pending` 全局取最旧任务，
  `_process_one` 用可信 ctx 按任务自带 namespace 写）
- 调用链：attacker（仅 attacker namespace 写权）调
  process_ingestion(namespace=attacker) → 处理 victim 排队任务 →
  返回 `memory_ids` 含 victim 新记忆 id，并消耗全局每日总结额度
- 预期 vs 实际：应只处理调用者有写权的 namespace。实际探针复现：
  attacker 触发 victim 任务落库并拿到 id
- 根因：工具层授权与 worker 取任务范围脱节；worker 用
  `_default_ctx` 可信身份（ingestion.py:338-348）绕过 grant
- 影响：跨租户触发写入、额度消耗、id 存在性泄露；与 LM-005 叠加可
  把伪造标签记忆批量写入他人 namespace（任务由他人投喂时内容不可控，
  但触发时机与额度可控）
- 建议修复：`process_pending` 加 namespace/可写集过滤，工具层传
  调用者 writable spaces；返回值只含本次有权范围的 id
- 回归测试：A 处理不触 B 任务；B 任务仍 pending；额度不被 A 消耗

### LM-005 domain/kind/sensitivity 标签客户端可伪造，摄入 metadata 可冒充来源
- 严重度 P1 / 可信度 实证（domain 伪造）+ 代码（摄入冒充）
- 位置：`livingmemory/mcp_server.py:239-293`（remember 的
  domain/sensitivity/kind 直达 `stamp_metadata`，只验枚举，
  multi_agent.py:117-147；仅 shared 域查 shared 写权）；
  `livingmemory/ingestion.py:284-307,539-578`（LLM 产出 metadata
  原样并入，不盖 lm_domain/lm_source_agent 章）；
  `multi_agent.py:176-177`（`lm_source_agent==agent_id` → full）
- 预期 vs 实际：域应由角色+namespace 推导、kind 应可信。实际 chat
  角色可把条目写成 domain=code/kind=progress，code 侧以同域 full
  原文读到（探针复现）；也可把本应 secret 的内容标 public 绕隐藏；
  摄入路径 LLM（或投喂对话的注入内容）可在 metadata 里写
  `lm_source_agent=<任意 agent>`、`lm_domain/lm_sensitivity`，
  冒充他人自有记忆获得 full 可见，或把条目标成 shared/public 扩散
- 根因：标签是 metadata 自报字段，写入侧无角色域校验，
  摄入侧无强制盖章覆盖
- 影响：跨域边界的分类基础不可信；kind 门控（人物背景/进度）可绕
- 建议修复：remember 的 domain 限制为角色域或 shared（admin 除外），
  kind 白名单按域校验；摄入写前强制覆盖 lm_* 标签（域按 namespace
  推导、source_agent=任务投喂者或 ingestion-worker）；writer 层
  剥离外部 metadata 的 lm_* 保留键
- 回归测试：chat 写 domain=code 被拒或被改写为 chat；摄入 metadata
  含 lm_source_agent 时落库被覆盖

### LM-006 forget 不删文档向量、保留全文，隐私删除不彻底
- 严重度 P1 / 可信度 实证
- 位置：`livingmemory/engine/write.py:899-947`（只删图向量
  `_delete_graph_vectors`，无 `vector_index.remove`）；
  `storage/document_store.py:1034-1081`（软删只改 status+删 FTS，
  text/metadata 原样保留）；摄入任务 `messages_json/extracted_json`
  亦保留原文（ingestion.py:415-461,498-537）
- 预期 vs 实际：forget 后向量路靠 status 过滤不可见（allowed_ids
  预过滤），但 FAISS 中向量残留、documents 全文残留、摄入队列表
  原文残留。探针：fake 向量索引 forget 后 remove 调用为空；
  doc.status=deleted 且 text 完整
- 根因：软删语义照搬上游，但上游 delete_memory 删向量索引
  （core/managers/memory_engine_crud.py:518-551），移植时漏文档向量；
  无 purge/hard-delete 入口（store 有 hard 参数，引擎层未暴露）
- 影响：被遗忘内容仍可从库文件/索引文件恢复；向量孤儿长期累积；
  与"secret/隐私"叙事冲突。注：软删保留本身可为设计决策，
  但须明示且提供彻底删除路径
- 建议修复：forget 提交后调 `vector_index.remove`（best-effort+
  reconcile 兜底）；新增 purge（硬删 documents 行+向量+摄入任务
  原文）或 forget 时清 text/metadata 只留墓碑
- 回归测试：forget 后向量索引无该 id；purge 后库内无原文子串

### LM-007 向量缺失/孤儿无生产修复路径（reconcile/rebuild 无调用方）
- 严重度 P1 / 可信度 代码
- 位置：`livingmemory/vector/faiss_index.py:1030-1070` reconcile、
  705-760 rebuild 均只在端口/测试出现；`engine/service.py:160-175`
  initialize 不做对账；`engine/write.py:275-288` 向量失败只记日志
  称"交由 reconcile 修复"
- 预期 vs 实际：embedding 服务一次抖动 → 该记忆永久无向量，
  向量路永远漏检，无人补；forget/update 残留孤儿向量只增不减
- 根因：修复机制建了但未接线（无启动对账、无定时任务、无 admin 命令）
- 影响：召回质量随运行时间单调劣化且不可见（health 不报缺失数）
- 建议修复：启动时 reconcile（孤儿删、缺失计数进 health），
  缺失补嵌走 lifecycle tick 限速；admin rebuild 命令
- 回归测试：注入缺失+孤儿后重启，health 报数且 tick 后补齐

### LM-008 角色缓存永不失效（token 撤销即时，角色降级不即时）
- 严重度 P1 / 可信度 实证
- 位置：`livingmemory/mcp_server.py:166-184`（`_role_cache` 只填不刷）
- 预期 vs 实际：admin 把 code1 降为 chat 后，工具层仍按 code
  判 visibility 直到进程重启（探针复现）；对照 token 撤销/禁用/
  grant 变更均为下一请求生效（auth_store.py:272-332 现查）
- 根因：角色单独缓存且无 TTL/失效钩子
- 影响：权限回收不完整，降级/纠错不生效且无提示
- 建议修复：角色随 identity 一并在 resolve 时现查（lm_agents 本就
  JOIN），或缓存加短 TTL
- 回归测试：降级后下一请求 visibility 按新角色

### LM-009 默认召回不含图谱路，双路融合权重未移植（语义漂移）
- 严重度 P1 / 可信度 代码（详见 02 文档）
- 位置：`engine/search.py:996-1003` recall routes=("hybrid",)；
  `mcp_server.py:327` search 默认 hybrid；上游
  `core/retrieval/dual_route_retriever.py:32-36,163`
  document 0.65 / graph 0.35 / cross bonus 0.08 + 动态权重，
  新版无对应物，显式 hybrid+graph 走 RRF 排名融合
  （search.py:721-769）
- 影响：图谱抽取与存储的成本在默认路径零收益；与上游同查询
  结果集系统性不同，测评分数不可比
- 建议修复：默认 routes 含 graph 并移植 dual 权重融合，
  或明确登记为产品决策并在 README/工具描述明示
- 回归测试：默认 recall route_stats.graph>0（有图谱数据时）

### LM-010 0.92 向量去重未实现，dedup 参数静默无效
- 严重度 P1 / 可信度 代码
- 位置：`ports/types.py:283` MemoryWrite.dedup=True 默认；
  `ports/write.py:51-57` 契约承诺阈值 0.92 合并；
  `engine/write.py` 全文无相似度查重（文件头注释自认无 embedding
  时不伪造，但有 embedding 时也不查）
- 预期 vs 实际：上游 memory_dedup 默认开（_conf_schema.json
  similarity_threshold=0.92）。新版重复写入产生多条近重复记忆，
  action 永不为 merged
- 影响：记忆膨胀、召回被近重复占位（aggregate 扩张正是为此打补丁）
- 建议修复：有向量时写前查最近邻 ≥0.92 走合并/更新；
  无向量时在 WriteResult 标记 dedup_skipped
- 回归测试：同文本二次写入返回 merged_into 且总数不增

### LM-011 legacy 别名碰撞与图谱空 scope 不过滤
- 严重度 P2 / 可信度 代码
- 位置：`storage/graph_store.py:109-152`（`_scope_clause` 对
  session_id 列剥 `legacy:` 前缀；`_normalize_scopes` 空结果→None→
  无谓词=全表）
- 预期 vs 实际：真实 space 名恰等于某 UMO 时，其 grant 同时打开
  该 UMO 的遗留图谱条目；反之 space 名带 `legacy:` 前缀与裸名
  指向同一图谱集。store 层直调传 `space_ids=[]/[" "]` 等于无过滤
  （引擎层 resolve_read_spaces 挡住，端口直用者中招）
- 根因：别名与真实命名空间共用一列无转义；上游 normalize 语义
  "空=不过滤"照搬到安全边界层
- 建议修复：迁移时给遗留 session_id 加不可碰撞前缀落库，
  或 grant 校验禁止 space 名与已迁移 UMO 重名；图谱读方法
  空 scope 改为返回空（与 graph_stats/graph_snapshot 口径统一）
- 回归测试：space=umo 与 legacy:umo 互不可见；空 scope 返回空

### LM-012 statuses=() 返回含 deleted 的全部行；搜索水合不复核
- 严重度 P2 / 可信度 实证（前半）
- 位置：`storage/document_store.py:331-351,353-373`
  （`_validate_statuses(())`→()，`_build_filters` 空 effective
  不加 status 谓词）；`engine/search.py:330-362`（get_many 水合
  不复核 space/status/persona，路由漏出什么就呈现什么）
- 复现：探针 `list(statuses=())` 返回 2 条含 deleted，
  `statuses=("active",)` 返回 0
- 根因：空集语义未定义；纵深防御缺一层（向量路有复核，
  引擎水合层没有）
- 建议修复：statuses=() 明确报错或等同 active；水合时按
  spaces/statuses/persona 过滤
- 回归测试：statuses=() 不返回 deleted；伪造路由结果被水合过滤

### LM-013 迁移守卫缺口：源=目标、resume 不验内容、WAL 校验和
- 严重度 P2 / 可信度 实证（源=目标）
- 位置：`migrations/cli.py:303-435`（无 source/target 同文件检查）；
  `migrations/documents_importer.py:481-510`（resume 只认 doc_id）；
  `migrations/legacy_reader.py:52-60`（sha256 只算主文件）
- 复现：`--source X --target X` 时 store 先对源文件做 WAL 转换与
  initialize 再报错（exit 2，源文件已被改 journal 模式并生成
  -wal/-shm）；源已是 standalone 形状时可能原地"迁移"成功
- 预期 vs 实际：源只读承诺被同路径绕过；resume 时源内容已变/
  目标已被改都静默跳过，报告仍 ok；WAL 源的 -wal 内容不在
  sha256 内，"源未变"证明不完整，mode=ro 读 WAL 还可能因
  -shm 不可写失败
- 建议修复：realpath/inode 同文件直接拒绝；resume 比对
  text+metadata 哈希，不一致报错或覆盖并计数；校验和含
  -wal 或先 checkpoint 副本再读
- 回归测试：同路径 exit≠0 且源文件字节不变；resume 内容变更被检出

### LM-014 update 后 atoms/source 过期；archive/supersede 残留图谱向量
- 严重度 P2 / 可信度 代码
- 位置：`engine/write.py:691-841`（update 只重抽图谱，atoms 与
  source 不动）；archive/supersede（842-897）不删图向量/文档向量
  （靠 status 过滤，aggregate 含 superseded 时旧图谱条目仍参与）
- 影响：detail 的 atoms 与新文本矛盾；被取代事实的图谱 summary
  在历史查询中与新事实并列（有标注则可接受，无标注易误导）
- 建议修复：text 变更时 atoms 一并重建或标记 stale；
  superseded 命中呈现带 superseded_by 标注
- 回归测试：update 后 atoms 内容与新文本一致

### LM-015 幂等重放语义：forget 后重放返回已删 id；指纹字段不全
- 严重度 P2 / 可信度 实证
- 位置：`engine/write.py:187-199`（指纹不含 topics/key_facts/
  atoms/source/valid/confidence）、359-372（命中已有行直接返回，
  不查 status）
- 复现：同 key 写→forget→同 key 重写，返回 idempotent_replay=True
  的已 deleted id，action=created，记忆实际不存在；
  同 key 改 topics 重放静默忽略差异
- 根因：幂等记录与文档行同生共死，删除后语义未定义
- 建议修复：重放命中 deleted 行时明确报错或复活并注明；
  指纹覆盖全部写入字段
- 回归测试：forget 后重放行为与文档一致；改 topics 同 key 报冲突

### LM-016 向量索引文件丢失时 journal 被清空
- 严重度 P2 / 可信度 代码
- 位置：`vector/faiss_index.py:185-235` initialize（active 代际行
  存在但索引文件缺失时 `_active_generation` 保持 None）；
  318-353 `_replay_journal`（applicable 为空且有 records 时
  `journal.clear()`）
- 预期 vs 实际：索引文件被删/损坏但 journal 在，应重放 journal
  恢复或报错。实际 journal 被当"过期代际"清掉，随后新建空代际，
  已确认向量写静默丢失（文档还在，靠 LM-007 的 reconcile 本可补，
  但它没接线）
- 建议修复：active 行存在而文件缺失时报错或以 journal 重建；
  clear 前校验代际确已退役
- 回归测试：删索引文件留 journal，重启后向量可查或明确报错

### LM-017 metadata 自报字段覆盖权威列（persona/session/visibility）
- 严重度 P2 / 可信度 代码
- 位置：`engine/write.py:200-239`（外部 metadata 合并后只恢复
  importance/create_time/last_access_time/status，session_id/
  persona_id/visibility/disclosed 可被 metadata 覆盖，
  与物理列不一致）；混合检索读 metadata.importance 等
  （hybrid_retriever.py:336-345）
- 影响：persona 过滤走物理列、呈现走 metadata 时口径分裂；
  visibility/disclosed 伪造影响上层呈现判断
- 建议修复：保留键白名单恢复或剥离（同 LM-005 的 lm_* 一并处理）
- 回归测试：metadata 带 persona_id 时落库与列一致

### LM-018 persona 过滤未达公开入口（历史 E2 残留）
- 严重度 P2 / 可信度 代码
- 位置：`mcp_server.py` 工具签名无 persona_id；`dashboard.py` 无；
  引擎层已接通（search.py:163-167,200-266；recall persona_id 参数）
- 影响：上游 use_persona_filtering 默认开；新版公开入口永远
  不过滤，多 persona 共用 namespace 时串话。属功能缺口非越权
  （namespace grant 仍在）
- 建议修复：recall/search/list 加 persona_id 参数并透传；
  remember 已可经 metadata? 否——remember 也不收 persona_id，
  写入侧 persona 只能靠引擎直调，MCP 写入 persona 恒空
- 回归测试：MCP recall 带 persona_id 只回该 persona

### LM-019 双时态无 as-of 查询，valid/tx 只写不读
- 严重度 P2 / 可信度 代码（详见 02）
- 位置：`ports/types.py:49-72,187-190` 字段齐全；
  `engine/search.py` time_range 只比 created_at（364-387），
  SearchSpec 无 valid_at/tx_at；lifecycle 只按 valid_to+grace
  归档（engine/lifecycle.py:52-67）
- 影响："当时相信什么/某日有效的事实"不可查；supersede 后
  历史版本只能靠 aggregate 意图词触发 include_superseded
  （search.py:172-176），普通查询问历史会漏
- 建议修复：SearchSpec 加 valid_at/tx_at 并下推各路过滤
- 回归测试：as-of 查询返回当时版本

### LM-020 配置/角色等杂项
- 严重度 P3 / 可信度 代码
- `storage/auth_store.py:109-124` create_agent upsert 不恢复
  disabled 状态，重建号仍禁用且无提示
- `storage/migrations_runner.py:183-220` 双进程同时首启，
  后者账本 INSERT 主键冲突整启失败（BEGIN IMMEDIATE 只串行化
  写入，pending 计算在事务外）；v1 迁移对已有库不做备份
  （backup 条件 from_version>=1，首版恰是风险最大时）
- `vector/faiss_index.py:496-527` add 中 `_touch_generation`
  DB 失败时 journal 与内存索引已生效却向调用方抛错，
  vector_indexed=False 与实际不一致
- `auth.py:326-369` 未知工具名按 read 授权（工具层再查兜底，
  新增写工具忘登记 WRITE_TOOLS 时中间件层降级为读检查）
- 建议修复：逐项小修 + WRITE_TOOLS 改为默认 write/未知拒绝

## 3. 历史独立复审（2026-12-25）逐项定级

方法：代码追踪 + 临时库探针 + 抽跑相关测试（42 项），不只凭测试通过。

| 项 | 定级 | 证据 |
|---|---|---|
| A 搬运件（graph_extractor/entity_resolver/graph_models/memory_atom） | FIXED_AND_VERIFIED | 同名相似度 90–98%，差异为 docstring/import 接缝；数值与键推导未动 |
| A json_utils 未登记偏离 | FIXED_AND_VERIFIED | ADR-028 已补登记；代码仍为宽容版（models/json_utils.py:14-27），与登记一致 |
| B 数值参数 | FIXED_BUT_UNVERIFIED | 代码 fallback 与上游一致（见 02 表），但 decay_rate 有效默认值与上游配置口径差一倍、0.92 仍未接线（LM-010），"参数对齐"只在 fallback 层成立 |
| C1 _scope_clause normalize | FIXED_AND_VERIFIED | graph_store.py:109-152 strip/去重/裸字符串；但空→不过滤的脚枪保留（LM-011），属上游语义照搬 |
| C2 节点 FTS→LIKE | FIXED_AND_VERIFIED | graph_store.py:876-935 LIKE 匹配 + 结构层过滤；性能全表扫描的附条件仍在，节点量大时需索引 |
| C3 RETURNING→SELECT-then-INSERT | FIXED_AND_VERIFIED | 单写事务串行化（document_store.py:501-560），无竞态窗口 |
| C4 status 物理列双向分叉 | FIXED_AND_VERIFIED | 迁移推断修正（documents_importer.py:255-283：非法→archived+legacy_status，缺失→active）；update_fields/软删同步 metadata.status（document_store.py:951-990）。残留：metadata-only 非法 status 仍可与列不一致（LM-017 同类） |
| C5 入口 FTS 分词子集论断为假 | DESIGN_DECISION | 已改登记为已知差异并量化（ADR-028：索引词元 +62%）；单字 OR 展开使召回扩大、排序必变，方向与原问题相反，属取舍非等价 |
| D 写侧失败语义 | FIXED_AND_VERIFIED | 抽取事务外降级、入参 400 化、forget 单事务可重试、update 重抽图谱（write.py:310-380,691-947；探针验证回滚与重试）。残留：graph_degraded 无重建入口，降级条目永久无图谱（并入 LM-007 修复面） |
| E1 跨 space 结构层 | FIXED_AND_VERIFIED | 节点/边/hub 三处过滤（graph_store.py:207-307,754-804）；别名碰撞为新发现（LM-011） |
| E2 persona 入口不可达 | STILL_PRESENT | 引擎三路已接通，但 MCP/Dashboard 公开入口仍无 persona_id（LM-018），原问题"公开入口传不进"未解 |
| E3 归档排除口径不一 | FIXED_AND_VERIFIED | 三路统一 statuses 元组（search.py:172-176 下推 BM25/vector/graph）；共享节点一端归档另一端可扩展（graph_store.py:207-252） |
| E4 孤儿节点回收 | FIXED_AND_VERIFIED | _delete_orphan_nodes 同事务（graph_store.py:652-688），探针 forget 后 graph_entries=0 |
| E5 共享节点/边存活 | FIXED_BUT_UNVERIFIED | _preserve_shared_edges 逻辑追踪成立（graph_store.py:546-620），但删除顺序依赖"先删本方 entries 再迁移他方 edge 引用"，无针对性探针覆盖多 owner 同边+同 entry_key 碰撞组合 |
| E6 forget 连带清理 | FIXED_BUT_UNVERIFIED | atoms/graph/source 同事务补删已实证；但文档向量漏删、全文保留（LM-006）使"清理完整"不成立 |

无 REGRESSION 项；NOT_APPLICABLE 无。

## 4. 修复批建议（P0/P1 汇总）

P0：LM-001、LM-002。P1：LM-003、LM-004、LM-005、LM-006、LM-007、
LM-008、LM-009、LM-010。排期与依赖见 `03-roadmap.md`。
