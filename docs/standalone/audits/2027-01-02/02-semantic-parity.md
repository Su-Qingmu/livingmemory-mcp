# LivingMemory MCP 语义对照（2027-01-02）

对照对象：上游 `origin/master`（bc3d7f0，v2.18.1）vs
`standalone/mcp-service`（77ae161）。方法：同名文件相似度、数值逐个
对照（含上游 `_conf_schema.json` 有效默认值，不只代码 fallback）、
调用链追踪、临时库探针。问题编号与 `01-findings.md` 一致。

## 1. 算法参数对照

| 参数 | 上游代码 fallback | 上游配置默认（_conf_schema） | 新版默认 | 判定 |
|---|---|---|---|---|
| hybrid alpha/beta/gamma | 0.5/0.25/0.25 | （无 schema 项，走 fallback） | 0.5/0.25/0.25（hybrid_retriever.py:173-175） | 一致 |
| graph alpha/beta/gamma/delta | 0.55/0.2/0.15/0.1 | （无 schema 项） | 同（graph_retriever.py:71-74） | 一致 |
| decay_rate | 0.01 | **0.005**（importance_decay） | 0.01（hybrid:162、graph:70），config 无此项 | **漂移**：上游实际运行值 0.005，新版 0.01，recency 衰减快一倍 |
| importance_weight | 1.0 | 1.0 | 1.0（hybrid:163，未见实际参与加权公式，两边同） | 一致 |
| mmr_lambda | 0.7 | （无） | 0.7（hybrid:178） | 一致 |
| fusion_bm25_weight / agreement_bonus | 0.5 / 0.25 | 0.5 / 0.25 | 同（hybrid:184-193） | 一致 |
| rrf_k | 60 | 60 | 60（service.py:109，config 可调） | 一致 |
| recall_candidate_multiplier | 3 | 3 | 3，钳制 1–10（hybrid:188-189） | 一致（多钳制） |
| retrieval_timeout | 10s | 10s | 10s（hybrid:199） | 一致 |
| graph expansion_limit/hops | 24 / 1 | 24 / 1 | 24 / 1，hops 钳制 ≤2（graph_keyword:66-69） | 一致 |
| second_hop_weight | 0.4（schema） | 0.4 | 代码内 0.7×0.35 扩展权重（graph_keyword 文件头与聚合处） | 需核：上游 second_hop_weight 配置项新版无对应 config 键，权重硬编码，调参面丢失 |
| document/graph route weight、cross bonus | 0.65/0.35/0.08（dual_route:32-36） | 同 | **无**（LM-009） | 未移植 |
| dedup similarity_threshold | 0.92 | 0.92，dedup 默认开 | 契约注释有、实现无（LM-010） | 未实现 |
| min_similarity_for_retrieval | 0.45（schema） | 0.45 | SearchSpec.min_similarity 默认 None 且只 gate 直连 vector 路（search.py:369-370），MCP 入口不传 | 漂移：上游默认过滤低相似向量命中，新版默认不过滤 |
| atom TTL/衰减公式 | memory_atom.py | atom_forget_delay 7d / purge 30d（schema） | 公式逐字搬运（97% 相似）；lifecycle sweep 存在（engine/lifecycle.py），forget/purge 延迟参数无对应 config | 公式一致，调度参数面丢失 |
| 图谱聚合权重 1.0/0.7、hub 惩罚 1/(1+log1p(degree)) | 上游 graph 路 | — | 同（graph_store.py:749-752） | 一致 |
| BM25 归一化 [0,1]、单字前缀规则 | bm25_retriever | — | 同公式（bm25_retriever.py 末段）；但查询/索引词元集已扩大（C5，见 §3） | 公式一致，输入集漂移 |
| 向量相似度 1−L2²/2 | vector_search | — | 同（faiss_index.py _hit） | 一致 |

结论：**fallback 数值零漂移，有效运行值有三处漂移**
（decay_rate、min_similarity、second_hop 调参面），
两处未移植（dual 权重、0.92 去重）。历史复审 B 项"数值通过"
只在 fallback 层成立，本轮降为 FIXED_BUT_UNVERIFIED。

## 2. 检索行为对照

| 行为 | 上游 | 新版 | 判定 |
|---|---|---|---|
| 默认召回路线 | dual：文档路（hybrid）+ 图谱路加权融合 | hybrid 单路；graph 需显式 routes（search.py:996、mcp_server.py:327） | 漂移（LM-009） |
| 显式多路融合 | dual 权重+cross bonus+动态权重 | RRF 排名融合（search.py:721-769），分数尺度不同 | 漂移 |
| atom 路 | atom_retriever 参与 agentic/召回 | 无 atom 检索路；atoms 只写、detail 展示、decay sweep | 未移植 |
| persona 过滤 | use_persona_filtering 默认开 | 引擎有、公开入口无（LM-018） | 残留 |
| session/scope 过滤 | UMO scope + persona + adapter | space grant（更强）；adapter 维度无对应物 | 设计替换，合理 |
| 归档/取代排除 | status 表达式 active-only | statuses 元组三路统一，aggregate 意图词自动含 superseded | 新版更一致；自动含 superseded 为新增行为 |
| 访问强化 | access_count/last_access 更新 | touch_access 同（search.py:430-435），但 metadata.last_access_time 不同步更新，加权读 metadata 值（hybrid:342）→ recency 实际按写入时间算 | 漂移（小） |
| 证据压缩/前提标注/due 浮现/aggregate 二跳 | 无 | 新增呈现层（evidence.py/premise.py/due.py/aggregate.py） | 新增，非漂移；注意 aggregate 实体抽取自命中原文，跨域时在 _present 之前执行，二跳查询词可能来自 secret 条目实体——结果仍过 _present 过滤，但查询词本身不外显，风险低 |
| rerank | 可选 rerank provider | hybrid 内 rerank_score 字段保留，无 provider 接线 | 未移植 |

## 3. 分词与 FTS（C5 后续）

上游索引侧 CJK 单字+二字组、查询侧 jieba+≥3 字展开；
新版两侧统一展开单字（停用词除外）+二字组+英文数字段
（kernel/text_processor.py with_cjk_bigrams，bm25_retriever.py 同名函数）。
效果：召回面扩大（「北京」命中「北边和京城」、hello 命中
hello-world），但查询 OR 词元变多、BM25 排序与上游系统性不同，
索引体积 +62%（ADR-028 量化）。存量库须 rebuild_fts 回填，
否则新旧词元混杂、单字查询对旧行漏检——升级路径无自动回填，
靠人工。定级 DESIGN_DECISION，须在发布说明明示排序变化。

## 4. 事实纠错 / 取代 / 否定

| 机制 | 实现 | 边界 |
|---|---|---|
| 显式取代 | writer.supersede：旧行 status=superseded、superseded_by/at、tx_to、valid_to 补 now（write.py:842-870）；旧行保留 | 呈现层不标注 superseded_by（LM-014） |
| 自动冲突取代 | 写后扫描同 space 最新 200 条 active（config conflict_scan_limit），强变更标记+共享实体+（数值冲突/改名/否定翻转）三门齐备才取代，每写至多 3 条（conflict.py、write.py:431-478） | 新文本 >400 字不触发；弱标记（换了/现在是）不触发；扫描窗外旧冲突靠前提标注兜底；取代失败静默吞，lm_supersedes 元数据与取代分两步非原子 |
| 否定 | negation_flip 仅认"不再/取消/不用了/no longer/cancelled"且旧文本无否定词 | "不是 X 是 Y"类纠错靠改名/数值门，纯否定事实（"他不抽烟了"无数值）可能漏 |
| 前提标注 | 查询前提值与材料/材料间数值冲突标注，不改排序（premise.py） | 只认数字+单位，实体类前提（人名/地点记错）不标 |
| 上游对照 | 上游无自动冲突取代与前提标注（靠 LLM 反思与 dedup 合并） | 新版为新增确定性机制；与 0.92 dedup 缺失叠加，近重复与矛盾条目都靠呈现层兜底 |

误取代风险：三门设计保守，但 CJK 三字组共享实体门槛低
（shared≥3 或一个强实体），同话题多条数值记忆（如多人不同金额）
在改名/否定语境下可能误伤，至多 3 条且旧行保留可恢复，
风险可接受，建议补误取代探针集进回归。

## 5. 双时态（valid time vs transaction time）

字段层完整：valid_from/valid_to（事实有效期）、tx_from/tx_to
（系统记录/退役）、observed_at（观察时刻），写入默认
valid_from=observed_at or now、tx_from=now（write.py:394-403），
supersede 同步 tx_to/valid_to，迁移推断 tx_from=legacy created_at、
tx_to=superseded_at（documents_importer.py:282-283），
lifecycle 按 valid_to+30 天宽限归档。

查询层缺失：SearchSpec 无 valid_at/tx_at，time_range 只比
created_at，历史版本查询只有 include_superseded 布尔 +
aggregate 意图词自动开启两条路。结果：
- "2026 年 6 月时他的住址"（valid as-of）不可查；
- "系统当时相信什么"（tx as-of）不可查；
- valid_to 已过但未到归档宽限的条目仍正常召回，无过期标注。
上游无双时态字段，此为新版自有设计未闭环（LM-019），
不算上游漂移，算承诺未兑现。

## 6. 写入语义对照

| 行为 | 上游 | 新版 |
|---|---|---|
| 图谱失败 | 文档照常落，图谱半成品+rebuild 兜底 | 抽取失败降级落文档（graph_degraded 标记），存储失败整单回滚；无 rebuild 入口，降级条目永久无图谱 |
| atoms 来源 | 反思 payload classify_atoms 自动抽 | 只写调用方显式 atoms，摄入路径不抽 atoms |
| source 记录 | merge_sources、max_source_messages 50 | 单 source dict 原样存，合并语义无 |
| importance | LLM 评分+衰减调度（protected 阈值 0.6） | 调用方给值默认 0.5；文档级重要性衰减/保护无调度，只有 atom decay |
| 遗忘 | delete 删 BM25+向量+文档，图谱连带 | 软删+FTS/atoms/graph/source 清理，文档向量漏删、全文保留（LM-006） |
| 幂等 | external_api_idempotency 表 | doc_id 确定性映射+指纹（字段不全，LM-015） |

## 7. 总判定

搬运与参数层可信；行为层与上游**不等价**，差异集中在
默认路线（无图谱）、融合权重、去重、decay 有效值、
min_similarity、atom 路、persona 入口。差异多为已知取舍或
未接线，但 README/契约仍以"上游语义"表述的几处
（dedup 契约、decay 0.01 注释）应改口径或补实现，
避免使用者按上游预期调参。
