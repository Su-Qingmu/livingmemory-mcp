# 实施路线图（M1–M5，草案 v1）

> 约束：保留算法；禁止大规模重写；每步有测试；每阶段交付可验证产物。

## M1 内核抽离（服务包骨架 + 存储自有化）
**交付**：livingmemory/ 包骨架 + Ports 定义 + 自有 documents 表与迁移器 + FTS 重建工具 + BM25-only 可运行内核 + 回归测试。
**并行工作流**：
- W1 存储自有化（storage → 新包；documents DDL + 迁移/校验脚本）
- W2 Ports 与引擎解耦（memory_engine* 注入 DocumentStore/VectorIndex/Provider 抽象；不改变算法）
- W3 测试环境与回归基线（venv、pytest、coverage；上游同步测试跑通）
**验收**：本机 pytest 通过率与上游基线一致（差异逐条解释）；BM25-only 模式下写入→检索闭环可用。

## M2 HTTP 权威服务 + 身份权限 + 迁移工具
**交付**：独立 HTTP 服务（复用 stdlib 监听器 + 上游业务层改造）、Identity（agents/tokens/spaces/grants）、审计与限流、老库→新库迁移工具（可用真实数据副本演练）。
**验收**：identity-and-permission.md §6 五条越权/限流用例全绿；迁移演练对拍通过。

## M3 MCP Server（协议 2026-07-28 + SDK 2.3.0）
**交付**：MCP Server（Streamable HTTP 直连服务；stdio 薄代理可选）、工具集（search_memory / save_memory / append_dialogue / run_reflection / list_memory_scope / health_check 分步实现）、端到端测试（用 MCP 官方客户端）。
**首件事**：SDK v2 集成 Spike（ADR-012 第 1 项）。
**验收**：两个不同 token 的客户端并发读写，权限过滤正确；协议协商兼容旧版本客户端。

## M4 Dialogue Ingestion + Reflection Worker + Lifecycle Manager
**交付**：append_dialogue 幂等落库、SQLite 反思队列（claim/lease/重试/恢复）、反思抽取与冲突取代写回、衰减/归档调度（持久状态）。
**验收**：崩溃注入测试（kill -9 后重启，未完成任务恢复且不重复产出记忆）；同一会话重复投喂不产生重复记忆。

## M5 多 Agent 接入 + 压测 + 部署
**交付**：OpenClaw x2 与 DSH 的接入配置与验收（跨 Agent 共享/私有隔离实测）、压力与并发写测试、Docker/systemd 部署、运维文档。
**验收**：十项验收清单（上游 10 条 + 多 Agent 版）逐条通过并留证据。

## 阶段间规则
1. 任何阶段不得跳步修改算法；参数变更必须走 ADR。
2. 每阶段结束产出一份阶段报告（含未验证事项）。
3. 子代理只做分配范围的只读审计或有界改动（见 subagent-work-allocation.md）。

---

## M0.1 修订：M1 工作契约与验收更新（2026-12-18 审查后）

### 1. 环境与依赖
- M1 开发/测试基线 = **Python 3.12 独立环境**（ADR-013）；本机 3.14 不再作为验收环境。
- M1 依赖新增：mcp==2.3.0、mcp-types==2.3.0、faiss-cpu（3.12 轮子）、httpx2、pyjwt[crypto]、opentelemetry-api、PyYAML（宿主依赖显式化）。

### 2. 验收增补（在 M1 原验收之上）
1. 召回对拍：**Recall@5 宏平均 ≥ 95%**，且 **分路统计** BM25 / Vector / Graph / Hybrid（ADR-015）。
2. **BM25-only 可运行**：未配置 Embedding Provider 时，写入→检索闭环可跑通，health 标记 vector=disabled（ADR-016）。
3. **索引代际元数据齐全**：embedding_model / dimension / version / fingerprint / generation / created_at（ADR-017）。
4. **反思成本闸门**：token 上限等数值用真实会话样本测算后写死，并有测试覆盖（ADR-018）。
5. **双时态**：写入路径同时维护 valid 与 tx 两组时间；迁移报告列出无法推断的条目数（ADR-019、database-migration §9）。

### 3. 禁止项复核（本轮审查强调）
- W1 不得移动/删除原 storage（copy-on-extract；原插件必须仍可导入）。
- W2 不得绕过 Port 直接访问 SQLite。
- 不允许不同模块拥有重复的业务存储实现（存储能力单点实现）。
- W3 先准备独立测试，再与 Worker 集成（不复用 worker 正在改的文件）。

### 4. M1 完成判据（DoD）
- 上述 5 项验收全部有证据（日志/测试/指标输出）；
- 未验证事项单列；不得把推断写成完成。
---

## M1 第一批后更正注记（2026-12-18，追加式，不覆盖上文）

> **更正 1（Python 基线）**：上文 §1 的「M1 开发/测试基线 = Python 3.12 独立环境」**已被 ADR-013 二次修订取代**（见 architecture-decisions.md：V1 开发/运行基线 = **Python 3.14（本机 3.14.2）**，**3.12 为兼容下限**），并由 ADR-021（CI 双版本矩阵）保证向下兼容。上文 §1 的依赖表述同理按 ADR-020 校正（httpx2 而非 httpx、anyio>=4.10 仅在 Python>=3.14 时）。
> **更正 2（.coveragerc 属唯一被改动的上游已跟踪文件）**：移植分支新增了 livingmemory/、tests_new/、spikes/ 三个目录，而上游 .coveragerc 的 `source = .` 会把它们计入插件 84% 覆盖率门禁。为保持「原插件门禁只量插件代码」，主架构师在 .coveragerc 的 `omit` 追加了两行（livingmemory/*、tests_new/*，并附注释说明）。这是**对上游已跟踪文件的唯一改动**，与 module-migration-map §6「移植分支只新增目录、不改动上游既有文件」存在偏差，特此记录并提请负责人确认；若负责人要求零偏差，替代方案是回退该文件并改为在 standalone workflow 中用 `--rcfile=tests_new/coveragerc-standalone.ini` 传参（但上游 test.yml 的插件 job 会因此把新目录计入覆盖率）。
> **更正 3（第一批实际完成范围）**：M1 第一批已交付 W1-core / W1-vector / W1-migrate / W3 与 MCP Spike（详见 m1-batch1-report.md），其中**图谱/atoms 等非 documents 表本批只做结构与行数对账并明确标注未迁移**，Recall@5 真实对拍与 Graph 路验证属 W2 之后范围。

---

## M1.5 批次：全表迁移（2026-12-19 负责人决策：先补全表迁移再开 W2）

**目标**：把 documents 之外的被移植运行时表全部搬入新库，并给出关系完整性对账证据（补齐完成条件 3）。

**范围**：memory_atoms(+memory_atoms_fts) / atom_store_fts_state / graph_nodes / graph_edges / graph_entries(+livingmemory_graph_entries_fts) / graph_entry_nodes / memory_sources / memory_profiles(+history) / sessions / messages / external_api_keys(+idempotency)。

**不做**：external_api_keys → tokens/grants 的身份模型改造（属 M2 identity）；`db_version` / `migration_status` 不搬（新库用自己的 lm_schema_version）。

**验收**：
1. 源库全程只读（迁移前后字节一致）；
2. 每表行数一致 + 按主键排序后的内容 sha256 一致；
3. 关系完整性：atoms.parent_memory_id→documents.id、graph_edges.source/target_node_id→graph_nodes.id、graph_entries.edge_id→graph_edges.id、graph_entry_nodes→graph_entries/graph_nodes、messages.session_id→sessions.session_id 的悬空引用**逐条计数并写进报告**（不得静默丢弃）；
4. FTS 重建后行数与基表一致，且可被检索命中；
5. dry-run / 逐行失败报告 / --resume 幂等 / 对账报告全部沿用 M1.5 既有能力；
6. 与 W1-migrate 同批的测试夹具扩展到含图谱与 atoms 的合成老库。

**排期**：M1.5 通过后启动 W2（引擎解耦）。契约扩展见 ADR-023 与 ports-contract.md §11。
---

## M1.5 批次完成状态（2026-12-19，主架构师，追加式）

M1.5 批次已交付并合入主分支（`3f361b7` → 合并点 `75a8893` → 集成修复 `f09ad68`），证据见 `docs/standalone/m1-batch15-report.md`。

上表 6 条验收条件的实际判定：

1. ✅ 源库全程只读（迁移前后字节一致，已实测）；
2. ⚠️ 每表行数一致 ✅；但「按主键排序后的内容 sha256 一致」**收窄一处**——`atom_store_fts_state.fts_format` 按目标库口径改写为 `tokenized`（ADR-023 A4），该表其余键值逐字相等，其余 12 张数据表逐字相等；
3. ✅ 关系完整性逐条计数并写进报告（precheck == postcheck，合计 10 条悬空；另补齐 `memory_profile_history.profile_id → memory_profiles.id`）；
4. ✅ FTS 重建后行数与基表一致（`memory_atoms_fts` 7/7、`livingmemory_graph_entries_fts` 5/5）；
5. ✅ dry-run / 逐行失败报告 / `--resume` 幂等 / 对账报告全部可用（`--resume` 端到端实测：第二次 imported=0 / skipped=56，退出码 0）；
6. ✅ 测试夹具已扩展到含图谱与 atoms 的合成老库（13 张可移植表 / 56 行）。

**集成中发现并修复的产品缺陷**：`livingmemory/migrations/verify.py` 的目标端读取此前用默认查询（只返回 active），导致含 superseded 行的老库被误判「目标缺失」并卡死工具自身的 `--validate` 门禁；该缺陷被迁移测试假实现（忽略状态过滤）掩盖了一个批次，已修复并加回归用例（详见报告 §5）。

**下一步**：M1.5 通过 → **W2 引擎解耦**具备启动条件（尚未启动）。

**负责人 2026-12-19 决策（ADR-024）**：独立服务覆盖率门槛**维持 80**，与上游 84 的统一推迟到 W2 完成后评估。M1.5 集成后实测独立服务覆盖率 81%（距门禁 1 个百分点；`kernel/text_processor.py` 54% 因内核未接线，`ports/selftest.py` 0% 因它是 CLI 自检入口）。

## W2a 批次完成状态（2026-12-23，主架构师，追加式）

负责人 2026-12-23 指示「不向原仓库提交任何 pr」并授权主架构师自主评估是否继续 W2；评估结论为**启动**，并按 **ADR-025** 把 W2 切为 W2a / W2b / W2c。本批交付 **W2a：引擎解耦（BM25 路 + 写侧 + 读侧 + 装配）**，W2b / W2c 未启动。

M1 完成判据的补齐情况：
1. Recall@5 宏平均 ≥95% 真实对拍 —— **仍未执行**（需上游同源驱动，属 W2c）；
2. **BM25-only 可运行（写入→检索闭环，health 标记 vector=disabled）—— 已交付并实测通过**（此前无引擎层、无法验收）；
3. 索引代际元数据齐全 —— M1 已交付；
4. 反思成本闸门 —— 属 M4，未启动；
5. 双时态 —— M1 已交付。

W2a 实测：主分支 `tests_new` **277 passed / 2 skipped / 3 deselected**；W2 门禁脚本 **19/19 PASS**；M1 脚本 27/27、M1.5 脚本 61/61 均 PASS；独立服务覆盖率 **82%**（ADR-024 门槛 80，exit 0）。详见 `docs/standalone/w2-engine-decoupling-report.md`。

**下一步**：W2b（atom / graph 存储移植与图谱路接线，补齐 `WritePort` 完整原子集）待负责人放行；远程 `origin/standalone/mcp-service` 仍停在 M0.1 的 `0edea50`，M1 / M1.5 / W2a 的提交**一律不推送**。

## W2b1 批次完成状态（2026-12-24，主架构师，追加式）

负责人 2026-12-24 指示「现在就开 W2b」。按 **ADR-026**，W2b 再拆为 W2b1（本批）与 W2b2（图谱侧）：上游图谱侧需移植约 3200 行且排序语义需单独设计，且上游对 atoms（失败致命）与 graph（失败仅记日志）的失败语义不同，分批才能各自被测试覆盖。

W2b1 交付：atom / source 存储移植（上游 `storage/atom_store.py` + `save_memory_source`）、共享领域模型包 `livingmemory/models/**`、契约 **A6**（`DocumentStore` 新增 7 个窄方法，八端口清单不变）、`WritePort.write` 的原子集补成「documents + FTS + atoms + source」并落在**同一事务**。

实测：主分支 `tests_new` **286 passed / 2 skipped / 3 deselected**；W2 门禁 **27/27**；M1 **27/27**、M1.5 **61/61**；独立覆盖率 **82%**（门槛 80，exit 0）。详见 `docs/standalone/w2b1-report.md`。

**下一步**：W2b2（图谱存储 + 图谱抽取 + 图谱路 + `graph` route）待放行；远程 `origin/standalone/mcp-service` 仍为 M0.1 的 `0edea50`，不推送。

## W2b2 批次完成状态（2026-12-24，主架构师，追加式）

负责人 2026-12-24 指示「现在就开 W2b2」。按 **ADR-026**，W2b2 = graph 存储 + 图谱抽取 + 图谱路检索 + `graph` route 接线；按 **ADR-027**（追加式）登记本批的 scope 落点、写侧失败语义、端口扩展 A7 与逐条等价改写。

W2b2 交付：图谱领域模型（`livingmemory/models/graph_models.py`，与上游逐行一致）、图谱抽取器与实体解析器（`livingmemory/kernel/**`，与上游逐行一致）、图谱存储层（`livingmemory/storage/graph_store.py`，SQL 单点收敛）、两个图谱检索器（`livingmemory/engine/retrieval/**`）、契约 **A7**（`DocumentStore` 新增 7 个图谱窄方法，八端口清单不变）、`WritePort.write` 原子集补成「documents + FTS + atoms + **graph** + source」并落在**同一事务**（冻结契约 §5 口径）、`graph` route 接线（`routes=("graph",)`）。

关键语义决策（ADR-027）：`graph_entries.session_id` 物理列承载 `space_id`（ADR-025 映射延续）；图谱写入失败**整单回滚**（偏离上游「失败只记日志」，失败面严格小于上游）；节点检索固定走 `LIKE`（上游两分支谓词相同，索引只是加速器）；图谱入口 FTS 统一到内核口径（索引侧与查询侧同口径）。**已知缺口**：M1.5 迁移进来的上游 UMO 值在 space 过滤下默认不可见（仅影响图谱路对遗留数据的召回），补救留 M4。

实测：主分支 `tests_new` **320 passed / 2 skipped / 3 deselected**；W2 门禁 **66/66**；M1 **27/27**、M1.5 **61/61**；独立覆盖率 **82%**（门槛 80，exit 0）；上游回归 **1 failed / 1762 passed / 2 deselected**（唯一失败为既有 Node 24 资产构建项，与本批无关）、插件覆盖率 **86%**（exit 0）。详见 `docs/standalone/w2b2-report.md`。

**下一步**：W2c（向量路完整接线 + Recall@5 真实对拍）待放行；远程 `origin/standalone/mcp-service` 仍为 M0.1 的 `0edea50`，M1 / M1.5 / W2a / W2b1 / W2b2 的提交**一律不推送**。

## 远程发布状态修订（2026-12-25，负责人新指示，追加式，不覆盖上文）

> **触发**：负责人 2026-12-25 指示「关联 https://github.com/Su-Qingmu/livingmemory-mcp 并在此提交代码、pr、issue，将当前成果推送一下」。
> **取代关系**：本节**取代**上文 M0.1–W2b2 各批「远程 `origin/standalone/mcp-service` 仍为 `0edea50`、一律不推送」的**暂缓状态**（该暂缓源于负责人 2026-12-23 / 2026-12-24 的「不推送 / 不向原仓库提交 PR」指示）。**「不向原仓库（上游 `astrbot_plugin_livingmemory`）提交任何 PR / Issue」的约束依旧有效** —— 本次推送、提 PR、建 Issue 的目标仓库是负责人自有的 `Su-Qingmu/livingmemory-mcp`。

### 1. 本次发布内容

| 项 | 值 |
| --- | --- |
| 目标仓库 | `Su-Qingmu/livingmemory-mcp`（负责人自有，public） |
| 目标分支 | `standalone/mcp-service` |
| 推送区间 | `0edea50` → `cb5f218`（M1 / M1.5 / W2a / W2b1 / W2b2 的代码与文档），其后 +1 个仅含本节的文档提交 |
| 提交数 | 相对 M0.1 基线共 **36** 个提交（本次文档提交后 **37** 个） |
| 差异规模 | 相对 master **156 files / +32685 / 零删除**（纯增量；本次文档提交只增加文档行） |
| PR | **#1**（**draft**）`standalone/mcp-service` → `master`：https://github.com/Su-Qingmu/livingmemory-mcp/pull/1 |
| PR 状态 | **draft 是有意保留**：master 是插件主线，合并与否属负责人决策，避免误合并 |
| Issue #3 | W2c：向量路完整接线 + Recall@5 真实对拍 —— https://github.com/Su-Qingmu/livingmemory-mcp/issues/3 |
| Issue #4 | 遗留图谱数据在 space 过滤下默认不可见（M4 回填 / 重新派生待定）—— https://github.com/Su-Qingmu/livingmemory-mcp/issues/4 |
| Issue #5 | 补独立复审（异构模型或人工）—— https://github.com/Su-Qingmu/livingmemory-mcp/issues/5 |

### 2. Issues 功能的前置处理

仓库此前**禁用** Issues 功能（`POST /repos/Su-Qingmu/livingmemory-mcp/issues` 返回 `410 Issues has been disabled in this repository`），三次 Issue 创建尝试均失败。本次已通过 REST API `PATCH /repos/Su-Qingmu/livingmemory-mcp`（`has_issues: true`，凭据具备 admin 权限）开启该功能，随后三个 Issue 创建成功（HTTP 201）。这是本次唯一一处**仓库设置变更**，其余写入均为分支内容。

### 3. 未纳入本次发布的内容

- 上游插件代码（`core/`、`storage/`、`tests/`、`main.py`、`pytest.ini`、`.github/**`）在移植分支上保持 copy-on-extract 原样，唯一例外 `.coveragerc`（已获批，ADR-023 登记）；
- **不向上游 `astrbot_plugin_livingmemory` 提交任何 PR / Issue**；
- W2c（向量路 + Recall@5 真实对拍）**未启动**，待办登记为 Issue #3；独立复审缺口登记为 Issue #5。

### 4. 并行的协作者 PR（不由本批产生）

- **#2** `docs/license-attribution` → `standalone/mcp-service`，作者 `Zi-Mo-2026`，内容为 AGPL-3.0 第 5 条修改声明 + NOTICE 版权归属（2 files / +26 / -0），状态 clean。
- 该 PR 不在本批范围内，本批**未触碰**；按协作约定**不设定时任务、不轮询**等待其合并，等负责人告知合入后再做后续（确认 master 侧亦有同等声明）。

### 5. 验收门禁（沿用 W2b2 实测值）

独立测试 320 passed / 2 skipped / 3 deselected；W2 门禁 66/66；M1 27/27；M1.5 61/61；独立覆盖率 82%（门槛 80，exit 0）；上游回归 1762 passed + 1 既有失败（`test_dashboard_build_outputs_are_current`，Node 24 资产构建过期，与本批无关）。

