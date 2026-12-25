# W2b1 交付报告：atom / source 存储移植与写侧完整原子集

> 批次：W2b1（W2 的第二个子批）｜日期：2026-12-24｜主架构师：MCode
> 上游参考：`reference/astrbot_plugin_livingmemory`（只读，copy-on-extract）
> 决策依据：ADR-026｜契约扩展：ports-contract.md §13（A6）

## 0. 结论

- **触发**：负责人 2026-12-24 指示「现在就开 W2b」。按 ADR-025，W2b = atom/graph 存储移植与图谱路接线；ADR-026 把 W2b 再拆为 **W2b1（本批）** 与 **W2b2**。
- **本批兑现的东西**：冻结契约 `WritePort.write` 的写入集合从「documents + FTS」补成 **「documents + FTS + atoms + source」**，四个写入动作落在**同一个事务**里；任一环节失败 → 全部回滚。
- **实测**：主分支 `tests_new` **286 passed / 2 skipped / 3 deselected**（+9）；W2 门禁脚本 **27/27 PASS**（+8 项 W2b1 断言）；M1 脚本 **27/27**、M1.5 脚本 **61/61**；独立服务覆盖率 **82%**（≥ ADR-024 的 80 门槛，exit 0）。
- **未推送、未提 PR**：远程 `origin/standalone/mcp-service` 仍是 M0.1 的 `0edea50`。

## 1. 为什么要再拆一刀

ADR-025 把 W2 切成 W2a / W2b / W2c。开工前实测上游图谱侧的真实体量：

| 上游模块 | 行数级 | 说明 |
| --- | --- | --- |
| `core/models/graph_models.py` | 中 | 图谱节点 / 边 / 条目模型 |
| `core/processors/entity_resolver.py` + `graph_extractor.py` | 539 | 图谱抽取（**纯规则，不依赖 LLM**，已核实可移植） |
| `storage/graph_store.py` + `graph_store_read/write/snapshot.py` | 1886 | 图谱存储 |
| `core/managers/graph_memory_manager.py` | 415 | 写侧图谱索引 |
| `core/retrieval/graph_retriever.py` + `graph_keyword_retriever.py` | 中 | 图谱检索路 |

合计约 **3200 行**，且图谱路的排序语义要单独设计。故拆为：

- **W2b1（本批）**：atom 存储 + source 存储 + 写侧完整原子集 —— 纯写入侧，直接兑现冻结契约的原子集要求。
- **W2b2**：graph 存储 + 图谱抽取 + 图谱检索 + `graph` route 接线。
- **W2c**（不变）：向量路完整接线 + Recall@5 真实对拍。

拆分还有一条实质理由：**上游对 atoms 与 graph 的失败语义不同** —— atom 写失败是致命的（错误抛给调用方），graph 索引失败**只记日志**、由重建对账兜底。分开做，这两套语义各自能被测试覆盖；混在一批里容易只测到其中一套。

## 2. 交付清单

| 文件 | 性质 | 内容 |
| --- | --- | --- |
| `livingmemory/models/memory_atom.py` | 新增 | 上游 `core/models/memory_atom.py` 原样搬运：`MemoryAtom` / `AtomType` / `DecayType` / `AtomStatus` / `compute_decay_score` / `compute_ttl` |
| `livingmemory/models/json_utils.py` | 新增 | 上游 `core/utils/json_utils.py`（`safe_json_dict`） |
| `livingmemory/storage/atom_store.py` | 新增 | 上游 `storage/atom_store.py` 的持久化面：`insert_many` / `get` / `get_by_parent` / `delete_by_parent` / `batch_delete_by_parent` / `count_atoms` / `count_by_type` / `get_stats` |
| `livingmemory/storage/source_store.py` | 新增 | `memory_sources` 的 upsert / 读 / 删（上游 `save_memory_source`） |
| `livingmemory/ports/document_store.py` | 契约扩展（A6） | 新增 7 个窄方法（见 §3.1） |
| `livingmemory/storage/document_store.py` | 扩展 | 委托到上面两个存储模块，SQL 不出存储层 |
| `livingmemory/engine/write.py` | 扩展 | 写入集合改为单事务：documents + FTS + atoms + source；`forget` 同时清原子与原文 |
| `livingmemory/engine/search.py` | 扩展 | `get(include_atoms/include_source)` 走真实存储读取 |
| `tests_new/engine/test_atom_write_path.py` | 新增 | 9 项（TTL/衰减、FTS 行、原文、读出、回滚、幂等、旧类型降级、计数） |
| `tests_new/contract/{fakes_store.py,test_ports_contract.py}` | 契约同步 | 签名快照与假实现按 A6 更新 |
| `scripts/verify_standalone_w2.py` | 扩展 | 新增 8 项 W2b1 门禁（原子集、回滚、TTL 表逐项对拍） |
| `docs/standalone/{architecture-decisions.md,ports-contract.md,implementation-roadmap.md}` | 文档 | ADR-026 / §13 A6 / 路线图状态 |

## 3. 上游搬运对照

### 3.1 契约扩展 A6（八端口清单不变）

| 方法 | 语义 |
| --- | --- |
| `insert_atoms(parent_memory_id, atoms, *, tx)` | 插入原子；存储层重算时间派生字段；每个原子同事务写一行 FTS |
| `list_atoms_by_parent(parent_memory_id, *, tx)` | 按 id ASC 返回该记忆的原子 |
| `delete_atoms_by_parent(parent_memory_id, *, tx)` | 删原子及其 FTS 行 |
| `count_atoms(*, tx)` | 原子总数 |
| `upsert_memory_source(memory_id, source, *, tx)` | 原文消息 upsert |
| `get_memory_source(memory_id, *, tx)` | 读原文消息 |
| `delete_memory_source(memory_id, *, tx)` | 删原文消息 |

沿用 ADR-023 A2 的处置逻辑：**不新增整套表访问端口**，SQL 全部留在 `livingmemory/storage/**`。

### 3.2 只换宿主接缝

| 上游 | 独立服务 |
| --- | --- |
| `storage/atom_store.py` 自建 aiosqlite 连接（每次调用一条） | 复用 DocumentStore 连接（ADR-005 单写连接 + WAL 读） |
| `from astrbot.api import logger` | `livingmemory.logging.logger` |
| `core/models/memory_atom.py` 放在 core 下，被 engine 与 storage 同时 import | 镜像为共享包 `livingmemory/models/**`，engine 与 storage 互不依赖 |
| 原子归属过滤 `adapter_sql` | 无适配器维度 → 不过滤（与上游无上下文分支一致） |

### 3.3 算法与参数（逐项对拍）

| 项 | 上游值 | 本批实测 | 结论 |
| --- | --- | --- | --- |
| `_ATOM_TTL_CONFIG` 基表 | episodic 7 / planned 2 / factual 180 / relational 90 / preference 60 / unknown 30 | 门禁逐项对拍通过 | 一致 |
| TTL 公式 | `base_ttl × (0.5 + clamp(importance)) × (1 + min(0.5, n×0.1))`，下限 1 天 | 一致 | 一致 |
| planned + event_time | `base_ttl + 距事件天数` | 一致 | 一致 |
| 写入时重算字段 | `created_at / last_accessed_at / ttl_days / decay_type / expires_at` | 一致 | 一致 |
| 旧 atom_type | 降级为 `unknown` 并只告警一次 | 一致 | 一致 |
| 衰减公式 | linear / step / exponential 三分支 | 随模型原样搬运 | 一致 |

## 4. 刻意的差异（均已登记）

1. **原子性比上游更严**：上游先提交文档、再单独提交 atoms；atom 失败时**文档不回滚**（留下孤儿文档），只有 source 失败才删记忆。独立服务按冻结契约 §5 用**一个事务**写全集合 → 任一失败全部回滚。**本服务的失败面严格小于上游**；这是契约要求，不是算法改动。
2. **atom FTS 口径**：上游 atom FTS 内容 = 纯词元；本服务沿用 M1.5 已写入迁移库的**内核口径**（jieba 词元 + CJK 二字组，`preprocess_for_bm25`），与 `atom_store_fts_state.fts_format='tokenized'`（ADR-023 A4）一致，索引侧与查询侧同口径，不新增第二套口径。
3. **原文负载形状**：上游 `save_memory_source` 收 list，本服务冻结 DTO `MemoryWrite.source` 是单条 → 落库时存为**单元素 JSON 数组**，保持迁移行的数组形状。
4. **不自动派生原子**：上游在 `summary_schema_version == "v2"` 时用 `classify_atoms` 自动派生原子；本服务只写调用方显式给出的原子（`MemoryWrite.atoms`）。
5. **scope 映射沿用 ADR-025**：上游 atom 的 session/adapter 过滤在独立服务不存在（无适配器维度），故本批的原子读取按 `parent_memory_id` 精确取，不做空间过滤。

## 5. 验收证据（实测数字）

| 项 | 命令 | 结果 |
| --- | --- | --- |
| 主分支全量 | `pytest -c tests_new/pytest.ini tests_new` | **286 passed / 2 skipped / 3 deselected**（零失败） |
| 引擎子集 | `pytest ... tests_new/engine` | **54 passed**（W2a 45 + W2b1 9） |
| W2 门禁 | `python scripts/verify_standalone_w2.py` | **27/27 PASS**，exit 0 |
| M1 端到端 | `python scripts/verify_standalone_m1.py` | **27/27 PASS**，exit 0 |
| M1.5 端到端 | `python scripts/verify_standalone_m15.py` | **61/61 PASS**，exit 0 |
| 独立覆盖率 | `coverage run --rcfile=tests_new/coveragerc-standalone.ini ...` | **82%**（5498 语句 / 835 未覆盖），`--fail-under=80` **exit 0** |
| 端口自检 | `python -m livingmemory.ports.selftest` | OK |

## 6. 集成中发现并修复的问题

| # | 位置 | 现象 | 根因 | 处置 |
| --- | --- | --- | --- | --- |
| 1 | 契约签名快照 | 全量测试 **2 failed**（`test_ports_contract.py:223`） | **快照按设计拦住了未经授权的契约变更** —— 我新增的 A6 方法未登记 | 由契约独占者（主架构师）按 A6 更新快照与假实现；这正是该快照的用途 |
| 2 | `livingmemory/storage/document_store.py` | 委托方法全部 `NameError: _atom_store is not defined` | 委托体写了、模块导入没加 | 补 `from . import atom_store as _atom_store` / `source_store` |
| 3 | `scripts/verify_standalone_w2.py` | 回滚断言误报 | 把**上一次成功写入**的文档算进了回滚判定 | 改为回滚前后计数对比 |

第 2 处是真实缺陷（会让所有 atom 写入路径直接崩），第 1、3 处是本批自身的登记/断言问题。

## 7. 未验证事项（不得写成已完成）

1. **atom 检索路未移植**：scope 过滤的 `search_fts`、`touch` / `reinforce`、过期清扫（`expire_stale_atoms` / `cleanup_forgotten` / `forget_expired_atoms`）属 W2b2。
2. **图谱侧整体未做**：graph 存储、图谱抽取、图谱检索、`graph` route 属 W2b2。
3. **真实上游老库的原子行未实测**：本批的原子读写在**合成数据**上验证；真实老库的 `memory_atoms` 行（可能含旧 `atom_type`、悬空 `parent_memory_id`）尚未跑过一次迁移 + 写入闭环。
4. **Recall@5 真实对拍仍未执行**（属 W2c）。
5. **Python 3.12 侧仍未实跑**；**Node 24 资产构建**仍未在本机验证。
6. **WAL 多连接并发压测未做**（沿用 M1 记录的风险）。

## 8. 下一步

- **W2b2**：graph 存储移植（1886 行）+ 图谱抽取（纯规则，已确认不依赖 LLM）+ 图谱检索路 + `graph` route 接线；届时 `WritePort` 的原子集再补上 graph entries（上游语义：graph 索引失败只记日志、不回滚）。
- 远程仍为 M0.1 的 `0edea50`，本批提交**不推送**。

## 9. 上游回归证据（零退化）

在 AstrBot CI 布局副本中同步本批的 13 个文件后，按上游 CI 同款命令复跑：

| 项 | M1/M1.5/W2a 基线 | W2b1 后实测 | 判定 |
| --- | --- | --- | --- |
| 上游测试 | 1 failed / 1762 passed / 2 deselected | **1 failed / 1762 passed / 2 deselected**（186.83s） | 逐项一致 |
| 唯一失败项 | `tests/test_dashboard_assets.py::test_dashboard_build_outputs_are_current` | **同一项**（Node 24 资产构建，与本批无关） | 非本批引入 |
| 插件覆盖率门禁 | `coverage report --fail-under=84` exit 0 | **exit 0** | 零退化 |
| 独立包是否被计入插件覆盖率 | 否 | **否**（`livingmemory/**` 含 `engine/`、`models/`、`storage/` 均被 `.coveragerc` 的 `livingmemory/*` omit 排除，覆盖率报告里不出现） | 收集面恒定 |
| 上游插件代码 | 零改动 | **零改动**（copy-on-extract） | 不变 |
