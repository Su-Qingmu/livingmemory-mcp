# W2b2 交付报告：图谱存储 + 图谱抽取 + 图谱路 + graph route 接线

> 批次：W2 引擎解耦的第 3 段（ADR-025 划分 W2a / W2b / W2c，ADR-026 把 W2b 拆成 W2b1 / W2b2）。
> 本批 = **W2b2**：图谱侧。
> 日期：2026-12-24 ｜ 主架构师：MCode ｜ 决策记录：ADR-027（追加式，不覆盖 ADR-025 / ADR-026）
> 远程状态：**本批全部改动只在本地分支，未推送、未向原仓库提任何 PR**（负责人 2026-12-24 指示）。

---

## 1. 交付范围

| 项 | 内容 |
| --- | --- |
| 目标 | 把上游图谱侧（存储 / 抽取 / 检索）移植进独立服务，并接上 `routes=("graph",)` 这条可请求的检索路线 |
| 新增文件 | 9 个（4 个内核/模型、1 个存储层、3 个检索层、1 个 `__init__`） |
| 修改文件 | 11 个（3 个引擎、2 个端口/存储实现、2 个契约测试、1 个引擎测试、1 个门禁脚本、2 个文档） |
| 新增测试 | `tests_new/graph/**` 6 个文件 / 33 项；门禁脚本新增 39 项断言 |
| 决策 | ADR-027（追加式）+ 契约修订 A7（ports-contract §14） |
| 未推送 | 是（远程 `standalone/mcp-service` 仍停在 M0.1 的 `0edea50`） |

### 1.1 新增文件

| 文件 | 行数 | 上游来源 | 性质 |
| --- | --- | --- | --- |
| `livingmemory/models/graph_models.py` | 65 | `core/models/graph_models.py` | **逐行搬运**（差异 0 行） |
| `livingmemory/kernel/entity_resolver.py` | 35 | `core/processors/entity_resolver.py` | **逐行搬运**（差异 0 行） |
| `livingmemory/kernel/graph_extractor.py` | 568 | `core/processors/graph_extractor.py` | **逐行搬运**（差异 0 行，仅相对导入改写） |
| `livingmemory/kernel/__init__.py` | 8 | —— | 新建（顺带补上 W2 之前遗漏的包声明） |
| `livingmemory/storage/graph_store.py` | 866 | `storage/graph_store.py` + `graph_store_write.py` + `graph_store_read.py` | 搬运 + 接缝改写（见 §3） |
| `livingmemory/engine/retrieval/route_execution.py` | 42 | `core/retrieval/route_execution.py` | 搬运 + logger 替换 |
| `livingmemory/engine/retrieval/graph_keyword_retriever.py` | 210 | `core/retrieval/graph_keyword_retriever.py` | 搬运 + 存储接缝 / scope 口径改写 |
| `livingmemory/engine/retrieval/graph_retriever.py` | 182 | `core/retrieval/graph_retriever.py` | 搬运 + 向量半边可空 |

### 1.2 修改文件

| 文件 | 改动 |
| --- | --- |
| `livingmemory/ports/document_store.py` | 契约 A7：新增 7 个图谱窄方法 |
| `livingmemory/storage/document_store.py` | A7 的委托实现（SQL 全在 `storage/graph_store.py`） |
| `livingmemory/engine/write.py` | 写侧原子集加入图谱；`forget` 连带清理图谱产物 |
| `livingmemory/engine/search.py` | 接线 `graph` 路线；`stats()` 暴露图谱计数 |
| `livingmemory/engine/service.py` | 装配图谱抽取器 / 关键词检索器 / 图谱融合器 |
| `tests_new/contract/fakes_store.py` | 假存储补齐 A7 方法 |
| `tests_new/contract/test_ports_contract.py` | 契约签名快照补 A7 七项 |
| `tests_new/engine/test_search_port.py` | 替换 W2a 时期「graph 路未接线」的旧断言 |
| `scripts/verify_standalone_w2.py` | 门禁从 27 项扩到 66 项 |
| `docs/standalone/architecture-decisions.md` | ADR-027 |
| `docs/standalone/ports-contract.md` | §14 冻结修订 A7 |

---

## 2. 逐行对拍证据

`graph_extractor.py` / `entity_resolver.py` / `graph_models.py` 三个搬运件与上游做了**脚本化逐行 diff**（对齐类定义起始行、忽略行尾空白）：

| 文件 | 上游行数 | 本仓库行数 | 差异 |
| --- | --- | --- | --- |
| `graph_extractor.py` | 568 | 567 | 0（仅末尾空行） |
| `entity_resolver.py` | 35 | 34 | 0（仅末尾空行） |
| `graph_models.py` | 65 | 64 | 0（仅末尾空行） |

对拍过程中**抓到并修掉了 1 处真实转写错误**：上游是 `getattr(atom.decay_type, "value", atom.decay_type)`（3 参），首版误写成 `getattr(atom, "decay_type", "value", atom.decay_type)`（4 参，运行即 `TypeError`）。该错误由 `tests_new/engine/test_atom_write_path.py` 的 7 个原子写侧用例暴露，已修正后全绿。

`route_execution.py` / `graph_keyword_retriever.py` / `graph_retriever.py` 三个检索件**不是逐行一致**，因为它们含刻意的接缝改写（存储端口、scope 口径、向量半边可空、索引口径统一）。这些差异全部登记在 ADR-027，并由门禁与单测钉住数值（权重、公式、排序）。

---

## 3. 语义决策（ADR-027 摘要）

完整版见 `docs/standalone/architecture-decisions.md` 的 ADR-027。要点：

1. **scope 落点**：`graph_entries.session_id` 物理列在独立服务承载 **space_id**。上游只有一个作用域维度（UMO），ADR-025 已把它映射为 space；独立服务同样只有一个作用域维度。过滤语义照搬上游 `memory_scope_sql`（无过滤 / `= ?` / `IN (...)`），且**过滤在 LIMIT 之前**（同 A5 的理由：事后过滤会让别的空间挤占候选池）。
2. **写侧失败语义**：图谱写入**并入文档事务**。冻结契约 §5 的原子集本来就列了 graph。上游 `graph_memory_manager.index_memory` 失败只记日志不回滚（文档已提交、图谱半成品残留）；本服务整单回滚，**失败面严格小于上游**（同 ADR-026 对 atoms 的处置逻辑）。
3. **端口扩展 A7**：`DocumentStore` 新增 7 个窄方法，八端口清单不变；SQL 全部收敛在 `livingmemory/storage/graph_store.py`，引擎层零 SQL。
4. **等价改写**（语义不变，逐条登记）：`memory_scope_sql` → `_scope_clause`；`adapter_sql` → 删除（无适配器维度，上游无上下文时本就不过滤）；`DOCUMENT_STATUS_EXPRESSION`（metadata JSON）→ 冻结 schema 的 `documents.status` 列；节点检索的 trigram / bigram FTS → 固定走 `LIKE`（上游两分支谓词相同，索引只是加速器，trigram 本就是能力探测的回退分支）；节点归档过滤的 CASE → 单一等价谓词；图谱入口 FTS 分词 → 统一到内核口径（jieba 词元 + CJK 二字组，索引侧与查询侧同口径）；`RETURNING id` → SELECT-then-INSERT/UPDATE。
5. **向量半边**：本批只跑关键词半边，走上游自带的降级分支；alpha/beta/gamma/delta = 0.55/0.2/0.15/0.1、decay_rate 0.01、atom 级 TTL 因子全部不动。向量半边属 W2c。
6. **hybrid 路不改**：上游 hybrid = BM25 + 向量，本服务保持不变。契约 §7「召回走 BM25 + Graph」的落地口径是「图谱路作为可显式请求的独立路线提供」，把图谱并入 hybrid 融合会改排序语义，需另开 ADR。

---

## 4. 测试与门禁证据

全部在 `D:\SQM\desktop\gowork\LM-MCP\livingmemory-mcp`、Python 3.14.2 / pytest 9.1.1 / faiss 1.16.1 环境实测。

| 门禁 | 命令 | W2b1 时 | W2b2 后 | 结果 |
| --- | --- | --- | --- | --- |
| 独立测试 | `pytest -q -c tests_new/pytest.ini tests_new` | 286 passed / 2 skipped / 3 deselected | **320 passed / 2 skipped / 3 deselected** | ✅ |
| W2 门禁 | `python scripts/verify_standalone_w2.py` | 27/27 | **66/66** | ✅ exit 0 |
| M1 门禁 | `python scripts/verify_standalone_m1.py` | 27/27 | **27/27** | ✅ exit 0 |
| M1.5 门禁 | `python scripts/verify_standalone_m15.py` | 61/61 | **61/61** | ✅ exit 0 |
| 端口自检 | `python -m livingmemory.ports.selftest` | OK | **OK** | ✅ |
| 独立覆盖率 | `coverage run --rcfile=tests_new/coveragerc-standalone.ini` | 82%（fail_under=80 → exit 0） | **82%（6262 语句 / 931 未覆盖）exit 0** | ✅ |

门禁脚本新增的 39 项断言覆盖：图谱 SQL 只存在于 `livingmemory/storage/**`；写入集合产出图谱产物；graph 路线能召回写入的记忆；路线计数正确；入口 scope 列确实是 space_id；跨空间不可见；`forget` 清掉该记忆的图谱产物；图谱失败向上抛出且**文档行随事务回滚**；图谱打分公式与上游公式逐位对齐；分解字段键名与上游一致；扩展权重 0.7 × 基线 0.35。

---

## 5. 上游回归证据（零退化）

在 AstrBot CI 布局 `reference\AstrBot\data\plugins\astrbot_plugin_livingmemory` 执行（Python 3.14.2 + AstrBot@a5fc0af 全依赖）：

| 指标 | W2b1 基线 | W2b2 后 | 判定 |
| --- | --- | --- | --- |
| 上游测试 | 1 failed / 1762 passed / 2 deselected | **1 failed / 1762 passed / 2 deselected** | ✅ 零退化 |
| 插件覆盖率 | 19582 / 2738 / 86% | **19582 / 2735 / 86%** | ✅ exit 0（`--fail-under=84`） |

唯一失败仍是 `tests/test_dashboard_assets.py::test_dashboard_build_outputs_are_current` —— **Node 24 资产构建产物过期**，与本批无关（上游既有失败，W2a / W2b1 批次已同样登记）。

本批新增/修改的 24 个文件已逐文件同步进 CI 布局（`Copy-Item` 不带 `-Recurse`，同步后逐文件 SHA-256 校验，全部一致）。

---

## 6. 未做的部分（明确列出，不得视为已完成）

| 项 | 状态 | 去向 |
| --- | --- | --- |
| `graph_store_snapshot.py`（527 行，图快照 / 图视图） | **未搬** | ADR-009 不实现 WebUI；留 M4/M5 |
| `graph_vector_retriever.py`（292 行，图谱向量半边） | **未搬** | W2c（向量路完整接线） |
| `graph_memory_manager.py`（415 行，上游编排器） | **未搬** | 职责由 `engine/write.py` + `engine/search.py` 承担；上游「失败只记日志」语义已被 ADR-027 替换 |
| `replace_all_from` / `clear_all`（shadow DB 重建 / 管理） | **未搬** | M4 运维批次 |
| 图谱向量索引（`graph_entries.vector_doc_id` 的写入） | **未做** | W2c |
| 原子 scope 检索路（带过滤的 atom `search_fts`）、`touch` / `reinforce`、过期清扫 | **未做** | ADR-026 已登记为 W2b2/M4 后续项，本批未纳入 |
| 上游 `classify_atoms` 的自动原子抽取 | **未做** | 独立服务只写调用方显式给出的原子（ADR-025） |
| 图谱路的 Recall@5 真实对拍 | **未做** | 需真实老库与上游同源驱动，属 W2c 之后 |
| 独立复审子代理 | **未产出结论** | 见 §8 |

---

## 7. 已知缺口与风险

1. **遗留图谱数据在 space 过滤下默认不可见**。M1.5 从上游库迁移进来的 `graph_entries.session_id` 是上游 UMO 字符串，与独立服务的 space_id 命名空间不同 → 这些遗留入口检索不到。影响面**仅限图谱路对遗留数据的召回**；`documents` / atoms / source 的迁移数据不受影响。补救路径：M4 按 space 重新派生图谱，或提供一次性回填工具（本批均未做）。
2. **节点检索走 `LIKE`，没有索引**。语义与上游完全一致（上游 trigram 分支内部也是 `LIKE`），但图谱节点量大时是全表扫描。已登记为后续性能批次的候选。
3. **图谱向量半边缺席**。本批的图谱路只有关键词腿，向量腿属 W2c；在此之前，图谱路的召回质量弱于上游完整形态。
4. **`graph_entries.session_id` 的语义已变**（承载 space_id）。这是 ADR-025 映射的延续，但列名与内容语义不再同名 —— 已在 ADR-027 与本报告显式登记，避免后续读者误用。

---

## 8. 子代理实况（如实登记）

本批**未产出独立复审结论**。原因链：

1. 计划使用的 `custom_provider:qiqi/gpt-6.2-sol` 在当前模型目录**不可用**，运行时直接拒绝派工（W2a 批次已同样登记）。
2. 改用继承模型的两轮派工在 **30 分钟内零输出**被终止（W2a 批次），本批沿用同一处置，未再重复消耗。

替代证据（本批实际做的）：

- **逐行对拍**：三个搬运件与上游差异 0 行（并因此抓到 1 处真实转写错误）。
- **数值对拍**：门禁脚本用上游公式逐位比对图谱打分与扩展权重。
- **行为对拍**：`tests_new/graph/**` 33 项 + 门禁 39 项断言覆盖 scope 过滤、persona 过滤、归档排除、孤儿节点回收、共享节点存活、事务回滚、路线计数、分解键名。

**仍然缺**：一次独立的人工或异构模型复审。若负责人要求，本批应在推送前补。

---

## 9. 提交与远程状态

- 本地分支：`standalone/mcp-service`，本批提交后共 **35 个本地提交**（`git rev-list --count 0edea50..HEAD`，含合并提交），**全部未推送**。
- 远程 `refs/heads/standalone/mcp-service` 仍为 M0.1 的 `0edea50`；远程 master 为 `8864655`。
- **未向原仓库提交任何 PR**（负责人 2026-12-24 指示「不要提交任何 pr 到原仓库」）。

> **追加修订（2026-12-25，追加式，不覆盖上文）**：负责人当日改指示「关联 https://github.com/Su-Qingmu/livingmemory-mcp 并在此提交代码、pr、issue，将当前成果推送一下」。本批成果已推送至负责人自有仓库的 `standalone/mcp-service`（`cb5f218`），并开 **PR #1（draft，→ master）** 与 **Issue #3 / #4 / #5**。上文「全部未推送 / 远程仍为 `0edea50`」是**批次收尾当时的状态**，已被取代；「不向原仓库（上游 `astrbot_plugin_livingmemory`）提交任何 PR」的约束**依旧有效**。详见 `docs/standalone/implementation-roadmap.md` 的「远程发布状态修订（2026-12-25）」一节。
- 上游 `storage/`、`core/`、`tests/`、`main.py`、`pytest.ini`、`.github/**` **零改动**（copy-on-extract 约束）。
> **追加修订（2026-12-25，lint 整改修法 B，追加式）**：负责人选定按上游 AstrBot ruff 口径整改新增代码。`livingmemory/`、`tests_new/`、`spikes/` 与 `scripts/verify_standalone_*.py` 已全量 `ruff check --fix`（含 UP031 手工改 f-string 37 处）+ `ruff format`，本地同口径 355 条 → 0 条，format 128 文件全过；全量 tests_new 319 passed / 3 skipped / 3 deselected（与整改前基线一致），W2/M1/M1.5 门禁 66/66、27/27、61/61。上文「三个搬运件与上游逐行对拍差异 0 行」的证据自此**不再成立**（graph_extractor.py、entity_resolver.py、models/graph_models.py 已被 format 与 lint 整改改写）；等价性改由数值对拍与行为对拍（tests_new/graph 33 项 + 门禁断言）承接，整改前后测试结果一致即为新证据。E402 保留 2 处带理由 noqa（scripts/verify_standalone_m15.py 的 sys.path bootstrap）。上游文件仍零改动。
