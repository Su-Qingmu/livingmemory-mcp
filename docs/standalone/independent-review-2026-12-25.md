# 独立复审报告（2026-12-25，Issue #5）

复审方：子墨（异构模型，非 W2a/W2b1/W2b2 的主架构师）。基线 `origin/master`（bc3d7f0，上游同步后）对照 `standalone/mcp-service`。方法：搬运件 AST 归一化对比、数值逐个对照、语义改写逐条证明或给反例、失败语义实测、边界实现与测试对照。只读复审，未改代码。

## 总判定：不通过（有确凿问题，需修复或改登记）

| 范围 | 项 | 判定 |
|---|---|---|
| A | graph_extractor / entity_resolver / graph_models / memory_atom | 通过 |
| A | json_utils | 存疑（未登记偏离） |
| B | 数值参数 | 通过（0.92 未接线，已登记） |
| C1 | memory_scope_sql→_scope_clause | 存疑 |
| C2 | 节点 FTS→LIKE | 通过（附条件） |
| C3 | RETURNING→SELECT-then-INSERT | 通过 |
| C4 | status 表达式→物理列 | 不通过 |
| C5 | 入口 FTS 分词统一 | 不通过 |
| D | 写侧失败语义 | 不通过 |
| E1 | 跨 space 不可见 | 通过（内容层）/存疑（结构层） |
| E2 | persona 过滤 | 不通过（入口不可达） |
| E3 | 归档排除 | 存疑 |
| E4 | 孤儿节点回收 | 通过 |
| E5 | 共享节点存活 | 通过（测试偏弱） |
| E6 | forget 连带清理 | 存疑（与 D 同根） |

## A 搬运件等价性

- graph_extractor.py 通过：AST 差异只有导入改写（包布局接缝，ADR-027 已登记）。
- entity_resolver.py、graph_models.py、memory_atom.py 通过：AST 零差异。
- json_utils.py 存疑：新版接受 bytes/bytearray 并解析（livingmemory/models/json_utils.py:20），上游只接受 str；异常捕获放宽到 ValueError。方向是更宽容，属改进，但未在 ADR-026/027 登记。建议补登记或回退逐字照抄。

## B 数值参数

alpha/beta/gamma/delta=0.55/0.2/0.15/0.1、decay_rate 0.01、扩展权重 0.7×0.35、atom TTL 因子全部与上游一致（文件行号见 Issue #5 评论）。去重阈值 0.92 只有契约注释、无实现，engine/write.py 明示无 embedding 时不伪造相似度，属 W2c 范围，已登记。

## C 语义等价改写

- C1 _scope_clause 存疑：三种形状与 LIMIT 前过滤一致，但旧版先 normalize（strip/去重/裸字符串），新版没有。反例：`[" "]` 旧→无过滤、新→`=' '`；裸字符串 `"space1"` 新版按字符迭代。引擎路径有 resolve_read_spaces 兜底，正常 space_id 不受影响；ADR「逐字照搬」不成立。
- C2 节点 FTS→LIKE 通过：逐分支证明选同一批行（内存 SQLite 实测）。附条件：性能变全表扫描；ADR 表述漏 bigram 分支。
- C3 RETURNING 改写通过：单写架构（BEGIN IMMEDIATE + asyncio.Lock）消除竞态。
- C4 status 物理列不通过：迁移边界双向分叉。未知/非法 status 遗留行旧排除、新可见（召回扩大）；缺 status 但有 supersede 标记旧保留、新排除（召回缩小）；metadata 与列可不一致。ADR「选到同一批行」字面为假。
- C5 入口 FTS 分词统一不通过，子集论断为假：新旧查询集与索引集互非超集。反例：查「北京」内容「北边和京城」旧命中新漏检；`hello-world` 新索引只剩 `helloworld`，查 `hello` 漏检；单字查询系统性漏检。BM25 排序必变。

## D 写侧失败语义：不通过

- 「失败面严格小于」不成立：一致性失败面更小，可用性失败面严格更大。上游图谱失败文档照常写入且有 rebuild_graph_index 兜底，本服务整单拒绝且无重建。
- 抽取异常让文档写不进去（实测）：metadata 类型错误、孤代理字符等抛 TypeError/AttributeError/UnicodeEncodeError，整单拒绝；metadata 未经类型校验，无降级路径。超长文本持写锁放大（200k 字符生成 162 条 entry）。
- 错误不可辨识：抽取异常非 PortError，映射 500，本应 400 的入参问题变 500。附带 WriteResult.graph_entries 声明 int 实际 list。
- forget 半成品且不可重试（主要不通过项）：四步独立事务，图谱删除失败时文档已 deleted、图谱/source 残留，再次 forget 直接跳过，永久残留含全文 summary 的 entry。update() 改文本不重抽图谱，图谱静默过期。

## E 边界正确性

- 跨 space：内容层通过；节点匹配与邻居遍历无 scope 谓词，他 space 的边可作桥梁、hub 度数跨 space 计数，结构层跨界未声明未测试。
- persona 不通过：三路实现都有，但 SearchSpec 无 persona 字段、引擎硬编码 None，公开入口传不进，实际不过滤。测试只在 store 层直调，假绿。
- 归档排除存疑：三处口径不一（图谱路排除所有非 active、BM25 路 include_superseded、邻居遍历无过滤）；共享节点一端归档另一端失去扩展路径。
- 孤儿回收通过；共享节点存活通过（测试只验计数，_preserve_shared_edges 无测试）；forget 清理存疑（同 D）。
- 假绿排查：32 个 graph 测试无 skip/xfail/恒真断言；短板在边界组合五处空白。

## 建议处置

1. forget 默认路径包事务，或 deleted 重调用继续补删 graph/source（最高优先，涉及原文残留）。
2. 抽取前置事务外预检 + metadata 类型校验映射 InvalidRequestError；ADR-027「严格小于」改述为一致性/可用性取舍。
3. persona：SearchSpec 加字段接通，或登记为未实现并处理测试假绿。
4. C4/C5：改登记为已知差异并量化，或修迁移推断与单字守卫。
5. json_utils 偏离补登记；补失败类与边界组合测试。
6. 附带：architecture-decisions.md 里 ADR-026/027 标题挤在同一行，渲染吞标题。
