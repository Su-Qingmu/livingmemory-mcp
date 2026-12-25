# 架构决策记录（ADR）—— M0 冻结稿 v1

> 每条 ADR：状态 / 背景 / 决定 / 后果 / 替代方案。M1 起凡与本文冲突的实现都应先改本文件。

## ADR-001 单实例 HTTP 服务为唯一权威
- **背景**：原设想曾考虑 stdio（每客户端一个进程）；多进程写同一 SQLite 与统一反思队列无法协调。
- **决定**：常驻单进程 HTTP 服务（默认 127.0.0.1，绑定可配）；stdio 仅作为薄代理转发到 HTTP。
- **后果**：写入路径单一；队列/幂等/锁语义简单；代价是需要常驻进程与端口管理。
- **替代**：多进程 WAL 直写（拒绝：反思 worker 竞争、索引一致性难保证）。

## ADR-002 MCP 协议 2026-07-28 + Python SDK v2（基线 2.3.0）
- **背景**：上游 bridge 停在 2024-11-05；2026-07-28 已移除协议级会话与 GET 流端点，服务端不得主动请求客户端（MRTR）。
- **决定**：新 MCP Server 目标 2026-07-28；SDK 锁 2.3.0；不使用任何服务端会话状态；工具设计保持无状态调用。
- **后果**：需要 SDK v2 集成 Spike（M3 第一件事）：验证 Streamable HTTP 挂载方式与 stdio 代理共存；旧客户端兼容交给 SDK 的版本协商。
- **未验证**：SDK 2.3.0 的具体 API 形态未在本机验证（M3 Spike 解决）。

## ADR-003 保留原内核算法与默认参数
- **决定**：BM25（FTS5+jieba+二字组）、RRF(k=60)、融合与终排权重、衰减 0.005、去重 0.92、整合 0.7、TTL 表、三阶段过期——原样保留；只允许通过配置改动。
- **后果**：迁移风险集中在依赖替换而非算法正确性；上游测试可作为回归基线（见 testing-baseline.md）。

## ADR-004 向量层：VectorIndex 端口 + FAISS 适配器 + BM25-only 降级
- **背景**：上游向量检索寄生宿主 FaissVecDB 与 embedding provider；requirements 无 faiss。
- **决定**：自建 FAISS 适配器（faiss-cpu）；维度与模型指纹入库（embedding_model/dimension/version）；保留索引重建能力；无 faiss/无 embedding 时服务以 BM25-only 模式启动（写入跳过向量、召回走 BM25+图谱）。
- **后果**：M1 需要索引重建工具；性能画像同上游（Flat/暴力量级，十万级需重新评估）。

## ADR-005 SQLite 单库 + WAL + 单写连接 + 版本化迁移
- **决定**：单库文件；启动探测 WAL（不支持回退 rollback journal）；busy_timeout=10000；写事务集中；新迁移器（version 表 + 顺序迁移 + 备份钩子）。禁止对原库原地做破坏性迁移（见 database-migration.md）。

## ADR-006 身份模型：token → agent → space → grant，服务端强制
- **决定**：沿用上游 external API 的 key 设计（SHA-256 只存哈希、一次性明文、限流、审计）并扩展 agent_id 与 space 白名单；所有入口统一经 AgentIdentityResolver；SQL 层强制 scope 过滤。
- **后果**：MCP 工具不再接受任意 scope_id 作为权限（仅作目标空间意图，必须落在 grant 内）。

## ADR-007 反思与生命周期任务：SQLite 持久队列（claim/lease/幂等）
- **决定**：反思任务落表（唯一键 = (session_id, window_end_message_id)）；worker 以 claim/lease 消费；失败退避重试；启动做恢复扫描。生命周期任务（衰减/归档）保留上游语义，但运行状态同样持久化。

## ADR-008 documents 自有化（脱离宿主 DocumentStorage）
- **决定**：M1 建立自有 documents 表（物理列 + metadata JSON 兼容）；原库只读导出；FTS/向量重建。json_extract 表达式索引可保留，但目标是把高频过滤字段提升为物理列（见 database-migration.md）。

## ADR-009 不实现 WebUI，page_api 全量保留为参考
- **决定**：page_api.py / page_api_modules/ / pages/ 不移植（D 级）；管理面先以 CLI 与最小 HTTP 管理端点承担。

## ADR-010 代码组织：上游路径保留，新建服务包
- **决定**：新服务包 livingmemory/（app / core / adapters / ports / mcp_server / identity / queue）；从上游移植的文件保持相对路径与文件名，降低同步成本。

## ADR-011 上游同步策略
- **决定**：fork 工作流；分支 standalone/mcp-service；上游每次 release 后评估同步；上游修复（如 2.18.1 图谱慢查询修复）优先并入内核文件。
- **后果**：新服务包与上游保持文件级映射；禁止在移植分支上顺手重构上游文件结构。

## ADR-012 未决事项（M1 前必须闭环）
1. MCP SDK v2 的 HTTP 挂载与 stdio 代理技术 Spike（未验证）。
2. embedding provider 选择（本地模型 vs 远端的默认与超时策略）。
3. 反思 worker 并发度与单任务 token 上限（成本闸门）——需要基线数据。

---

## M0.1 新增决策（2026-12-18 审查后；原 ADR 不覆盖，仅追加）

### ADR-013 Python 3.12 为 V1 正式基线
- **背景**：本机为 3.14；CI 为 3.12，ruff target py310，AstrBot 官方支持面 3.10–3.12。
- **决定**：V1 开发/测试/验收统一使用 **Python 3.12 独立环境**（`reference/python 3.12.16` standalone 或等价）；3.14 仅作可选快速验证，不作为验收依据。
- **后果**：新增/修改依赖必须声明 3.12 兼容；弃用 API（asyncio.iscoroutinefunction 等）按 3.12 语义评估。
- **二次修订（2026-12-18，依据实测；不覆盖上文）**：V1 开发与运行基线改为 **Python 3.14（本机）**，**3.12 为兼容下限**。依据：① 本机 3.14.2 装齐 AstrBot @ a5fc0af 全依赖后按 CI 方式跑完整套件：**1762 passed / 1 failed（仅 Node 资产用例）/ 0 errors**，eval 门禁 2 passed，覆盖率 **86%**（门禁 84%）；② faiss-cpu 1.16.1 提供 cp314 win_amd64 轮子且实装成功；③ AstrBot 声明 requires-python >=3.12 并含 3.13/3.14 条件依赖。向下兼容由 ADR-021（双版本 CI 矩阵 + 禁用清单）保证；3.12 侧本地未实跑。

### ADR-014 faiss-cpu 兼容性更新（修订旧描述）
- **旧描述作废**：此前记录的 faiss 在 Python 3.14 无 wheel / 不可用不成立。
- **实测（2026-12-18）**：PyPI faiss-cpu 最新 1.16.1（2026-12-04）提供 **cp314-cp314-win_amd64 轮子**，在本机 3.14 venv `pip install faiss-cpu` 成功（17.4 MB）。
- **决定**：V1 仍以 3.12 为基线安装 faiss-cpu（同版本号），VectorIndex 端口封装，禁止业务层直接 import faiss。

### ADR-015 召回质量门槛与分路统计
- **决定**：迁移对拍通过线 = **Recall@5 宏平均 ≥ 95%**；**分路统计** BM25 / Vector / Graph / Hybrid；同时记录 top-5 重叠率与 RRF 前后变化。任一路低于门槛即视为回归，需定位到具体模块。
- **后果**：M1 需要一套离线评测夹具（可复用上游 tests/eval + baseline.json 思路）。

### ADR-016 Embedding Provider 不指定厂商 + BM25-only 保证
- **决定**：配置层默认 provider = 空；无 provider 时：写入跳过向量、召回 BM25+图谱、health 报 vector=disabled；所有向量相关测试必须同时覆盖 disabled 分支。

### ADR-017 索引代际与 embedding 元数据
- **决定**：向量索引以 generation 管理（create/switch/cleanup），元数据：embedding_model、dimension、version、fingerprint、generation、created_at、vector_updated_at；模型或维度变化 → 新代际重建（延续上游影子代际语义）。

### ADR-018 反思成本闸门（显式化）
- **决定**：① 单任务 token 上限（默认按窗口消息数上限 + 截断策略）；② 单批窗口上限（沿用上游 max_segments_per_run=10）；③ 触发阈值（轮次 10 / 空闲 180 分钟，沿用上游默认）；④ 失败退避（指数退避 + 最大重试次数）；⑤ 幂等去重键 (session_id, window_end_message_id) 与内容哈希；⑥ 队列并发上限（worker 数可配，默认 1）。
- **未定**：具体 token 上限数值需要在 M1 用真实会话样本测算后写死（当前记为待实测）。

### ADR-019 双时态定义（valid time + transaction time）
- **valid time**：事实在现实中成立的区间（valid_from / valid_to），来源 = 上游 observed/superseded 语义扩展。
- **transaction time**：系统记录该事实的时间（tx_from = 写入时刻；tx_to = 被取代/失效的系统时刻）。
- **用法**：召回默认只看 valid（valid_to IS NULL 且未被 supersede）；冲突追溯与审计可按 tx 时间线回放。字段设计见 database-migration.md §9。

### ADR-020 MCP SDK 2.3.0 依赖声明核对结论
- **实测（PyPI JSON，2026-12-18）**：mcp 2.3.0 仅发布 py3-none-any wheel + sdist；requires_dist = anyio(≥4.10 当 Python≥3.14，否则 ≥4.9)、httpx2≥2.10.0、jsonschema≥4.20.0、mcp-types==2.3.0、opentelemetry-api≥1.28.0、pydantic≥2.12.0、pyjwt[crypto] 等。
- **决定**：锁 mcp==2.3.0 + mcp-types==2.3.0；新增 httpx2 / pyjwt[crypto] / opentelemetry-api 依赖声明；pydantic 下限提升到 >=2.12.0（高于当前 2.x 约束）。

### 修订记录（对既有 ADR 的影响）
- ADR-002：协议 2026-07-28 + SDK 2.3.0 维持；补依赖声明（ADR-020）。
- ADR-004：向量层维持；faiss 兼容描述更新（ADR-014）。
- ADR-012 未决事项：第 1 项（SDK Spike）仍在；第 3 项（成本闸门）由 ADR-018 部分闭环（数值待实测）；embedding provider 选择由 ADR-016 改为「不指定厂商」。

### ADR-021 向下兼容策略（3.14 开发 / 3.12 验收）
- **背景**：本机仅有 Python 3.14；上游 CI 与 AstrBot 开发目标是 3.12（`requires-python >=3.12`，且带 3.13/3.14 条件依赖）。3.14 上能跑的源码不自动等于 3.12 可运行。
- **决定**：采用「高版本开发、低版本验收」：
  1. 新服务声明 `requires-python = ">=3.12"`；
  2. **禁用 3.13/3.14 专属特性**：t-string（PEP 750，3.14）、compression.zstd（3.14）、annotationlib（3.14）、typing.TypeIs / warnings.deprecated（3.13）、asyncio.Queue.shutdown（3.13）等；
  3. 弃用 API 用跨版本可用写法替换（例：inspect.iscoroutinefunction 取代 asyncio.iscoroutinefunction；显式创建事件循环取代 get_event_loop_policy）；
  4. **CI 双版本矩阵**：3.12 与 3.14 都跑测试，任一失败即阻断（向下兼容由 CI 持续验证，本地无需安装 3.12）；
  5. 依赖用区间声明（沿用上游风格），不以 3.14 的解析结果做硬锁；ruff target-version 与上游保持一致（py310，移植文件）/新代码可 py312。
- **后果**：本机 3.14 即主开发环境；向下兼容责任转移到 CI 与声明。若 CI 不可用，回退本地 3.12 standalone（下载方案已备，未落地）。
- **未验证**：3.12 侧尚未实跑（CI 或本地 standalone 待执行）。

### ADR-022 Ports 契约冻结 + 核心 Schema 冻结（M1 第一批，2026-12-18）
- **决定**：冻结八个 Port（RecallPort / SearchPort / WritePort / DocumentStore / VectorIndex / DialogueIngestionPort / ReflectionQueue / AgentIdentityResolver），实现于 `livingmemory/ports/`（主架构师独占），契约文档 `docs/standalone/ports-contract.md`，核心 Schema `docs/standalone/schema-v1-core.sql`。
- **关键冻结点**：
  1. 时间统一 UTC epoch 秒；DTO frozen+slots；对外命中形状由 `MemoryHit.to_public_dict()` 对齐上游 MemoryHit。
  2. 同步例外仅 `AgentIdentityResolver.authorize` 与 `DocumentStore.transaction()`；其余 I/O 方法一律 coroutine。
  3. 错误分类 12 个（PortError 及子类），映射上游 HTTP 400/401/403/404/409/429/503；**向量禁用不是错误**（degraded=True, vector_status="disabled"）。
  4. 事务：单 SQLite 文件 + 单写连接 + BEGIN IMMEDIATE，**事务工厂挂在 DocumentStore.transaction()**（八端口冻结无独立 UoW 端口）；`WritePort.write` 为整块原子（documents+FTS+atoms+graph+source+幂等），向量写入提交后补做。
  5. 文档存储同时是数据库 owner（连接/WAL/迁移/FTS 维护）；FTS 表名与列保持上游 `livingmemory_memories_fts(content, doc_id UNINDEXED, unicode61)`，rowid=documents.id，无触发器，同事务写入。
  6. document 物理列含双时态 valid_from/valid_to 与 tx_from/tx_to，并新增 `vector_index_generations`（代际元数据 + 断点续跑游标）。
  7. 生命周期：initialize/migrate/close 幂等；未初始化或已关闭抛 ClosedError；启动失败 fail-fast。
- **对 architecture.md §4 草案的修订**：① DocumentStore 增加事务工厂与数据库生命周期职责（理由见 4）；② `rebuild_indexes(fts, vector)` 拆分为 `DocumentStore.rebuild_fts()` 与 `VectorIndex.rebuild()`（避免 DocumentStore 依赖向量层）；③ VectorIndex 增加代际/检查点/reconcile；④ 补齐 SearchPort/Dialogue/Queue/Identity 方法集。
- **门禁**：`python -m livingmemory.ports.selftest`；`livingmemory/ports` 与 `livingmemory/core` 禁 import sqlite3/aiosqlite/faiss；W3 在 `tests_new/contract/` 做契约测试。
- **W2 启动条件**：本 ADR + ports 文件 + 契约测试齐备后由主架构师放行。
- **修订 A1（同日，启动 W1 前）**：DocumentStore 增补 6 个向量代际元数据方法（create/update/activate/get/list/delete_vector_generation），使 livingmemory/vector/** 不必自开 SQLite 连接（守 ADR-005 单写连接与「存储实现唯一」门禁）；其余冻结点不变。详见 ports-contract.md §10。

### ADR-023 负责人决策与 M1.5 批次（2026-12-19，追加式）

- **决策 1（.coveragerc 偏差获批）**：上游 `.coveragerc` 的 `omit` 追加 `livingmemory/*`、`tests_new/*` 两行**保留**（负责人 2026-12-19 批准）。理由：上游 `source = .` 会把新增目录计入插件 84% 覆盖率门禁；该文件是移植分支中**唯一被改动的上游已跟踪文件**，已在 implementation-roadmap.md 与 subagent-work-allocation.md 中登记。
- **决策 2（「102 个新增测试项」定性）**：该数字为**人工观察的印象数**，不是实测增量。实测（CI 布局 `pytest --collect-only -q`）= **1763 collected + 2 deselected**，与 M0.1 基线（1762 passed + 1 failed + 2 deselected）逐项吻合，**无 102 项新增**。文档维持如实表述，不再追查来源。
- **决策 3（批次顺序）**：**先补全表迁移，再开 W2**。M1.5 批次目标：把 `memory_atoms` / `graph_nodes` / `graph_edges` / `graph_entries` / `graph_entry_nodes` / `memory_sources` / `memory_profiles(+history)` / `sessions` / `messages` / `external_api_keys(+idempotency)` 全部搬入新库，并重建 `memory_atoms_fts` 与 `livingmemory_graph_entries_fts`，附**关系完整性对账**（atoms.parent_memory_id→documents.id、graph_edges 两端→graph_nodes、graph_entries.edge_id→graph_edges、graph_entry_nodes→entries/nodes、messages.session_id→sessions）。W2 在 M1.5 通过后启动。
- **契约扩展（本批次新增）**：`DocumentStore` 增加两个**迁移专用**方法（ADR-023 §11 of ports-contract.md）：`import_legacy_rows(table, columns, rows, *, tx=None)` 与 `rebuild_fts_table(fts_table, *, batch_size=2000, tx=None)`；可批量导入的表集合由 `livingmemory.ports.document_store.PORTABLE_LEGACY_TABLES` / `PORTABLE_FTS_TABLES` 冻结。目的：迁移工具**不直接写业务表**，所有 SQL 仍收敛在 storage 层（守「存储实现唯一」门禁）。
- **子代理模型**：自本决策起，子代理统一使用 `custom_provider:nvidia/minimaxai/minimax-m3.1-flash`（负责人指定；该模型在 NVIDIA 目录无 thinking effort 档位，派工时不带 effort 参数）。
- **契约澄清 A3（2026-12-19，W3-ext 实测反馈）**：ports-contract.md §11 增补三条边界——`rebuild_fts_table` 索引行数=可索引行数（不按 status/expires_at 过滤）、重复执行表内行数不增长；`import_legacy_rows` 未知列/行宽不符 → InvalidRequestError、唯一键冲突 → ConflictError 整体回滚；**迁移导入路径不得触发外键强制**，悬空引用逐条计数写进报告而非拒绝。
- **契约澄清 A4（2026-12-19，M1.5 集成实测后由主架构师补齐，追加式）**：在 ADR-023 决策 3 与契约 A3 之上追加五条（不覆盖上文）：
  1. **验收口径（逐字相等的范围收窄）**：M1.5 的「目标 == 源」逐字相等对 **12 张数据表**成立；`atom_store_fts_state` 是**运行时状态表**，其中 `fts_format` 键由**目标库口径**决定（迁移时写 `tokenized`）。依据：上游该键记录 FTS 索引的构建口径（上游 `storage/atom_store.py` 的 `_fts_format()` / `_ensure_fts_format`），而新库恒以 kernel 分词重建 `memory_atoms_fts`；逐字保留上游标记会让状态与事实不符，并在首次打开时触发一次无谓的全量重建。**该键是本批次唯一允许的语义改写**，必须登记进报告 `transformations`（表/列/行数/前值/后值/原因），该表其余键值逐字相等。**此口径收窄需向负责人显著标出。**
  2. **改写只允许发生在迁移工具层**：`import_legacy_rows` 是**纯搬运**语义（普通 INSERT，不改值）；文档 id 重映射与格式标记改写只发生在 `livingmemory/migrations/runtime_importer.py`，且必须逐条登记。**「目标 != 源」永远必须有对应的登记项**，不允许出现无法解释的校验和不一致。
  3. **校验路径必须看到全部状态**：迁移对账读取目标端必须覆盖 `active / archived / superseded / deleted` 四种状态。默认查询 `DocumentQuery.statuses` 恒为 `("active",)`（**记忆读取语义不变**），迁移校验不得复用默认查询——否则含非 active 行的老库会被误判「目标缺失」并卡死 `--validate` 门禁。
  4. **关系清单补齐**：`memory_profile_history.profile_id → memory_profiles.id` 纳入关系完整性对账（此前只在夹具口径内，报告口径缺失）。
  5. **生产路径必须有验收用例**：验收用例除驱动冻结端口方法外，还须覆盖**生产迁移路径**（CLI → DocumentsImporter + RuntimeTableImporter → 对账），并逐格比对源/目标，证明差异集合恰等于登记的 `transformations`。
### ADR-024 独立服务覆盖率门槛维持 80，不与上游 84 统一（2026-12-19，负责人决策）

- **背景**：上游插件门禁为 **84%**（实测 86% 通过）；独立服务侧自 M1 起按 **80** 执行（W3 按授权设定），「是否统一为 84」一直挂在待确认状态。M1.5 集成后按 CI 同款命令实测独立服务覆盖率 = **81%**（4308 语句 / 679 未覆盖 / 196 分支部分覆盖），距 80 门禁仅 **1 个百分点**。拉低的主因：`livingmemory/kernel/text_processor.py` 仅 **54%**（内核尚未接线，属 W2 范围）、`livingmemory/ports/selftest.py` 记 **0%**（它是 CLI 自检入口，由 CI 单独执行，不在 pytest 覆盖内）。
- **决定**：**维持 80**，本轮不统一到 84；统一与否推迟到 **W2 完成后再评估**（负责人 2026-12-19 决策）。
- **后果**：M1/M1.5 阶段不会被 84 门禁卡住；W2 继续新增代码（内核接线、召回栈），届时若决定统一到 84，需先补 `kernel/` 与 `ports/selftest.py` 的覆盖，再同步调 `tests_new/coveragerc-standalone.ini` 的 `fail_under` 与 `.github/workflows/standalone.yml` 的注释。
- **替代**：立即统一到 84（拒绝：当前 81% 直接不达标，CI 会红灯，且无法区分「新增代码未覆盖」与「门禁口径变化」两类原因）。

### ADR-025 W2 引擎解耦的范围、scope 映射与批次划分（2026-12-23，主架构师）

- **触发**：负责人 2026-12-23 指示「不要提交任何 pr 到原仓库」，并授权主架构师「根据现状自主评估是否继续 W2」。评估结论：M1/M1.5 门禁已全绿（主分支 232 → 253 passed、M1 脚本 27/27、M1.5 脚本 61/61、上游 1762 passed / 86% 零退化），而 M1 完成判据第 2 条「BM25-only 写入→检索闭环可跑通」只能由引擎层补齐 —— 故 **W2 启动**，且全程**不向原仓库提交任何 PR**（copy-on-extract 约束不变，上游保持只读）。
- **批次划分**：W2 分三批。**W2a（本批）= 引擎底座 + BM25 路 + 写侧 + 读侧 + 装配**；**W2b = atom/graph 存储与图谱路**；**W2c = 向量路完整接线与 Recall 对拍**。本批只交付 W2a；W2b/W2c **未启动**。
- **上游耦合面的处置**（依据 module-migration-map §3）：A 级（processors/models/prompts/base/utils）随用到随搬；B 级（managers/retrieval）按算法逐行搬运、只换宿主接缝；C 级（astrbot_compat / plugin_initializer / event_handler / page_api）与 D 级（main.py / passive_capture / service_protocol）**不在独立服务范围内**，不搬。
- **scope 映射（本 ADR 的核心语义决策）**：

  | 上游概念 | 独立服务 | 理由 |
  | --- | --- | --- |
  | `session_id`（= unified_msg_origin，记忆作用域） | `space_id` | module-migration-map §3「UMO 字符串约定原样保留，映射为 space」；space 是授权单元（ports-contract §3.10） |
  | `persona_id` | `persona_id` | 一一对应，冻结 schema 已有物理列 |
  | `adapter_id` | 无 | 独立服务无适配器概念；上游 `adapter_sql` 在无适配器上下文时本就返回常量 `"1"`（不过滤） |
  | `visibility`（public/private） | 由 space 隔离表达 | 独立服务以 grant 决定可见性，上游 visibility 降级为 metadata 字段 |
  | `origin`（上游是 origin 字符串） | `origin` 列（owner/agent/untrusted/system） | **语义不同，不可直接沿用**；上游 origin 过滤路径（`plugin_origin_sql`，公开共享池）本批**不实现**，列入 W2c |

- **替换的宿主接缝**（算法与参数一律不动，只换接缝）：
  1. `from astrbot.api import logger` → `livingmemory.logging.logger`（标准库 logging 垫片）；
  2. `aiosqlite` / `open_connection` → 冻结的 `DocumentStore` 端口（引擎层禁止 import sqlite3/aiosqlite/faiss，ADR-022 门禁 2）；
  3. 上游 BM25 的 `add_document/update_document/delete_document` 直写 FTS → 由存储层在同一事务内维护 FTS 行；
  4. 上游 FAISS → 冻结的 `VectorIndex` 端口（可选；未配置 provider 时 `enabled=false`）。
- **算法与参数冻结（照抄上游，不改）**：BM25 分词与 CJK 二元组、单字汉查询前缀规则、**过滤先于 LIMIT**、分数归一化方向（`(max-score)/range`，最佳命中=1.0）；RRF `k=60`；融合模式默认 `score`（bm25 权重 0.5、共识加成 0.25）；加权 alpha/beta/gamma = 0.5/0.25/0.25、`decay_rate=0.01`、参考时间取 `max(create_time, last_access_time)`；MMR `lambda=0.7`；候选倍数 3。
- **契约扩展 A5**：`DocumentQuery` 增加 `session_ids` / `persona_id` / `origins` / `before`（见 ports-contract.md §12）。动机：上游 BM25 在 LIMIT **之前**用 SQL 过滤作用域；若在引擎层事后过滤，其他空间的行会挤占候选池 —— 那等于改算法，故过滤必须下推到存储层 SQL。
- **本批明确的降级与缺口（不得写成已完成）**：
  - **去重（0.92 阈值）依赖向量相似度**：上游在无向量时同样跳过（`find_similar_memory` 返回 None）→ 无 provider 时不产生 duplicate/merged，与上游降级分支一致，**不是**漏做。
  - **atoms / graph entries / source 记录本批未写**：上游对应 store 未接线时同样跳过，列入 W2b。
  - **graph 路未接线**：显式请求 graph 路抛 `CapabilityUnavailableError`，不静默返回空集。
  - **向量路的 scope 过滤在检索之后执行**（冻结端口无 scope 参数），候选不足时会少于 k，列入 W2c 修正。
  - **Recall@5 真实对拍（≥95%）仍未执行**：需要真实老库与上游同源驱动，属 W2c 之后；本批只验证了 BM25 闭环与算法数值对拍。
- **子代理**：本批派 1 个**只读**复审子代理（verifier）对拍上游算法；计划使用 `custom_provider:qiqi/gpt-6.2-sol`，但该键在当前模型目录**已不可用**（运行时拒绝派工），实际改用**继承模型**执行。

### ADR-027 W2b2 图谱侧移植：scope 落点、原子集、等价改写与裁剪边界（2026-12-24，主架构师）

- **触发**：负责人 2026-12-24 指示「现在就开 W2b2」。按 ADR-026，W2b2 = graph 存储 + 图谱抽取 + 图谱路检索 + graph route 接线。
- **上游规模实测**：图谱侧共 10 个文件约 3745 行（`core/models/graph_models.py` 53、`core/processors/entity_resolver.py` 32 + `graph_extractor.py` 539、`core/managers/graph_memory_manager.py` 415、`core/retrieval/graph_retriever.py` 168 + `graph_keyword_retriever.py` 199 + `graph_vector_retriever.py` 292、`storage/graph_store.py` 193 + `graph_store_write.py` 731 + `graph_store_read.py` 628 + `graph_store_snapshot.py` 527）。
- **本批交付与裁剪（逐条登记，不得写成已完成）**：
  - **搬入**：`graph_models.py`、`entity_resolver.py`、`graph_extractor.py`、`graph_store` 的写侧与读侧、两个图谱检索器、graph route 接线、写侧图谱抽取。
  - **不搬**：`graph_store_snapshot.py`（527 行，图快照/图视图，WebUI 专用 —— ADR-009 不实现 WebUI，留 M5/M4）、`graph_vector_retriever.py`（292 行，向量半边，留 W2c）、`graph_memory_manager.py`（415 行，上游编排器 —— 其职责在本服务由 `engine/write.py` + `engine/search.py` 承担，且上游「图谱失败只记日志」的语义已被本 ADR 明确替换）、`replace_all_from` / `clear_all`（shadow DB 重建与管理路径，留 M4 运维批次）。
- **scope 落点（本 ADR 的核心语义决策）**：`graph_entries.session_id` 物理列在独立服务承载 **space_id**。
  - 理由：上游只有一个作用域维度（`session_id` = unified_msg_origin），ADR-025 已把它映射为 `space_id`；独立服务同样只有一个作用域维度（space）+ persona。冻结 schema 的 `GRAPH_SCHEMA_STATEMENTS` 已在 M1 落地且不含 `space_id` 列，改表等于重开 schema 冻结；复用既有列还能让 M1.5 已迁移的图谱数据留在同一张表里。
  - 过滤语义照搬上游 `memory_scope_sql`：无 scope → 不过滤；单 scope → `= ?`；多 scope → `IN (...)`；**过滤在 LIMIT 之前**（与 BM25 路同口径，理由同 A5）。
  - **已知缺口（必须写明）**：M1.5 从上游库迁移进来的 `graph_entries.session_id` 是上游 UMO 字符串，与独立服务的 space_id 命名空间不同 → 这些遗留入口在 space 过滤下**默认不可见**（除非 space_id 字面等于该 UMO）。影响面仅限「图谱路对遗留数据的召回」；`documents` / atoms / source 的迁移数据不受影响。补救路径：M4 按 space 重新派生图谱，或提供一次性回填工具 —— 两者都属后续批次，本批不做。
- **写侧失败语义（刻意偏离上游）**：图谱写入**并入文档事务**。
  - 依据：冻结契约 §5 的 `WritePort.write` 原子集本来就列了 graph（documents + FTS + atoms + graph + source + 幂等记录）；ADR-026 已把 atoms/source 并入同一事务。
  - 与上游的差异：上游 `graph_memory_manager.index_memory` 失败**只记日志不回滚**（文档已提交，图谱半成品残留）。本服务整单回滚，**失败面严格小于上游**，理由与 ADR-026 一致：独立服务是单权威，不允许「节点已写、入口未写」的半成品图谱。
  - 实现：`engine/write.py` 的 `_write_set` 在同一个 `tx` 内调用 `store_graph_structure`；图谱失败即抛出，事务回滚。`forget` 同时删除该记忆的图谱产物。
- **端口扩展 A7**：`DocumentStore` 新增 **7** 个窄方法（八端口清单不变，处置逻辑同 ADR-023 A2 / ADR-026 A6）：`store_graph_structure` / `delete_graph_for_memory` / `search_graph_entries` / `search_graph_node_ids` / `list_graph_entries_for_nodes` / `list_graph_neighbor_node_ids` / `graph_stats`。SQL 全部落在 `livingmemory/storage/graph_store.py`；`DocumentStore` 只做委托；引擎层不出现任何图谱 SQL。
- **上游接缝的等价改写（逐条登记，语义不变）**：
  1. `core.memory_scope.memory_scope_sql` → `livingmemory/storage/graph_store.py` 的 `_scope_clause`：三种形状（无过滤 / `= ?` / `IN (...)`）逐字照搬。
  2. `core.memory_scope.adapter_sql` → 删除：独立服务无适配器维度；上游在无适配器上下文时本就返回常量 `"1"`（不过滤）。
  3. `DOCUMENT_STATUS_EXPRESSION`（`json_extract(metadata,'$.status')`）→ 冻结 schema 的 `documents.status` 物理列：两者对本服务写入的行选到同一批行。
  4. 节点检索的 trigram FTS + CJK bigram FTS → **删除**，固定走 `canonical_value LIKE '%token%'`：上游两个分支的**谓词完全相同**（trigram 分支内部也是 `LIKE`），索引只是加速器，且 trigram 索引在上游本就是「tokenizer 不可用就回退 LIKE」的能力探测产物。本批保留 LIKE 语义，索引优化留待后续性能批次。
  5. 节点归档过滤的 CASE 表达式 → 单一等价谓词：上游两个分支（按归档集大小与链接数切换）实现的是同一个谓词「该节点没有任何指向非 active 记忆的入口」，合并写法选到同一批行。
  6. 图谱入口 FTS 的分词口径：上游索引侧用「CJK 单字 + 相邻二字组」，查询侧用「jieba 词元 + ≥3 字展开二字组」。本服务统一到**内核口径**（jieba 词元 + CJK 二字组，`preprocess_for_bm25`），索引侧与查询侧同口径 —— 与 ADR-026 对 atom FTS 的处置一致，不新增第二套口径。上游「≥3 字展开二字组」规则是内核口径的**子集**，因此不丢召回。
  7. 上游 `RETURNING id` 的 upsert → SELECT-then-INSERT/UPDATE：不依赖 SQLite ≥ 3.35 的 RETURNING 支持。
  8. 上游 `aiosqlite` 自开连接 → 复用 DocumentStore 的单写连接 / 读连接（ADR-005）。
- **图谱路的向量半边**：本批只跑关键词半边。`GraphRetriever` 的向量检索器参数可空，为空时融合收到的向量列表为空 —— 这是上游自带的降级分支；alpha/beta/gamma/delta = 0.55/0.2/0.15/0.1、时间衰减（decay_rate 0.01）与 atom 级 TTL 因子全部不动。向量半边属 W2c。
- **hybrid 路不做改动**：上游 hybrid = BM25 + 向量，本服务保持不变。契约 §7「召回走 BM25 + Graph」在本批的落地口径是：**图谱路作为可显式请求的独立路线提供**（`routes=("graph",)` 或 `("bm25","graph")`），BM25-only 模式下调用方可走 BM25+Graph 双路；把图谱并入 hybrid 的融合会改排序语义，需另开 ADR 重做，本批不做。
- **子代理**：本批**未产出独立复审结论** —— 上游记录的 `custom_provider:qiqi/*` 键在当前模型目录不可用，改用继承模型的两轮派工在 30 分钟内零输出被终止（W2a 批次已如实登记）。本批的替代证据是**逐行对拍**：`graph_extractor.py` / `entity_resolver.py` / `graph_models.py` 与上游逐行一致（脚本化 diff，差异 0 行）；其余搬运件的差异均为本 ADR 登记的接缝改写，并由 `scripts/verify_standalone_w2.py` 的 66 项断言与 `tests_new/graph/**` 的 34 项测试钉住。**仍缺**：一次独立的人工或异构模型复审。

### ADR-026 W2b 拆分与写侧完整原子集（2026-12-24，主架构师）

- **触发**：负责人 2026-12-24 指示「现在就开 W2b」。按 ADR-025，W2b = atom/graph 存储移植与图谱路接线。
- **批次再拆分（追加式，不覆盖 ADR-025）**：实测上游图谱侧需要移植 4 组模块约 3200 行（`core/models/graph_models.py`、`core/processors/entity_resolver.py` + `graph_extractor.py`、`storage/graph_store.py` + `graph_store_read/write/snapshot.py`、`core/managers/graph_memory_manager.py`、`core/retrieval/graph_retriever.py` + `graph_keyword_retriever.py`），且图谱路的排序语义需要单独设计。故把 W2b 拆为：
  - **W2b1（本批）= atom 存储 + source 存储 + 写侧完整原子集**：把冻结契约 `WritePort.write` 的原子集从「documents + FTS」补成「documents + FTS + atoms + source」。
  - **W2b2 = graph 存储 + 图谱抽取 + 图谱路检索 + graph route 接线**。
  - W2c 不变（向量路完整接线 + Recall@5 真实对拍）。
  - 拆分理由：① atom 是纯写入侧组件，直接兑现冻结契约的原子集要求；② 上游对 atoms 与 graph 的失败语义不同（atom 写失败 = 致命并回滚；graph 索引失败 = 仅记日志，由重建对账兜底），分开做能让两套语义各自被测试覆盖；③ 一次搬 3200 行会把单批的验证周期拖得过长。
- **领域模型层**：上游把 `core/models/memory_atom.py` 放在 core 下并被 engine 与 storage 同时 import；独立服务镜像为共享包 `livingmemory/models/**`（`memory_atom.py` + `json_utils.py`），使 storage 与 engine 互不依赖。
- **端口扩展 A6**：`DocumentStore` 增加 7 个窄方法（`insert_atoms` / `list_atoms_by_parent` / `delete_atoms_by_parent` / `count_atoms` / `upsert_memory_source` / `get_memory_source` / `delete_memory_source`）。**八端口清单不变**（沿用 ADR-023 A2 的处置逻辑：不新增整套表访问端口，SQL 仍全部收敛在 `livingmemory/storage/**`）。
- **原子性与上游的差异（刻意）**：上游写路径先提交文档、再单独提交 atoms；atom 失败时**文档不回滚**（错误抛给调用方，文档残留），只有 source 写入失败才会删掉刚写的记忆。独立服务按冻结契约 §5 用**一个事务**写 documents + FTS + atoms + source：任一环节失败 → 全部回滚。因此本服务的失败面**严格小于**上游（上游在 atom 失败时会留下孤儿文档）。这是契约要求，不是算法改动。
- **atom FTS 口径（刻意）**：上游 atom FTS 内容 = 纯词元（`" ".join(tokenize_async(...))`）；独立服务沿用 M1.5 已写入迁移库的**内核口径**（jieba 词元 + CJK 二字组，`preprocess_for_bm25`），与 `atom_store_fts_state.fts_format='tokenized'`（ADR-023 A4）一致，索引侧与查询侧同口径；不新增第二套口径。
- **scope 映射（沿用 ADR-025）**：上游 atom 的 `adapter_sql` 归属过滤在独立服务不存在（无适配器维度），故 `count_atoms` / `count_by_type` / `get_stats` 不加该过滤 —— 与上游「无适配器上下文时不过滤」的分支一致。
- **未做的部分（列入 W2b2 / M4）**：atom 检索路（scope 过滤的 `search_fts`）、`touch` / `reinforce`、过期清扫（`expire_stale_atoms` / `cleanup_forgotten` / `forget_expired_atoms`）、graph 存储与图谱路、上游 `classify_atoms` 的自动原子抽取（上游在 `summary_schema_version == "v2"` 时自动派生原子；独立服务只写调用方显式给出的原子）。

### ADR-028 独立复审修复：失败语义、persona、结构层 scope 与归档口径（2026-12-25，追加式修订）

- **背景**：`independent-review-2026-12-25.md`（Issue #5）总判定不通过。本 ADR 追加登记修复处置；ADR-026/027 原文保留不删，下述条目与原文冲突时以本 ADR 为准。
- **ADR-027「失败面严格小于」改述（一致性/可用性取舍）**：原文「本服务整单回滚，失败面严格小于上游」不成立——一致性失败面更小（无半成品图谱），但可用性失败面严格更大（上游图谱失败文档照常写入，本服务整单拒绝且无重建兜底）。修订后的取舍：图谱**抽取**在事务外预检，抽取失败降级为仅文档写入并登记 `graph_degraded` 标记（metadata + `WriteResult.graph_degraded`），恢复上游可用性；图谱**存储**失败仍整单回滚（一致性）；入参类型错误（metadata 形状、孤代理、非 JSON 值）在开事务前映射 `InvalidRequestError`（400），不再以 500 冒出。ADR-026 对 atoms/source 的「严格小于」同理只指一致性面。
- **forget 事务化 + 可重试补删**：forget 全程一个事务；对已 deleted 行重调用仍补删 atoms/graph/source 残留并计入返回值，半成品不再永久残留含全文 summary 的 entry。
- **update 改文本重抽图谱**：text/topics/key_facts/metadata 变更时事务外重抽、事务内删旧图谱并写入新图谱；抽取失败则删旧图谱（不留过期 summary）+ 降级标记，文档更新照常落地。entry_key 以 `sha1(旧key|memory_id)` 重键（占位 id 抽取的绑定方式，write/update 同一推导、结果确定）。
- **persona 接通**：`SearchSpec.persona_id` 新增字段，引擎三路（BM25/hybrid 含向量、graph、直连 vector）统一传参，不再硬编码 None；`MemoryRecall.recall` 同步加 `persona_id` 参数。
- **C4 status 迁移推断修正**：未知/非法 status 不再推断 active（上游 `COALESCE(status,'active')='active'` 本就排除），映射 `archived` 并把原值保存在 `metadata.legacy_status`；缺失/null status 即使有 supersede 标记也与上游一致为 `active`（superseded_by/at 与 tx_to 保留）。`update_fields`/软删同步 `metadata.status` 与物理列，杜绝两处不一致。
- **C5 入口 FTS 单字/两字守卫（量化）**：索引侧与查询侧统一展开中文单字（停用词除外）+ 二字组 + 英文/数字连续段，使「北京」命中「北边和京城」、单字命中复合词内部、`hello` 命中 `hello-world`（清洗粘连的 `helloworld` 保留）。量化（5 句样本实测）：jieba 口径索引词元 61 → 99（+62%），builtin 口径 96 → 98（+2%，其词元本就是单字）；查询词元「北京」1 → 3、`hello-world` 1 → 3。BM25 排序因此变化，属已知差异；存量库需 `rebuild_fts` / `rebuild_fts_table` 回填新词元后才生效。ADR-027 第 6 条「子集、不丢召回」论断为假，作废。
- **C1 `_scope_clause` normalize**：补上游 `normalize_memory_scopes`（strip/去重/裸字符串按单 scope/空结果不过滤），ADR-027 第 1 条「逐字照搬」至此成立。
- **跨 space 结构层过滤**：节点匹配、邻居遍历、hub 度数均加 space/persona/status 过滤——他 space 的边不再作桥梁、度数不再跨 space 计数；无 scope 证据的边在 scope 过滤下排除。节点可见性改为「至少一条关联 entry 可见」，共享节点一端归档另一端仍可扩展（ADR-027 第 5 条谓词随之修订）。
- **归档口径统一**：三处统一为同一 `statuses` 元组——默认 `("active",)`，`include_superseded` 时 `("active","superseded")`，BM25/vector/graph（含邻居遍历）同口径；archived/deleted 在任何口径下都不召回。端口方法 `search_graph_entries` / `search_graph_node_ids` / `list_graph_entries_for_nodes` / `list_graph_neighbor_node_ids` 新增 `space_ids`/`persona_id`/`statuses` 参数（契约快照与 fake 同步更新）。
- **json_utils 偏离补登记**：`livingmemory/models/json_utils.py` 相对上游 `core/utils/json_utils.py` 有两处宽容化偏离——接受 `bytes`/`bytearray` 并解析（上游只接受 str）、异常捕获放宽到 `ValueError`（含 UnicodeDecodeError/JSONDecodeError）。方向为更宽容、不改变合法输入的结果，保留并在此登记，不回退逐字照抄。
- **附带**：`WriteResult.graph_entries` 声明 `int` 但实际赋 list 的类型错误已修正为 `len(entry_ids)`；ADR-026/027 标题同行已拆分（027 在前、026 在后，与正文顺序一致）。
### ADR-029 W2c 向量路完整接线与 Recall@5 同源对拍（2026-12-25）

- **编号说明**：本 ADR 在 work/w2c 分支原编号 ADR-028，与同日独立复审修复 ADR-028 撞号；合并时复审修复保留 028，本 ADR 改 029，引用处同步更新。

- **触发**：负责人放行 Issue #3（W2c）。范围：向量路 scope 前置过滤、真实 Embedding Provider 接线、图谱向量半边、Recall@5 对拍。算法与参数（alpha/beta/gamma/delta = 0.55/0.2/0.15/0.1、decay_rate 0.01、去重阈值 0.92）全部不动；上游文件零改动。
- **scope 前置过滤（修正 ADR-025 登记的偏差）**：向量路在 FAISS top-k **之前**按 space/persona/status 收敛候选，与 BM25/Graph 的「过滤先于 LIMIT」同口径。实现：端口扩展 A8 的 `list_document_ids` 取 in-scope id 集，作为冻结 `VectorIndex.search_by_text(allowed_ids=...)` 的选择器传入；空 space 元组 = 无可读空间（返回空，绝不退化为无过滤检索）；候选不足 k 时返回实际存在的条数。检索后 scope 复核保留为纵深防御。
- **Embedding Provider（ADR-016 落地）**：OpenAI 兼容 HTTP provider（`livingmemory/vector/embedding.py::OpenAICompatEmbedder`，M1 已有实现）本批完成接线：配置走构造参数 / `config` 的 `embedding_*` 键 / 环境变量 `LM_EMBEDDING_*`（`MemoryService.from_env`），不硬编码任何云服务；半配置在启动时 fail-fast 且报错不回显值；无 provider 时 BM25-only + 图谱关键词路闭环可跑，health 报 `vector="disabled"` / `graph_vector="disabled"`。
- **图谱向量半边**：上游 `core/retrieval/graph_vector_retriever.py` 搬运至 `livingmemory/engine/retrieval/graph_vector_retriever.py`。聚合语义照搬（条目内容去重拼接、上限 4000 字、`graph_vector_granularity`/`graph_entry_count` 元数据）；写路径照上游 manager：每条记忆一个聚合向量，`vector_doc_id` 只写在第一条 graph entry 上（A8 `update_graph_entry_vector_doc_ids`），提交后索引、失败不回滚文档。接缝差异逐条登记：①上游专用图 FAISS 库 → 第二个 `VectorIndex` 端口实例（独立 data_dir；代际元数据走 `FileGenerationStore` JSON 文件，避免与文档索引共用单 active 代际表互相退役）；②上游向量文档 id 由宿主分配 → 冻结端口由调用方选 id，聚合向量 id = `source_memory_id`，重索引原地替换；③上游向量库内 metadata 过滤 → A8 `list_graph_vector_entries` 在 SQL 中先按 scope 收敛候选再传 `allowed_ids`；④`update_metadata` 无对应物（元数据权威在 `graph_entries`，检索时回读），调用抛 `CapabilityUnavailableError`；⑤无 provider 时 add 返回 None、`vector_doc_id` 保持 NULL、search 返回空向量腿（上游降级分支）。
- **端口扩展 A8**：`DocumentStore` 新增 3 个窄方法（八端口清单不变）：`list_document_ids` / `update_graph_entry_vector_doc_ids` / `list_graph_vector_entries`。契约登记见 ports-contract.md §15，签名快照与 fake 同步更新。
- **Recall@5 同源对拍（ADR-015 兑现）**：`tests_new/parity/` 实现同源驱动——同一批程序化生成文档（400 篇，含 200 篇干扰文档）与 200 条 query（中文 67 / 中英混排 67 / 指代 66，种子固定可复现）同时跑新服务 BM25/Vector/Graph/Hybrid 四路与上游旧路（`core/retrieval/bm25_retriever.py` 在测试进程内驱动，仅 stub `astrbot.api.logger`）。结果：四路与旧路 Recall@5 均为 1.0，宏平均 1.0 ≥ 0.95；top-5 重叠率 0.811。口径如实登记：合成语料、期望命中 = 源文档、hashing embedding（离线确定性），量的是接线与排序回归，不是真实 embedding 模型的语义质量；指代 query 带区分性内容词，不量指代消解。非门禁参考 Recall@1：BM25 0.995 / Vector 0.95 / Graph 0.685 / Hybrid 0.98 / 旧路 BM25 0.995——图谱路 top-1 排序明显弱于其余路，Recall@5 不受影响，定位在图谱融合排序（关键词+向量 RRF 后权重），本批不调参，登记为后续观察项。

### ADR-030 遗留图谱 space 别名 legacy:&lt;umo&gt;（2026-12-25，Issue #4）

选定路径 3（space 别名/兼容表），不改写迁移历史数据：`graph_entries.session_id` 中遗留的 AstrBot UMO 以别名 space `legacy:&lt;umo&gt;` 寻址。实现点在 `livingmemory/storage/graph_store.py::_scope_clause`：仅当目标列为 `session_id` 时剥离 `legacy:` 前缀再与物理列比较；真实 space_id 不含该前缀语义，遗留数据与新 space 默认隔离，只有显式请求别名才可见。文档/atom 迁移数据不受影响（其 space 已在迁移时映射）。验收：tests_new/integration/test_mcp_server.py::test_legacy_alias_addresses_umo_graph_entries。
