# tests_new —— 独立服务（standalone）测试层

> W3（独立测试与回归）交付。基线 commit 06ceaaf，分支 m1/w3-testing。
> 解释器：`.venvs/lm-standalone`（Python 3.14.2，pytest 9.1.1 / pytest-asyncio 1.4.0）。

## 目录

| 目录 | 内容 | 当前状态 |
| --- | --- | --- |
| `contract/` | 八个冻结 Port 的契约测试 + 全套假实现（fakes_store / fakes_vector / fakes_ports） | **46 项全绿**（补齐 ADR-023 两个迁移方法后实测）。含签名冻结快照、假实现可替换性（ADR-022）、BM25-only 降级、rebuild 无 provider 必须报 CapabilityUnavailableError 且不产生新代际；**ADR-023 §11 + A3 迁移方法契约**（`import_legacy_rows` 白名单/列校验/行宽校验/唯一键冲突整批回滚/悬空引用可导入，`rebuild_fts_table` 全行可索引+行数口径+幂等） |
| `integration/` | 真实 storage/vector 适配器端到端（迁移 → 写入 → FTS → FAISS → BM25-only）+ **M1.5 全表迁移 e2e**（老库 → 全部表搬入 → 关系完整性 → FTS 命中） | **已全绿**（W1-core 与 W1-migrate-ext 均已落地，skip 条件全部满足）。M1.5 全表迁移 e2e 随适配器实现 `import_legacy_rows`/`rebuild_fts_table` 自动生效 |
| `parity/` | ADR-015 迁移对账 + 召回对拍：指标库（Recall@5 宏平均 ≥95%、四路 BM25/Vector/Graph/Hybrid、top-5 重叠、RRF k=60）、≥200 query 确定性夹具生成器、迁移对账框架（含损坏 metadata、双时态不可推断、superseded 链解析、checksum）；**M1.5 全表迁移对账**（每表行数 + 内容 sha256、关系完整性悬空计数、FTS 重建行数、口径实现见 `parity/migration_reconcile.py`） | 指标数学/夹具/对账框架**已跑通**；M1.5 夹具级对账**已跑通**，真库全表对账**已随 W1-migrate-ext 落地而自动生效（不再 skip）**；`test_recall_parity.py` 仍 **skip**，触发条件 = legacy 驱动（`LM_PARITY_LEGACY_DRIVER`）+ 新检索栈（`livingmemory.core`）双到位（属 W2 范围） |
| `regression/` | Legacy Regression 驱动：只在 AstrBot CI 布局里**只调用、只比对**，不改上游任何文件 | `test_legacy_collect_only_matches_m01_baseline` 布局存在即跑（快，~6s）；全量回归 **opt-in**（`LM_RUN_LEGACY_REGRESSION=1`，约 4 分钟） |
| `eval/` | 离线召回质量门禁（复用上游 tests/eval 思路：合成语料 + 确定性 embedding + baseline.json + tolerance） | `-m eval` 时跑，**3 passed**。注意：这是 harness/栈级守门，不是真实语义质量；引擎间对拍归 parity（ADR-015） |
| `fixtures/` | 合成老库夹具：**M1 documents 夹具**（老 schema documents + memory_sources，含 superseded、双时态、无法解析的异常 metadata、NULL metadata、重复文本，13 行；staging JSONL 导出 + sha256）+ **M1.5 运行时表夹具**（graph_nodes/edges/entries/entry_nodes、memory_atoms、sessions/messages、memory_sources、memory_profiles(+history)、external_api_keys(+idempotency)、atom_store_fts_state；13 张可移植表 / 56 行；关系完整并注入固定数量悬空引用） | 可运行；documents 按 database-migration.md §3 的 staging 形状建模，运行时表与目标 DDL 一致（上游原样移植） |
| `migration/` | 迁移工具自身的测试（CLI / importer / staging / 只读源）+ **M1.5 生产路径 e2e**（`test_production_migration_e2e.py`：走真实 CLI 与真实 `SQLiteDocumentStore`，逐格比对源/目标、关系计数、FTS 行数、源库只读） | **已全绿**；生产路径 e2e 是 M1.5 新增层，补上此前「只验端口方法、不验生产实现」的缺口 |

## 如何运行

```powershell
# 解释器与工作目录
$py = "D:\SQM\desktop\gowork\LM-MCP\.venvs\lm-standalone\Scripts\python.exe"
Set-Location <worktree 根>   # 必须显式切目录

# 主套件（eval 默认排除，与上游 pytest.ini 口径一致）
& $py -m pytest -q -c tests_new/pytest.ini tests_new

# 离线召回质量门禁
& $py -m pytest -q -m eval -c tests_new/pytest.ini tests_new

# 端口结构自检（CI 同款）
& $py -m livingmemory.ports.selftest

# 对 livingmemory/** 单独统计覆盖率（必须用专属 rc：根 .coveragerc 的 omit
# 会把 livingmemory/* 排除掉，直接复用会得到 "No data was collected"）
& $py -m coverage run --rcfile=tests_new/coveragerc-standalone.ini -m pytest -q -c tests_new/pytest.ini tests_new
& $py -m coverage report --rcfile=tests_new/coveragerc-standalone.ini
```

## 与上游 pytest.ini 的关系

* 上游根 `pytest.ini`（`testpaths = tests`、`asyncio_mode = strict`、`-m "not eval"`）**保持原样**，负责上游插件套件；本目录的 `tests_new/pytest.ini` 只管独立服务测试树，二者互不收集对方。
* 上游 `.coveragerc` 已显式 `omit` `livingmemory/*` 与 `tests_new/*`（插件覆盖率门禁不含独立服务），因此两套覆盖率互不污染。
* 覆盖率门槛：独立服务按 **80** 执行（`tests_new/coveragerc-standalone.ini` 的 `fail_under = 80`）。**负责人 2026-12-19 决策（ADR-024）：维持 80，与上游 84 的统一推迟到 W2 完成后评估。** M1.5 集成后按 CI 同款命令实测 **81%**（4308 语句 / 679 未覆盖），距门禁 1 个百分点；拉低的主因是 `kernel/text_processor.py`（54%，内核未接线，属 W2）与 `ports/selftest.py`（0%，CLI 自检入口，不在 pytest 覆盖内）。
* markers 口径一致：`eval` 默认排除、`-m eval` 显式开启；`contract` / `integration` / `regression` 为本目录新增。

## skip 的铁律

所有 skip 都是 `importorskip` / 显式 `pytest.skip(reason=...)`，reason 必须写明**触发条件**（哪个模块/环境变量到位后自动生效）。没有「跳过算通过」：

| skip 项 | 触发条件 |
| --- | --- |
| integration 两个 e2e | `livingmemory.storage` 与 `livingmemory.vector`（W1-core） |
| parity 对拍驱动 | legacy 驱动 `LM_PARITY_LEGACY_DRIVER` + `livingmemory.core` |
| parity 对账（真库） | `livingmemory.storage` |
| parity 全表迁移对账（M1.5，真库） | **已生效（不再是 skip）**：`livingmemory.storage` + 适配器实现 `import_legacy_rows` / `rebuild_fts_table`（ADR-023 §11，W1-migrate-ext 已落地并合入主分支） |
| integration 全表迁移 e2e（M1.5） | **已生效（不再是 skip）**：同上（另需 `livingmemory.vector` 存在，模块级 importorskip） |
| contract 层迁移方法契约（`import_legacy_rows` / `rebuild_fts_table`） | **无 skip**：假实现已按 ports-contract.md §11 + A3 补齐并全绿；真库断言已由 parity / integration / migration 三个包接管（W1-migrate-ext 已落地） |
| regression 全量 | `LM_RUN_LEGACY_REGRESSION=1` + AstrBot 布局 + lm-astrbot venv |


## M1.5 全表迁移对账口径（ADR-023）

批次目标：**先补全表迁移再开 W2**。本目录只提供夹具与对账口径；迁移写入由 W1-migrate-ext 的 `DocumentStore.import_legacy_rows` / `rebuild_fts_table` 落地。

### 表清单（13 张可移植运行时表 = `PORTABLE_LEGACY_TABLES`）

| 表 | 夹具行数 | 关系角色 |
| --- | --- | --- |
| `documents` | 13 | 冻结核心表（不走 `import_legacy_rows`）；`memory_atoms.parent_memory_id`、`external_api_idempotency.memory_id` 的父表 |
| `graph_nodes` | 5 | `graph_edges.source_node_id`/`target_node_id`、`graph_entry_nodes.node_id` 的父表 |
| `graph_edges` | 6 | `graph_entries.edge_id` 的父表 |
| `graph_entries` | 5 | `graph_entry_nodes.entry_id` 的父表；FTS 基表 |
| `graph_entry_nodes` | 11 | 关联表（entry_id, node_id） |
| `memory_atoms` | 7 | FTS 基表；`parent_memory_id` → `documents.id` |
| `sessions` | 2 | `messages.session_id` 的父表 |
| `messages` | 7 | 会话消息 |
| `memory_sources` | 2 | 来源原文（memory_id → documents.id） |
| `memory_profiles` | 2 | 画像主表 |
| `memory_profile_history` | 3 | `profile_id` → `memory_profiles.id` |
| `external_api_keys` | 2 | 外部 API 密钥（只存哈希） |
| `external_api_idempotency` | 2 | `memory_id` → `documents.id` |
| `atom_store_fts_state` | 2 | atoms FTS 状态键值 |
| **运行时表合计** | **56** | 13 张表 |

FTS **重建、不导入**：`memory_atoms_fts` ← `memory_atoms`（7）、`livingmemory_graph_entries_fts` ← `graph_entries`（5）；重建后 FTS 行数必须等于基表行数。

### 关系完整性口径

| 关系键 | 口径 | 夹具注入的悬空数 |
| --- | --- | --- |
| `memory_atoms.parent_memory_id->documents.id` | ADR-023 冻结 | 2 |
| `graph_edges.source_node_id->graph_nodes.id` | ADR-023 冻结 | 1 |
| `graph_edges.target_node_id->graph_nodes.id` | ADR-023 冻结 | 1 |
| `graph_entries.edge_id->graph_edges.id` | ADR-023 冻结 | 1 |
| `graph_entry_nodes.entry_id->graph_entries.id` | ADR-023 冻结 | 1 |
| `graph_entry_nodes.node_id->graph_nodes.id` | ADR-023 冻结 | 1 |
| `messages.session_id->sessions.session_id` | ADR-023 冻结 | 2 |
| `memory_profile_history.profile_id->memory_profiles.id` | 扩展（报告，不设门禁） | 1 |
| `external_api_idempotency.memory_id->documents.id` | 扩展（报告，不设门禁） | 0 |

计数口径：子表引用列非 NULL、且父表中不存在同值父行 → 记 1 条悬空引用（`NOT EXISTS` 语义；父列 NULL 不影响计数）。期望值写死在 `tests_new/fixtures/legacy_db.py`（`EXPECTED_DANGLING`、`EXPECTED_TABLE_ROW_COUNTS`），对账实现见 `tests_new/parity/migration_reconcile.py`（关系定义、行数、内容 sha256、FTS 计数）。M1 documents 夹具（13 行）与其既有断言保持不变。

## Legacy Regression 基线（M0.1 冻结，testing-baseline.md §10）

* 收集面：`pytest --collect-only -q` = **1763 collected + 2 deselected**；
* 全量：`coverage run -m pytest -q` = **1 failed（仅 Node 资产用例）/ 1762 passed / 2 deselected**；
* 注意：在 `livingmemory-mcp` 仓库根目录（worktree）裸跑会有 6 个 collection error —— 那是缺 AstrBot 真包的**布局差异**，不是退化；完整基线只认 AstrBot CI 布局。

## M1.5 批次状态更正（2026-12-19，主架构师，追加式）

* W1-migrate-ext 已合入主分支（`3f361b7`，合并点 `75a8893`）：13 张可移植运行时表全部搬入新库，`import_legacy_rows` / `rebuild_fts_table` 两个冻结端口方法已由真实 `SQLiteDocumentStore` 实现。
* 上述 skip 表中「parity 全表迁移对账」「integration 全表迁移 e2e」「contract 层迁移方法契约」三项**已生效，不再 skip**。主分支实测：**231 passed / 2 skipped / 3 deselected**。
* 新增**生产路径 e2e**（`migration/test_production_migration_e2e.py`）：此前 M1.5 验收只驱动冻结端口方法（逐字插入），**没有驱动生产 `RuntimeTableImporter`**；新用例走真实 CLI + 真实存储，逐格比对源/目标并断言「差异集合恰等于报告登记的 `transformations`」。
* 验收口径收窄（ADR-023 A4 / ports-contract §11 A4）：`atom_store_fts_state.fts_format` 按目标库口径改写为 `tokenized`，是本批次**唯一允许的语义改写**；该表其余键值逐字相等，其余 12 张数据表逐字相等。详见 `docs/standalone/m1-batch15-report.md` §4.2。
* 剩余 2 个 skip 的触发条件不变：`test_recall_parity.py`（需 legacy 召回驱动 + `livingmemory.core`，属 W2 范围）与 `test_legacy_regression.py`（opt-in `LM_RUN_LEGACY_REGRESSION=1`）。