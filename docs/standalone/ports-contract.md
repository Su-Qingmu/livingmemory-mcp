# Ports 契约冻结稿 v1（M1 第一批）

> 状态：**已冻结**（ADR-022）｜冻结者：主架构师（MCode）｜日期：2026-12-18
> 代码位置：`livingmemory/ports/`（主架构师独占；Worker 只读）
> 依据：architecture.md §4、ADR-005/006/016/017/019/021、database-migration.md、identity-and-permission.md
> 变更流程：任何签名/DTO/错误语义变更必须由主架构师以 **ADR 追加**方式记录后再改代码；禁止 Worker 直接修改。

## 1. 代码位置与导入面

| 文件 | 内容 |
| --- | --- |
| `livingmemory/ports/errors.py` | 错误分类（PortError 及 11 个子类，含 code 与 http_status） |
| `livingmemory/ports/context.py` | RequestContext / AgentIdentity / SpaceGrant / TxHandle / 鉴权 helper |
| `livingmemory/ports/types.py` | 全部 DTO（frozen + slots） |
| `livingmemory/ports/{recall,search,write,document_store,vector_index,dialogue,reflection_queue,identity}.py` | 八个 Port |
| `livingmemory/ports/selftest.py` | 结构不变量自检（`python -m livingmemory.ports.selftest`） |

稳定导入面：`from livingmemory.ports import RecallPort, SearchPort, WritePort, DocumentStore, VectorIndex, DialogueIngestionPort, ReflectionQueue, AgentIdentityResolver`。

## 2. 八个 Port（签名以代码为准，此处为索引）

| Port | 方法 | 返回 | 关键约束 |
| --- | --- | --- | --- |
| **RecallPort** | `recall(ctx, query, *, k=5, space_ids=None, cursor=None, budget_tokens=None, track_access=True)` | SearchResult | k∈1..20；向量禁用时仍成功（degraded=True） |
| | `recent(ctx, *, limit=10, space_ids=None, track_access=False)` | SearchResult | 时间倒序，score=None |
| **SearchPort** | `search(ctx, spec: SearchSpec)` | SearchResult | k∈1..100；route_stats 四路计数 |
| | `get(ctx, memory_id, *, include_source=False, include_atoms=False)` | MemoryDetail | 不可见=NotFoundError（不泄露存在性） |
| | `list(ctx, *, space_ids=None, limit=20, cursor=None, statuses=("active",))` | MemoryPage | 游标分页，新→旧 |
| | `stats(ctx=None)` | MemoryStats | ctx=None 为本地管理路径 |
| **WritePort** | `write(ctx, atom: MemoryWrite, *, idempotency_key=None, tx=None)` | WriteResult | 单事务原子；去重阈值 0.92 保留 |
| | `update(ctx, memory_id, patch: MemoryPatch, *, tx=None)` | WriteResult | 文本变更需重建 FTS/向量 |
| | `supersede(ctx, old_memory_id, *, by_memory_id, reason=None, tx=None)` | None | 保留旧行；tx_to=superseded_at=now |
| | `archive(ctx, memory_ids, *, reason=None, tx=None)` | int | 软归档（可恢复） |
| | `forget(ctx, memory_ids, *, reason=None, tx=None)` | int | 软删除（移出 FTS/向量） |
| **DocumentStore** | `initialize() / close() / migrate()` | — / SchemaMigrationReport | 幂等；生命周期违规→ClosedError |
| | `transaction()` → TxHandle | AsyncContextManager | BEGIN IMMEDIATE，单写连接，无嵌套 |
| | `upsert(doc, *, tx=None) / upsert_many(docs, *, tx=None)` | int / list[int] | 同步 FTS 行（同事务） |
| | `update_fields(memory_id, fields, *, tx=None)` | bool | 白名单列 + metadata 合并 |
| | `touch_access(ids, *, access_time=None, increment=1, tx=None)` | int | 访问强化统计 |
| | `delete(memory_id, *, hard=False, tx=None)` | bool | 软删/硬删 |
| | `get / get_by_doc_id / get_many / list / iterate / count` | MemoryDoc(s)/int | iterate 按 id ASC 分批 |
| | `search_fts(match_expr, *, limit=10, query=None, tx=None)` | list[FtsHit] | match_expr 已由检索层分词 |
| | `rebuild_fts(*, batch_size=2000, resume=True, on_progress=None)` | FtsRebuildReport | 可续跑、幂等 |
| | `health()` | StorageHealth | quick_check + journal_mode + 计数 |
| | `create_vector_generation(meta, *, tx=None)` | int | 代际元数据入库（building/active 唯一性冲突→ConflictError） |
| | `update_vector_generation(g, *, state, vector_updated_at, built_count, total_count, last_memory_id, error, tx=None)` | None | 断点续跑游标与计数 |
| | `activate_vector_generation(g, *, tx=None)` | None | 原子切换（旧 active→retired） |
| | `get_vector_generation(g=None, *, tx=None)` | IndexMetadata/None | g=None 取 active |
| | `list_vector_generations(*, states=None)` | list[IndexMetadata] | 新→旧 |
| | `delete_vector_generation(g, *, tx=None)` | bool | 仅 retired/failed 可删 |
| **VectorIndex** | `initialize() / close()` | — | 缺 faiss/provider 不抛错，置 enabled=False |
| | `enabled` / `dimension`（属性）、`metadata()` | bool/int/IndexMetadata | 代际元数据（ADR-017） |
| | `add(ids, vectors, *, tx=None) / remove(ids, *, tx=None) / add_texts(ids, texts, *, embed=None, tx=None)` | — / int | FAISS id = documents.id |
| | `search_by_vector(vec, *, k=5, allowed_ids=None) / search_by_text(text, *, k=5, allowed_ids=None)` | list[VectorHit] | 禁用时 CapabilityUnavailableError |
| | `rebuild(source, *, embed=None, batch_size=64, resume=True, on_progress=None)` | RebuildReport | 新代际 building→active |
| | `checkpoint() / activate_generation(g) / cleanup_generations(keep=1)` | RebuildCheckpoint/None/— / int | 崩溃续跑 |
| | `stats() / reconcile(expected_ids, *, remove_orphans=True)` | VectorIndexStats / dict | 孤儿向量回收 |
| **DialogueIngestionPort** | `append(ctx, session, messages, *, idempotency_key=None, enqueue_reflection=True)` | IngestResult | 单事务；按 (session_id, message_id) 去重 |
| | `ensure_session(ctx, session) / get_session(ctx, session_id)` | SessionInfo | get 不可见→NotFoundError |
| | `get_messages(ctx, session_id, *, after_index=None, limit=50)` | tuple[StoredMessage, ...] | 升序，limit∈1..500 |
| **ReflectionQueue** | `enqueue(draft)` | EnqueueResult | 幂等键 f"{session_id}:{window_end_message_id}" |
| | `claim(worker_id, *, lease_seconds=60, limit=1)` | tuple[ReflectionTask, ...] | 原子领取，跨 worker 不重复 |
| | `heartbeat(task_id, worker_id, *, lease_seconds=60)` | bool | 租约丢失返回 False |
| | `complete(task_id, worker_id, result)` | None | 幂等 |
| | `fail(task_id, worker_id, error, *, retry_after=0.0, permanent=False)` | None | 退避/置死；error 需脱敏 |
| | `requeue_expired(*, now=None)` | int | 崩溃恢复 |
| | `get(task_id) / stats()` | ReflectionTask/None / QueueStats | |
| **AgentIdentityResolver** | `resolve(credential)` | AgentIdentity | 失败一律 AuthenticationError（不区分原因） |
| | `authorize(identity, *, space_id, need)`（**同步纯函数**） | SpaceGrant | 未授权→PermissionDeniedError |
| | `revoke(token_id)` | None | 幂等 |

## 3. 通用约定（冻结）

1. **时间**：全部 UTC epoch 秒（float），与上游一致；`None` = 未知/无界。
2. **DTO**：frozen + slots；构造只做廉价形状校验（ValueError = 编程错误）；用户输入校验由 Port 负责并抛 InvalidRequestError。
3. **序列化**：对外命中形状由 `MemoryHit.to_public_dict()` 定义，等价上游 contract/memory-recall/__init__.pyi 的 `MemoryHit{id,text,metadata{create_time,importance},score}`（额外键只增不改）。
4. **异步**：全部 I/O 方法为 coroutine；**唯二同步例外** = `AgentIdentityResolver.authorize`、`DocumentStore.transaction()`（返回异步上下文管理器）。禁在事件循环上做 >10ms 阻塞，重活走 `asyncio.to_thread`。
5. **取消**：await 中收到 CancelledError 必须回滚当前事务并向上传播，不得吞掉。
6. **并发**：同一 Port 实例可被多任务并发调用；写路径由单写连接串行化；WAL 下读并发。
7. **禁止回调**：Port 之间不得互相调用（唯一例外：`VectorIndex.rebuild(embed=...)` 接收注入的异步嵌入回调）。
8. **日志/错误**：消息与审计不得包含凭据、明文 token、记忆正文。
9. **幂等**：带 `idempotency_key` 的写调用重放必须返回首次结果（`idempotent_replay=True`）；同键不同载荷抛 `IdempotencyConflictError`。
10. **鉴权唯一入口**：所有 space 相关读写必须经 `ctx.check_read/check_write/resolve_*`（已封装于 context.py），客户端自报的 agent_id/space 只作意图。

## 4. 错误语义与 HTTP 映射（冻结）

| 异常 | code | HTTP | 触发场景 |
| --- | --- | --- | --- |
| InvalidRequestError | invalid_request | 400 | 参数越界/格式错误（k、limit、空 query、时间区间倒置） |
| AuthenticationError | unauthenticated | 401 | token 缺失/未知/吊销/agent 停用（不区分） |
| PermissionDeniedError | permission_denied | 403 | space 无对应 grant |
| NotFoundError | not_found | 404 | 目标不存在或不可见（不泄露存在性） |
| ConflictError / IdempotencyConflictError | conflict / idempotency_conflict | 409 | 状态冲突 / 同幂等键异载荷 |
| RateLimitedError | rate_limited | 429 | 令牌桶耗尽（带 retry_after → Retry-After） |
| CapabilityUnavailableError | capability_unavailable | 503 | 能力禁用（向量禁用、LLM provider 缺失） |
| TransientError | transient_failure | 503 | 可重试基础设施故障 |
| ClosedError | port_closed | 503 | 生命周期违规（未初始化/已关闭） |
| TransactionBoundaryError | transaction_boundary | 500 | 事务句柄误用（嵌套/跨实例/已提交） |
| DataIntegrityError | data_integrity | 500 | 校验和不符、取代链断裂、代际元数据不一致 |
| 非 PortError 异常 | internal_error | 500 | 视为缺陷；入口层不得暴露堆栈 |

要点：**向量禁用不是错误**——Recall/Search/Write 必须正常返回（degraded=True、vector_status="disabled"、vector_indexed=False）；只有直接对禁用 VectorIndex 调 add/search/rebuild 才抛 CapabilityUnavailableError。

## 5. 事务边界矩阵（冻结）

| 操作 | 原子性 | tx 参数 | 说明 |
| --- | --- | --- | --- |
| `DocumentStore.upsert / upsert_many / update_fields / touch_access / delete` | 单调用即单事务 | 支持 | 与 FTS 行同步在同一事务 |
| `DocumentStore.rebuild_fts` | 分批提交（每批原子，可续跑） | 不支持 | 全量重建允许中途失败后续跑 |
| `WritePort.write` | **整块原子**：documents + FTS + atoms + graph + source + 幂等记录 | 支持（传入则并入调用方事务） | 向量写入在提交后异步补做，失败不回滚（vector_indexed=False） |
| `WritePort.update / archive / forget` | 单事务 | 支持 | supersede 同时写 tx_to/valid_to |
| `WritePort.supersede` | 单事务（新旧两行） | 支持 | 幂等 |
| `DialogueIngestionPort.append` | 单事务：session + messages + 计数器 + 可选反思任务 | 不支持 | 按 message_id 天然幂等 |
| `ReflectionQueue.*` | 每方法单事务 | 不支持 | claim 原子租约；complete 幂等 |
| `VectorIndex.add/remove` | FAISS 侧「临时文件 + os.replace」原子落盘；SQLite 元数据随 tx | 支持（元数据） | 失败不回滚已提交文档，交由 reconcile 修复 |
| `VectorIndex.rebuild` | 新代际隔离；每批 checkpoint；activate 单事务原子切换 | 不支持 | 崩溃后续跑，旧代际保留至切换成功 |
| 所有读方法 | 无写副作用（track_access 除外） | 支持（读己写） | 读走复用连接，WAL 下不阻塞写 |

嵌套/并发 `transaction()`：抛 TransactionBoundaryError（v1 无 savepoint）。

## 6. 生命周期与启动顺序（冻结）

```
DocumentStore.initialize() → DocumentStore.migrate() → VectorIndex.initialize()
   → AgentIdentityResolver.ready → DialogueIngestionPort.ready → ReflectionQueue.ready
   → RecallPort/SearchPort/WritePort 可用（HTTP/MCP 入口开始接单）
... 关闭（反向）：入口停收 → 反射 worker 停机 → 队列 flush → VectorIndex.close()
   → DocumentStore.close()
```
规则：`initialize()/close()` 幂等；未初始化或已关闭调用抛 ClosedError；启动失败必须 fail-fast 且不半启动（HTTP 入口不得在依赖未就绪时接单）。

## 7. 降级语义（BM25-only，ADR-016）

- 无 embedding provider 或无 faiss：`VectorIndex.enabled=False`、`dimension=0`；写入跳过向量（vector_indexed=False）；召回走 BM25 + Graph，`SearchResult.vector_status="disabled"`、`degraded=True`。
- health/stats 必须显式暴露 `vector=disabled`。
- 所有向量相关测试必须同时覆盖 disabled 分支（W3 负责）。

## 8. 所有权、门禁与验收

- **所有权**：`livingmemory/ports/**` 主架构师独占；Worker 只读（见 subagent-work-allocation.md §5）。
- **门禁 1（结构）**：`python -m livingmemory.ports.selftest` 必须 OK（已纳入 CI 计划）。
- **门禁 2（解耦）**：`livingmemory/ports/` 与检索/应用层（`livingmemory/core/`）**禁止** import sqlite3/aiosqlite/faiss；SQLite 只允许出现在 `livingmemory/storage/`，faiss 只允许出现在 `livingmemory/vector/`。
- **门禁 3（无第二套存储）**：任何模块不得自行 `CREATE TABLE`/直接读写业务表（迁移工具的只读导出与 staging 除外）。
- **W3 契约测试**：`tests_new/contract/` 对全部 8 个 Port 做可替换性验证（假实现必须能通过同一套契约断言）。

## 10. 冻结修订 A1（M1 第一批启动前，主架构师）

**动机**：冻结稿 v1 未提供向量代际元数据的写入通道，而 VectorIndex 适配器不得自开 SQLite 连接（违反 ADR-005 单写连接与「存储实现唯一」门禁）。

**修订**：DocumentStore 增加 6 个向量代际方法（create / update / activate / get / list / delete_vector_generation），所有 vector_index_generations 的 SQL 仍集中在 storage 层；livingmemory/vector/** 只调用这些方法（跨包依赖方向：vector → DocumentStore 端口，不反向）。ADR-022 已记录该修订，冻结点其余内容不变。

## 11. 冻结修订 A2：M1.5 全表迁移用的两个存储方法（2026-12-19，ADR-023）

**动机**：M1.5 要把图谱/原子/会话等上游运行时表搬进新库。若让迁移工具自己写业务表 SQL，就会出现第二套存储实现（违反「存储实现唯一」门禁）；若为此新增一整套表访问端口，则八端口清单被稀释。

**方案**：在 DocumentStore 上增加两个**迁移专用**方法，语义窄、可用白名单机械校验：

| 方法 | 签名 | 语义 |
| --- | --- | --- |
| import_legacy_rows | `(table, columns, rows, *, tx=None) -> int` | 向一张**被移植的运行时表**批量 INSERT；表名必须在 `PORTABLE_LEGACY_TABLES` 内；列必须存在于该表 DDL；行宽必须一致；普通 INSERT（不 upsert）→ 唯一键冲突抛 ConflictError 并整体回滚；**不解析外键**（调用方按父→子顺序导入并自行报告悬空引用）；返回插入行数 |
| rebuild_fts_table | `(fts_table, *, batch_size=2000, tx=None) -> int` | 从基表重建一个被移植的 FTS 索引；表名必须在 `PORTABLE_FTS_TABLES` 内；内容为 kernel 预处理文本（jieba 词元 + CJK 二字组），与冻结 schema 的 `tokenize='unicode61'` 一致；分批且可重复执行不产生重复行；返回索引行数 |

**冻结集合**：

- `PORTABLE_LEGACY_TABLES`：memory_atoms、atom_store_fts_state、graph_nodes、graph_edges、graph_entries、graph_entry_nodes、memory_sources、memory_profiles、memory_profile_history、sessions、messages、external_api_keys、external_api_idempotency。
- `PORTABLE_FTS_TABLES`：memory_atoms_fts、livingmemory_graph_entries_fts。
- 冻结核心对象（documents、livingmemory_memories_fts、lm_schema_version、vector_index_generations）**不在**上述集合内：它们由各自的专用方法管理。

**错误语义**：表/列未知、行宽不符 → InvalidRequestError；唯一键冲突 → ConflictError；busy/磁盘满 → TransientError；生命周期违规 → ClosedError。

**所有权**：`livingmemory/ports/**` 仍由主架构师独占；实现落在 `livingmemory/storage/**`；测试落在 `tests_new/storage/**`（W1）与 `tests_new/{fixtures,parity,integration}/**`（W3）。

### A3 澄清（2026-12-19，W3-ext 实测反馈后由主架构师补齐，追加式）

针对 §11 的三处未明边界，现冻结如下（与 §11 并行生效，不覆盖上文）：

1. **`rebuild_fts_table` 的行数口径**：索引行数 = **可索引行数**（默认按基表全部行索引，**不**按 status / expires_at 过滤）；返回值 = **当前索引总行数**。重复执行时表内行数**不得增长**（幂等），返回值仍为当前索引总行数。
2. **`import_legacy_rows` 的列校验边界**：列必须存在于目标表 DDL（以 `PRAGMA table_info` 为准），未知列 → `InvalidRequestError`；行宽必须等于列数，否则 `InvalidRequestError`；普通 INSERT 不做 upsert，唯一键冲突 → `ConflictError` 且整体回滚。
3. **迁移导入路径不得触发外键强制**：冻结 schema 的 ATOM_SCHEMA_STATEMENTS 含 `PRAGMA foreign_keys = ON`，但**迁移导入路径必须允许写入悬空引用**（老库本就存在指向已删文档的原子与图谱边）。悬空引用由迁移工具**逐条计数并写进报告**，不得在导入阶段拒绝，也不得静默丢弃。业务写路径是否启用 FK 另议。

### A4 澄清（2026-12-19，M1.5 集成实测后由主架构师补齐，追加式）

与 §11、A3 并行生效，不覆盖上文。

1. **`import_legacy_rows` 是纯搬运**：该方法不修改任何值（普通 INSERT）。文档 id 重映射与 FTS 格式标记改写都发生在**迁移工具层**（`livingmemory/migrations/runtime_importer.py`），且必须逐条登记进迁移报告的 `transformations`（字段：`table` / `kind` / `column` / `rows` / `samples` / `before` / `after` / `reason`）。
2. **状态表的格式标记由目标库决定**：`atom_store_fts_state.fts_format` 记录 FTS 索引的构建口径，迁移后写为 `tokenized`（新库恒用 kernel 分词重建 `memory_atoms_fts`）。该键是本批次唯一允许的语义改写；该表其余键值必须逐字相等。验收口径据此收窄为「12 张数据表逐字相等 + 1 张状态表除 `fts_format` 一键外逐字相等」。
3. **对账读取范围**：迁移对账读取目标端时必须覆盖全部四种文档状态（active / archived / superseded / deleted），**不得复用默认只返回 active 的查询**（默认查询 `DocumentQuery.statuses` 的记忆读取语义不变）。
4. **关系完整性对账清单**（冻结）：atoms.parent_memory_id→documents.id、graph_edges.source_node_id/target_node_id→graph_nodes.id、graph_entries.edge_id→graph_edges.id、graph_entry_nodes.entry_id→graph_entries.id、graph_entry_nodes.node_id→graph_nodes.id、messages.session_id→sessions.session_id、memory_profile_history.profile_id→memory_profiles.id、memory_sources.memory_id→documents.id、graph_edges.source_memory_id→documents.id、graph_entries.source_memory_id→documents.id、graph_entries.vector_doc_id→documents.id、external_api_idempotency.memory_id→documents.id。

## 12. 冻结修订 A5：W2a 引擎接线的查询过滤扩展（2026-12-23，ADR-025）

与 §10（A1）、§11（A2/A3/A4）并行生效，**不覆盖**上文。

1. **`DocumentQuery` 新增四个可选过滤字段**（缺省行为不变）：

   | 字段 | 类型 | 语义 |
   | --- | --- | --- |
   | `session_ids` | `tuple[str, ...] | None` | `session_id IN (...)`；为空/None 表示不过滤 |
   | `persona_id` | `str | None` | `persona_id = ?` |
   | `origins` | `tuple[str, ...] | None` | `origin IN (...)`；取值必须属于 owner/agent/untrusted/system |
   | `before` | `tuple[float, int] | None` | 新→旧游标：`(created_at, id)` 严格更旧（游标分页用） |

2. **动机**：上游 BM25 路线在 LIMIT **之前**用 SQL 过滤作用域与状态（源码注释：*"Apply scope and status before LIMIT so other sessions cannot crowd out hits"*）。独立服务的过滤下推到存储层，作用域过滤必须进 SQL；若在引擎层事后过滤，其他空间的行会挤占候选池 —— 那是改算法，不是移植。
3. **边界**：`session_ids` 的元素必须是非空字符串；`persona_id` 必须是非空字符串或 None；`origins` 含非法取值 → `InvalidRequestError`；`before` 必须是 (number, 非负整数) 二元组，否则 `InvalidRequestError`。
4. **不变量**：`DocumentQuery.statuses` 的默认**记忆读取语义不变**（仍为 `("active",)`）；A5 只增加可选字段，不改变任何既有字段的默认值与含义。迁移对账仍须显式覆盖全部四种状态（A4.3 不变）。
5. **所有权**：本次扩展由主架构师（契约独占者）实施，SQL 实现落在 `livingmemory/storage/**`；引擎层只构造 `DocumentQuery`，不写 SQL。

## 13. 冻结修订 A6：W2b1 的 atom / source 端口方法（2026-12-24，ADR-026）

与 §10（A1）、§11（A2/A3/A4）、§12（A5）并行生效，**不覆盖**上文。

1. **`DocumentStore` 新增 7 个方法**（八端口清单不变）：

| 方法 | 签名 | 语义 |
| --- | --- | --- |
| `insert_atoms` | `(parent_memory_id: int, atoms: Sequence[MemoryAtom], *, tx=None) -> list[int]` | 插入一条记忆的原子；存储层重算时间派生字段（created_at / last_accessed_at / ttl_days / decay_type / expires_at）；每个原子在同事务内写一行 FTS；返回新 atom id（输入顺序） |
| `list_atoms_by_parent` | `(parent_memory_id: int, *, tx=None) -> list[MemoryAtom]` | 按 id ASC 返回该记忆的原子 |
| `delete_atoms_by_parent` | `(parent_memory_id: int, *, tx=None) -> int` | 删除该记忆的原子及其 FTS 行，返回删除行数 |
| `count_atoms` | `(*, tx=None) -> int` | 原子总数 |
| `upsert_memory_source` | `(memory_id: int, source: Sequence[Mapping[str, Any]], *, tx=None) -> None` | 写入一条记忆的原文消息（按 memory_id upsert，JSON 数组） |
| `get_memory_source` | `(memory_id: int, *, tx=None) -> list[Mapping[str, Any]] | None` | 读取原文消息；不存在返回 None |
| `delete_memory_source` | `(memory_id: int, *, tx=None) -> int` | 删除原文消息，返回删除行数 |

2. **事务规则**：与既有端口一致 —— `tx=None` 自带一个事务，`tx=<handle>` 并入调用方事务且不自行提交/回滚。
3. **错误语义**：未知表/列 → InvalidRequestError；唯一键冲突 → ConflictError；busy/磁盘满 → TransientError；生命周期违规 → ClosedError。
4. **原子性要求**：`WritePort.write` 的写入集合为 documents + FTS + atoms + source，**同一事务**：任一环节失败 → 全部回滚（§5）。上游在 atom 失败时会留下已提交文档，本服务不复制该行为（ADR-026）。
5. **所有权**：契约由主架构师独占；实现落在 `livingmemory/storage/{atom_store,source_store}.py`，`DocumentStore` 仅做委托；引擎层只调用端口方法，不出现 SQL。
6. **与 A5 的关系**：`DocumentQuery` 的过滤字段不适用于原子检索（原子检索属 W2b2），本批只用 `parent_memory_id` 精确取原子。
## 14. 冻结修订 A7：W2b2 的图谱端口方法（2026-12-24，ADR-027）

与 §10（A1）、§11（A2/A3/A4）、§12（A5）、§13（A6）并行生效，**不覆盖**上文。

1. **`DocumentStore` 新增 7 个方法**（八端口清单不变）：

| 方法 | 签名 | 语义 |
| --- | --- | --- |
| `store_graph_structure` | `(nodes: Sequence[GraphNode], edges: Sequence[GraphEdge], entries: Sequence[GraphEntry], *, tx=None) -> list[int]` | 写入一条记忆的图谱节点/边/入口；每个入口在同事务内写一行 FTS；返回新入口 id |
| `delete_graph_for_memory` | `(source_memory_id: int, *, tx=None) -> int` | 删除该记忆的图谱产物（入口 / 边 / 孤儿节点），返回删除的入口数 |
| `search_graph_entries` | `(fts_query: str, *, limit=10, space_ids=None, persona_id=None, tx=None) -> list[dict[str, Any]]` | 图谱入口 FTS 检索；scope / persona 过滤在 SQL 中先于 LIMIT |
| `search_graph_node_ids` | `(tokens: Sequence[str], *, limit=20, tx=None) -> list[int]` | 返回 canonical_value 命中词元的节点 id |
| `list_graph_entries_for_nodes` | `(node_ids: Sequence[int], *, limit=20, space_ids=None, persona_id=None, tx=None) -> list[dict[str, Any]]` | 一跳扩展：与这些节点相连的入口 |
| `list_graph_neighbor_node_ids` | `(node_ids: Sequence[int], *, limit=20, tx=None) -> list[int]` | 通过 active 边相邻的节点 id |
| `graph_stats` | `(*, tx=None) -> dict[str, int]` | 图谱节点 / 边 / 入口计数 |

2. **scope 口径**：`graph_entries.session_id` 物理列承载 `space_id`（ADR-027）。`space_ids` 为 None 表示不过滤，单值为 `= ?`，多值为 `IN (...)`；过滤在 LIMIT 之前。`persona_id` 为 None 表示不按人格过滤。
3. **事务规则**：与既有端口一致 —— `tx=None` 自带一个事务，`tx=<handle>` 并入调用方事务且不自行提交/回滚。
4. **原子性要求**：`WritePort.write` 的写入集合为 documents + FTS + atoms + **graph** + source，**同一事务**：任一环节失败 → 全部回滚。§5 已冻结该原子集（"documents + FTS + atoms + graph + source + 幂等记录"），本修订只补齐实现该原子集所需的端口方法。
5. **错误语义**：与既有端口一致 —— 未知表/列 → InvalidRequestError；唯一键冲突 → ConflictError；busy/磁盘满 → TransientError；生命周期违规 → ClosedError。
6. **所有权**：契约由主架构师独占；实现落在 `livingmemory/storage/graph_store.py`，`DocumentStore` 仅做委托；引擎层只调用端口方法，不出现图谱 SQL。
7. **与 A5 / A6 的关系**：`DocumentQuery` 的过滤字段仍不适用于图谱检索（图谱有自己的 scope 列）；A6 提到的原子 scope 检索路仍属 W2b2/M4 的后续项，本批未做。
## 15. 冻结修订 A8：W2c 的向量 scope 与图谱向量端口方法（2026-12-25，ADR-029）

与 §10（A1）、§11（A2/A3/A4）、§12（A5）、§13（A6）、§14（A7）并行生效，**不覆盖**上文。

1. **`DocumentStore` 新增 3 个方法**（八端口清单不变）：

| 方法 | 签名 | 语义 |
| --- | --- | --- |
| `list_document_ids` | `(*, space_ids=None, persona_id=None, statuses=("active",), tx=None) -> list[int]` | in-scope 文档 id（升序）；向量路 scope 前置过滤的候选集，检索前收敛、与 BM25/Graph 同口径（过滤先于 LIMIT）。空结果 = 无候选，不是无过滤 |
| `update_graph_entry_vector_doc_ids` | `(entry_vector_doc_ids: Mapping[int, int], *, tx=None) -> int` | 把图向量文档 id 写回 `graph_entries.vector_doc_id`（上游 `update_entry_vector_doc_ids` 接缝）；上游 manager 只写第一条入口，本端口按传入映射原样写；返回更新行数 |
| `list_graph_vector_entries` | `(*, space_ids=None, persona_id=None, tx=None) -> list[dict[str, Any]]` | 带 `vector_doc_id` 的图谱入口（entry_id / source_memory_id / vector_doc_id / content / metadata），scope/persona 在 SQL 中先于任何向量 LIMIT 过滤，非 active 源文档排除；图向量路的候选集与回读来源 |

2. **scope 口径**：`space_ids` 为 None 表示不过滤，单值为 `= ?`，多值为 `IN (...)`（与 A7 一致）；图谱侧 scope 列仍承载 `space_id`（ADR-027）。引擎层把空 space 元组解释为「无可读空间」并短路返回空，不调用端口做无过滤检索。
3. **事务规则**：与既有端口一致 —— `tx=None` 自带一个事务，`tx=<handle>` 并入调用方事务且不自行提交/回滚。图向量索引本身在事务外（提交后补做，失败不回滚文档，`vector_doc_id` 保持 NULL 由关键词腿兜底）。
4. **所有权**：实现落在 `livingmemory/storage/{document_store,graph_store}.py`，`DocumentStore` 仅做委托；引擎层只调用端口方法，不出现 SQL。签名快照与 fake 已同步（`tests_new/contract/`）。
## 16. 冻结修订 A9：stats 按 grant 收口（2027-01-01，P0 产品化）

与 §10–§15 并行生效，**不覆盖**上文。背景：`SearchPort.stats(ctx)` 此前忽略 ctx，
文档/原子/图谱/向量计数均为全库全局值，任一 namespace 的调用方都能看到其他
空间的总数（计数侧信息泄露）。工具层虽有 grant 检查，计数本身未过滤。

1. **签名扩展（只增可选参数，旧调用兼容）**：

| 方法 | 新签名 | 语义 |
| --- | --- | --- |
| `SearchPort.stats` | `(ctx=None, *, space_ids=None) -> MemoryStats` | `ctx=None` 为可信本地管理路径，计全库；带 ctx 时全部计数只限可读空间，`space_ids` 进一步收窄且逐个校验可读（不可读 → PermissionDeniedError）；无可读空间 → 全零，绝不回退全局 |
| `DocumentStore.count_atoms` | `(*, space_ids=None, tx=None) -> int` | 按父文档 `space_id` 过滤；空元组 = 0 |
| `DocumentStore.graph_stats` | `(*, space_ids=None, tx=None) -> dict[str, int]` | entries/edges 按源文档空间过滤，nodes 取 scoped entries 链接节点与 scoped edges 端点的并集；空元组 = 全零 |
| `VectorIndex.stats` | `(*, allowed_ids=None) -> VectorIndexStats` | `count` 只计 `allowed_ids` 内的向量；None 计全索引 |

2. **调用方口径**：MCP `stats` 工具与 Dashboard `/api/stats` 均传
   `space_ids=(namespace,)`，返回新增 `scope: "namespace"`（原 Dashboard 的
   `scope: "global"` 已随本次收口变更）。引擎对不支持 `allowed_ids` 的外部
   向量实现不回退全局计数，scoped 时报 0。
3. **所有权**：SQL 仍只在 `livingmemory/storage/**`；签名快照与 fake 已同步
   （`tests_new/contract/`），隔离测试在 `tests_new/engine/test_stats_scoping.py`。
## 17. 冻结修订 A10：FAISS WAL 日志 + 节流 checkpoint（2027-01-01，P0 产品化）

与 §10–§16 并行生效，**不覆盖**上文。§5 中 `VectorIndex.add/remove` 的
「临时文件 + os.replace 原子落盘」口径由本节修订为 WAL 口径：旧实现每次
写都全量重写索引文件，n 次写总成本 O(n²)。

1. **确认写入语义（不弱化）**：`add/remove/reconcile` 在返回成功前，先把
   本次变更追加到 `faiss/faiss-journal.bin` 并 `fsync`（新建文件时另
   fsync 目录）。崩溃（kill -9 / 断电）后 `initialize()` 把 journal 记录
   重放到 checkpoint 索引之上；已确认写入不丢。记录按 memory id 幂等
   （add 替换、remove 不存在 id 为空操作），重复重放无害。
2. **节流 checkpoint**：全量索引文件只在以下任一条件触发时重写——
   journaled 操作数 ≥ 64、journal 字节 ≥ 8 MiB、最老待 checkpoint 记录
   年龄 ≥ 5 秒（后台定时），以及 `close()` 关闭 flush / 显式 `flush()`。
   重写走临时文件 + fsync + `os.replace` + 目录 fsync，成功后截断
   journal。checkpoint 与变更共用同一把锁，不存在快照与截断之间漏写。
3. **崩溃恢复细节**：journal 记录带长度前缀 + CRC32；重放停在首个不完整/
   CRC 不符记录（只能是未返回成功的尾部写，丢弃正确）并截断坏尾。
   代际不匹配或维度不匹配的记录不重放；rebuild / activate_generation
   切换代际时清空 journal，旧代际记录永不重放进新索引。
4. **延迟上限说明**：耐久性不依赖节流参数（每写 fsync journal）；
   节流参数只 bound journal 大小与重启重放量（默认 ≤64 条 / 8 MiB /
   5 秒窗口）。`stats().persisted` 在索引文件存在或 journal 非空时为真。
5. **所有权**：journal 实现在 `livingmemory/vector/journal.py`（faiss 仍
   只出现在 `livingmemory/vector/**`）；崩溃恢复与节流测试在
   `tests_new/vector/test_journal_checkpoint.py`。
