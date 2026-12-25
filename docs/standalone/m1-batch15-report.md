# M1.5 批次（全表迁移）统一交付报告（主架构师统稿）

> 日期：2026-12-19｜主架构师：MCode｜分支：standalone/mcp-service（本地，**未推送**）
> 范围：M1.5 全表迁移批次（W3-ext 测试侧 + W1-migrate-ext 实现侧 + 主架构师集成）；**不含 W2 引擎解耦**
> 上游基线：astrbot_plugin_livingmemory @ 8864655（v2.18.1）；上游回归目录 `reference/AstrBot/data/plugins/astrbot_plugin_livingmemory`（CI 布局）

## 0. 一句话结论

M1.5 批次交付并合入主分支：**13 张可移植运行时表全部搬入新库**（57 行、0 失败、0 跳过），两个 FTS 索引按基表重建（7/7、5/5），关系完整性 precheck == postcheck（10 条悬空逐条相等）；主分支复跑 **232 passed / 2 skipped / 3 deselected（零失败）**，主架构师端到端脚本 **61/61 PASS**，上游插件回归 **1762 passed / 1 failed（仅 Node 资产用例）/ 2 deselected、coverage 86%（门禁 84 通过）——零退化**。

集成过程中**新发现并修复 2 处同源产品缺陷**——① 迁移校验只读 active 状态，把含 superseded 行的老库误判为「目标缺失」并卡死工具自身的 `--validate` 门禁；② resume 快照同样只读 active 状态，导致已迁移的 superseded 文档被重复导入、链路引用不重映射——并**补上 1 处覆盖缺口**（此前验收只驱动冻结端口方法，**没有驱动生产迁移路径**）。

两个待裁决风险：**风险 A 撤销**（经代码核查不成立，无需字段映射）；**风险 B 裁定为「保留改写 + 显式登记」**，验收口径因此收窄一处，已在 ADR-023 A4 与 ports-contract §11 A4 追加式记录，**需负责人知悉**（见 §4.2 与 §10）。

## 1. 批次完成条件核对

| # | 完成条件 | 判定 | 证据 |
| --- | --- | --- | --- |
| 1 | 13 张可移植运行时表全部搬入新库 | ✅ | 生产路径 imported=57、failed=0、skipped=0（§3.2） |
| 2 | 每表行数与源一致 | ✅ | 逐表 source==imported==target==夹具常量（§3.2） |
| 3 | 除已登记改写外，逐格内容与源一致 | ✅ | 逐格比对差异集合 **恰等于** 报告 `transformations`（§3.2） |
| 4 | 关系完整性对账（ADR-023 冻结 7 条 + 补齐 1 条 + 文档引用 4 条） | ✅ | precheck==postcheck，合计 10 条悬空逐条相等（§3.2） |
| 5 | 两个 FTS 索引重建，行数=基表行数 | ✅ | memory_atoms_fts 7/7、livingmemory_graph_entries_fts 5/5，consistent=True |
| 6 | 源库只读（禁止原地迁移） | ✅ | 迁移前后源库文件**字节一致**（§3.2） |
| 7 | 迁移导入不触发外键强制，悬空引用计数入报告 | ✅ | 悬空引用被导入并逐条计数（precheck/postcheck 均有样本） |
| 8 | 业务表 SQL 只在 `livingmemory/storage/**` | ✅ | 新增 `storage/legacy_import.py` 持有全部 SQL；迁移工具只经端口方法写入 |
| 9 | dry-run / 校验 / 失败报告 / resume 可用 | ⚠️ | dry-run、校验、失败报告已实测；**resume 端到端实测通过**（第二次 imported=0/skipped=56），但未在含真实唯一键冲突的老库上验证（§7） |
| 10 | 上游插件零退化 | ✅ | 1762 passed / 1 failed（Node 资产）/ coverage 86%（§3.3） |

> 条件 9 为 ⚠️：功能已实测成立（幂等），但夹具不含唯一键冲突样本，`resume` 的「跳过已存在行」分支只在 W1 单测中覆盖（§7）。

## 2. 交付物与合并轨迹

| 提交 | 内容 | 来源 |
| --- | --- | --- |
| ad20d7d | ADR-023 负责人决策 + 端口契约 A2（两个迁移专用方法） | 主架构师 |
| cadd872 | 端口契约 A3 澄清（行数口径 / 列校验边界 / 不触发外键强制） | 主架构师 |
| 89d1185 / 2d7dafc | W3-ext：全表夹具（13 表 56 行 + 固定悬空）+ 对账口径 | worker |
| acb98f7 / 2bfd484 | W3-ext：契约层假实现 + 签名快照 + 5 个用例 | worker |
| 3f361b7 | W1-migrate-ext：全表搬运实现 + 两个端口方法 + 关系对账 | worker |
| 75a8893 | 合并 W1-migrate-ext（冲突 1 处，按语义裁决，见下） | 主架构师 |
| f09ad68 | 集成修复：校验状态过滤缺陷 + 改写登记 + 生产路径端到端用例 + ADR/契约 A4 | 主架构师 |
| 0f6be4f | M1.5 端到端验证脚本（61/61 PASS）+ resume 快照状态过滤缺陷修复 | 主架构师 |
| bcb4320 / 3514b0a / 86444d7 | M1.5 统一报告 + 报告补记（脚本证据 / 第二处缺陷 / §10 决策请求） | 主架构师 |

**合并冲突裁决**：`tests_new/contract/fakes_store.py` 两侧都向 `FakeDocumentStore` 增加了 `import_legacy_rows` / `rebuild_fts_table`。取 W3-ext 版本（主分支侧），理由：其实现是 W1 版本的**严格超集**（唯一键冲突整批回滚、FTS 按基表重建并返回索引行数、`legacy_table`/`fts_index` 只读访问器），W1 的简化实现会让已合并的 5 个契约层用例失败；W1 在该文件的全部贡献已被覆盖，无内容丢失。裁决理由写入合并提交信息。

## 3. 集成验证证据

### 3.1 独立服务测试（主分支 `standalone/mcp-service`）

| 命令 | 结果 |
| --- | --- |
| `pytest -c tests_new/pytest.ini tests_new` | **232 passed / 2 skipped / 3 deselected**（12.03s，零失败） |
| `pytest -m eval -c tests_new/pytest.ini tests_new` | 3 passed / 233 deselected（harness 级守门，非真实语义质量） |
| `python -m livingmemory.ports.selftest` | OK（8 端口 / DTO frozen+slots / 错误分类一致 / 鉴权 helper 生效） |

进度对照：M1.5 合并前 **196 passed / 7 skipped / 3 failed**（3 failed 为 W1 实现未落地的预期中间态）→ 合并实现后 **229 passed / 2 skipped** → 集成修复后 **231 passed / 2 skipped** → 补 resume 回归用例后 **232 passed / 2 skipped**。

剩余 2 个 skip 均带明确触发条件（符合「skip 必须带触发条件」）：

- `tests_new/parity/test_recall_parity.py`：需 legacy 召回驱动（`LM_PARITY_LEGACY_DRIVER`）与新检索栈（`livingmemory.core`）双到位——属 W2 范围；
- `tests_new/regression/test_legacy_regression.py`：opt-in（`LM_RUN_LEGACY_REGRESSION=1`，约 4 分钟），collect-only 证据保留在基线数字里。

### 3.2 生产路径端到端（CLI → DocumentsImporter + RuntimeTableImporter → 对账）

这是本批次**新增**的验收层：此前 M1.5 的验收用例只驱动冻结端口方法（`tests_new/parity/migration_reconcile.py`），**没有驱动真正上线的迁移代码路径**。新增用例走生产 CLI + 真实 `SQLiteDocumentStore`（`tests_new/migration/test_production_migration_e2e.py`）。

| 检查项 | 结果 |
| --- | --- |
| CLI 退出码 / 报告状态 | 0 / `ok`；`failed_total=0`；`checksum_match=True`；`chain_broken=0` |
| documents 导入 | 13/13 |
| 运行时表导入 | 13 张表 / 57 行 / failed=0 / skipped=0 |
| 逐表行数 | source == imported == target == 夹具常量（`atom_store_fts_state` 为 3 行：夹具 2 行 + 本用例追加的 `fts_format` 标记行） |
| **逐格保真** | 源/目标逐行逐列比对，差异集合 **恰等于** 报告 `transformations` 登记项（无未登记差异） |
| 改写登记 | 恰好 1 条 `value_rewrite`：`atom_store_fts_state.value`，`raw` → `tokenized` |
| 关系完整性 | precheck == postcheck（逐关系相等），合计 10 条悬空；另用 sqlite3 直连新库独立复算，与夹具 `EXPECTED_DANGLING` 完全相等 |
| FTS 重建 | `memory_atoms_fts` 7/7、`livingmemory_graph_entries_fts` 5/5，`consistent=True` |
| 源库只读 | 迁移前后源库文件**字节一致** |
| `--resume` 幂等 | 同一目标库第二次运行：documents 侧 migrated=0 / skipped=13（含 2 条 superseded，修复前会被重复导入），运行时表 imported=0 / skipped=57 / failed=0，行数不变，退出码 0 |

**主架构师端到端脚本**：`scripts/verify_standalone_m15.py`（M1 批次的 `verify_standalone_m1.py` 同款结构与输出格式），实测 **total=61 passed=61 failed=0，exit 0**，六段分别覆盖：生产 CLI 迁移 + 源库字节一致 → 13 张表行数 → 逐格保真（差异集合恰等于登记的 `transformations`）→ 关系完整性（报告口径 + sqlite3 直连新库独立复算）→ 两个 FTS 索引行数 → `--resume` 幂等。

### 3.3 上游插件回归（CI 布局，与 M1 基线同命令）

| 命令 | 结果 |
| --- | --- |
| `coverage run -m pytest -q -p no:cacheprovider` | **1 failed / 1762 passed / 2 deselected**（114.19s） |
| 唯一失败项 | `tests/test_dashboard_assets.py::test_dashboard_build_outputs_are_current`（Node 24 资产构建，本机未验证，与 M1 基线同一项） |
| `coverage report` | TOTAL 19582 stmts / 2738 miss / **86%** |
| `coverage report --fail-under=84` | **exit 0**（门禁通过，零退化） |

上游 CI 布局的 `pytest.ini` 为 `testpaths = tests`，故本仓库新增的 `livingmemory/` 与 `tests_new/` 不被上游测试收集；`.coveragerc` 的 `omit`（已获批的唯一上游改动）保持与 M1 基线一致，coverage 口径可比。

**同步说明**：本次回归前已把 CI 布局内的独立服务副本（`livingmemory/` / `tests_new/` / `docs/standalone/`）同步为当前主分支快照（原副本停留在 M1 批次：33 / 48 个文件 → 现 70 / 100）。同步前后复跑结果**逐项相同**，说明这些目录的存在与内容都不影响上游 job。

### 3.4 覆盖率

上游插件门禁 84%：实测 **86%**（exit 0）。独立服务侧覆盖率门槛暂设 80（W3 按授权设定），本批次未改动；是否与上游统一（84）待负责人决定（§10）。

## 4. 两个待裁决风险的结论

### 4.1 风险 A：「报告字段路径未知」—— 撤销（经核查不成立）

W3-ext 的真库对账用例**不读**迁移报告的 JSON 视图：它是**库级口径**——自己用 `table_row_count` / `table_content_sha256` / `dangling_counts` 直接比对源库与目标库（`tests_new/parity/test_migration_reconciliation.py`）。W1 提供的四套报告视图（`runtime_tables.tables[]` / `row_counts` / `table_checksums` / `relationship_integrity.dangling_counts`）与该口径**互不依赖**，因此不存在字段路径不匹配的问题，无需映射。**风险 A 撤销。**

（附带发现：W3-ext 口径覆盖 9 条关系，其中 `memory_profile_history.profile_id → memory_profiles.id` 在 **W1 的报告口径里缺失**——已由主架构师补入 `RELATION_SPECS`，见 §5.2。）

### 4.2 风险 B：`atom_store_fts_state.fts_format` 改写 —— 保留改写 + 显式登记 + 口径收窄

**事实**：上游 `storage/atom_store.py` 用 `atom_store_fts_state.fts_format` 记录 FTS 索引的**构建口径**（`raw` / `tokenized`），启动时若与当前口径不符就整表重建并写回标记。新库恒以 kernel 分词（jieba 词元 + CJK 二字组）重建 `memory_atoms_fts`，故目标口径恒为 `tokenized`。

**裁决**：保留改写，但把它变成**显式、可机检的登记项**：

1. 迁移工具新增 `Transformation` 结构，把每一处刻意改写登记进报告 `runtime_tables.transformations`（字段：table / kind / column / rows / samples / before / after / reason）；
2. `import_legacy_rows` 保持**纯搬运**语义（普通 INSERT、不改值），改写只发生在迁移工具层 `runtime_importer.py`——**「目标 != 源」永远有对应登记项**，不允许出现无法解释的校验和不一致；
3. 验收口径据此**收窄一处**：12 张数据表逐字相等 + `atom_store_fts_state` 除 `fts_format` 一键外逐字相等（该键 `raw` → `tokenized`）。逐字保留上游标记会让状态与事实不符，并在首次打开时触发一次无谓的全量重建；
4. 该收窄已在 **ADR-023 A4** 与 **ports-contract §11 A4** 以**追加式**记录（旧依据保留，未静默覆盖），并在本报告 §10 标出请负责人知悉。

**为什么不能两全**：`fts_format` 描述的是「本库索引是用什么口径建的」，与「上游当时用什么口径建的」在两库口径不同时**不可能同时成立**。本裁决选「与事实一致」，并把差异**逐条登记**而非藏在校验和里。

**影响面**：合成夹具的 `atom_store_fts_state` 只有 `memory_atoms_fts_state_version` 与 `last_rebuild_at` 两行，**没有** `fts_format` 行，故 W3-ext 既有用例不受影响；真实上游库必有该行，改写路径由本批次新增的端到端用例覆盖。

## 5. 集成中发现并修复的产品缺陷

### 5.1 迁移校验的状态过滤缺陷（产品侧，真实缺陷）

**现象**：对含 superseded / archived 行的老库执行迁移，导入本身**完全成功**（13/13 行、0 失败），但工具随后自报 `checksum match: False`，退出码 1（`validation-failed`）——**工具把自己的正确迁移判为失败**。

**根因**：`livingmemory/migrations/verify.py` 的目标端读取用默认查询 `store.iterate(None)`；而 `DocumentQuery.statuses` 的默认值是 `("active",)`，真实 `SQLiteDocumentStore` 据此过滤。于是已成功迁移的 superseded 行被判「目标缺失」，`matched < source_rows` → `checksum_match=False`。

**修复**：校验读取覆盖全部四种状态（`ALL_STATUSES = active/archived/superseded/deleted`）。**记忆读取语义未改动**——默认查询仍只返回 active，改动只在迁移校验路径。

**为什么一整个批次没被发现**：迁移测试假实现 `tests_new/migration/fakes.py` 的 `iterate` / `list` **完全忽略状态过滤**（返回全部行），与真实存储行为不一致，因此既有 `test_verify_staging.py`、`test_cli.py` 永远看不到该缺陷；而 M1 批次的端到端脚本 `verify_standalone_m1.py` **没有传 `--validate`**，从未触发过校验门禁。

**旁证**：M1 报告 §1.3 第 4 条修过**同一类缺陷**的**测试侧**版本（parity 对账用 `store.list()` 默认只列 active），但**生产侧**同款缺陷被假实现掩盖，未被发现。本次修复后，生产侧与测试侧口径一致。

### 5.2 resume 快照的状态过滤缺陷（同源第二实例）

**现象**：`--resume` 重跑时文档侧报 `migrated=2 / skipped=11`——夹具里恰好有 2 条 superseded 文档，它们被当成新行**重复导入**而非跳过，其 `superseded_by` 链路引用也因此没有被重映射。

**根因**：`DocumentsImporter._preload_existing()`（resume 的已存在快照）同样用 `store.iterate(None)` 默认查询，只看到 active 行。该函数的 docstring 明确写着快照的存在就是为了「让续跑仍能重映射 supersede 链与 M1.5 运行时表的文档引用」——状态过滤恰好抵消了它自己的用途。

**修复**：快照读取覆盖全部四种状态（`documents_importer.ALL_STATUSES`，与 `verify.py` 共用同一常量）。修复后 resume 重跑为 documents `migrated=0 / skipped=13`，链路与校验和均正确。

**影响范围**：修复前 resume 的**最终状态**仍然正确（upsert 按 doc_id 幂等，不产生重复行、不损坏数据），缺陷在于计数语义错误与链路未重映射；但它会掩盖「续跑是否真的什么都没动」这一判断依据，故仍按缺陷修复并补回归用例。

### 5.3 关系清单补齐

`memory_profile_history.profile_id → memory_profiles.id` 此前只在夹具口径内，迁移报告口径缺失 → 已补入 `RELATION_SPECS`，报告的 precheck/postcheck 现在覆盖 ADR-023 冻结 7 条 + 该条 + 4 条文档引用关系，共 12 条。

## 6. 覆盖缺口与补齐

| 缺口 | 说明 | 补齐方式 |
| --- | --- | --- |
| 生产路径无验收用例 | M1.5 既有用例只驱动冻结端口方法（逐字插入），**未驱动生产 `RuntimeTableImporter`**：文档 id 重映射、格式标记改写、FTS 重建、关系计数全部未被验收覆盖 | 新增 `tests_new/migration/test_production_migration_e2e.py`：走 CLI 的全表迁移（逐格比对 + 关系计数 + FTS 行数 + 源库只读）+ 真实存储上的 reconcile 状态回归 |
| 迁移校验的读取范围 | 校验复用默认查询 → 见 §5.1 | 修复 + 新增回归用例 |
| 改写不可解释 | 「目标 != 源」只能靠校验和解读 | `transformations` 登记 + 逐格差异断言「差异集合恰等于登记项」 |

## 7. 未完成 / 未验证事项

1. **Recall@5 宏平均 ≥95% 的真实对拍仍未执行**：缺 legacy 召回驱动与 `livingmemory.core`，属 W2 范围；`-m eval` 的 3 passed 是 harness/栈级守门，**不是真实语义质量**。
2. **3.12 侧完全未实跑**：本机只有 3.14.2；CI 的 3.14 矩阵腿依赖可安装性亦未实测。
3. **Node 24 资产构建本机未验证**：上游唯一失败项仍是 `test_dashboard_build_outputs_are_current`（与 M1 基线同一项，未退化也未修复）。
4. **`--resume` 的唯一键冲突跳过分支未在真实冲突样本上验证**：端到端幂等已实测（documents migrated=0/skipped=13，运行时表 imported=0/skipped=57），但合成夹具不含唯一键冲突样本，该分支目前只有 W1 单测覆盖。
5. **真实上游老库（非合成夹具）未实测迁移**：W1 与本批次的全部迁移证据均来自合成夹具。
6. **`livingmemory/kernel/` 缺 `__init__.py`**：namespace package 可用，打包前需补。
7. **独立覆盖率门槛 80 与上游 84 未统一**：待负责人决定（§10）。
8. **wt-w3-testing 残留文件未清理**：`*.body` 编辑残留与 `.coverage-w3*`，删除被本机安全策略拦截，需用 `mavis-trash` 或由用户处理。

## 8. 文档变更（全部追加式，旧依据保留）

| 文件 | 变更 |
| --- | --- |
| `docs/standalone/architecture-decisions.md` | ADR-023 追加「契约澄清 A4」五条（验收口径收窄 / 改写只许在迁移工具层 / 校验须读全部状态 / 关系清单补齐 / 生产路径须有用例） |
| `docs/standalone/ports-contract.md` | §11 追加「A4 澄清」四条（纯搬运语义 / 状态表标记由目标库决定 / 对账读取范围 / 冻结的关系对账清单） |
| `tests_new/README.md` | 追加「M1.5 批次状态更正」小节；3 个 M1.5 skip 条件标记为**已生效（不再 skip）**；目录表补 `migration/` 包 |\n| `docs/standalone/implementation-roadmap.md` | 追加「M1.5 批次完成状态」小节，逐条给出上表 6 条验收条件的实际判定 |\n| `scripts/verify_standalone_m15.py` | 新增：M1.5 批次端到端集成验证脚本（61/61 PASS） |\n| 本报告 | M1.5 批次统一证据 |

## 9. 子代理与模型记录

| 子任务 | 模型 | 产物 |
| --- | --- | --- |
| W1-migrate-ext（全表搬运实现） | `custom_provider:nvidia/minimaxai/minimax-m3.1-flash` | 提交 3f361b7；worktree 自测 214 passed / 2 skipped / 3 deselected（主分支复跑后并入） |
| W3-ext（夹具 + 契约层） | `custom_provider:nvidia/minimaxai/minimax-m3.1-flash` | 提交 2d7dafc、2bfd484 |
| M1.5 端到端验证脚本 | `custom_provider:nvidia/z-ai/glm-5.3-flash` | **未产出**：该子代理运行约 15 分钟无任何输出、无文件落盘（上游模型疑似挂起），已由主架构师停掉并自行编写 `scripts/verify_standalone_m15.py`（61/61 PASS） |

主架构师（MCode）承担：合并与冲突裁决、校验缺陷修复、改写登记、生产路径端到端用例、ADR/契约追加、本报告。
## 10. 给负责人的决策请求

M1.5 批次已完成并具备 W2 启动条件，但有 3 项需要负责人表态（本批次**未推送任何提交**，远程 `standalone/mcp-service` 仍停在 M0.1 的 `0edea50`）：

### 10.1【知悉】验收口径收窄一处（风险 B 裁决的结果）

`atom_store_fts_state.fts_format` 迁移时按目标库口径改写为 `tokenized`，是本批次**唯一允许的语义改写**。因此 ADR-023 的「内容 sha256 一致」验收口径由「13 张表全部逐字相等」收窄为「**12 张数据表逐字相等 + 1 张状态表除 `fts_format` 一键外逐字相等**」。

该改写已**逐条登记**在迁移报告的 `transformations`（表 / 列 / 行数 / 前值 / 后值 / 原因），并由端到端断言「源/目标的差异集合恰等于登记项」保证不存在未登记差异。若负责人要求改为逐字迁入，需要另定方案（逐字迁入会让标记与新库事实不符，代价是 W2 落地后首次打开触发一次无谓的 FTS 全量重建），请明示。

### 10.2【决策】独立服务的覆盖率门槛是否与上游统一为 84

现状：上游插件门禁 **84%**（实测 86%，通过）；独立服务侧暂按 **80** 执行（W3 按授权设定），本批次未改动。两者是否统一需要负责人决定（涉及 CI workflow 与 `.coveragerc` 口径）。

> **负责人 2026-12-19 决策：维持 80，不统一到 84；统一与否推迟到 W2 完成后评估。** 已登记为 **ADR-024**，并同步更新 `tests_new/coveragerc-standalone.ini` 注释、`.github/workflows/standalone.yml` 注释与 `tests_new/README.md` 存证行。
>
> 决策依据（本轮补充实测，按 CI 同款命令 `coverage run --rcfile=tests_new/coveragerc-standalone.ini -m pytest -q -c tests_new/pytest.ini tests_new`）：独立服务覆盖率 **81%**（4308 语句 / 679 未覆盖 / 196 分支部分覆盖），距 80 门禁仅 **1 个百分点**。拉低的主因是 `livingmemory/kernel/text_processor.py` 仅 **54%**（内核尚未接线，属 W2 范围）与 `livingmemory/ports/selftest.py` 记 **0%**（CLI 自检入口，由 CI 单独执行，不在 pytest 覆盖内）。此时改用 84 会直接红灯，且无法区分「新增代码未覆盖」与「门禁口径变化」。

### 10.3【决策】W2 引擎解耦是否现在启动

按 ADR-023 决策 3，M1.5 通过即启动 W2。当前状态：M1.5 的 10 条完成条件中 9 条 ✅、1 条 ⚠️（`--resume` 的唯一键冲突跳过分支未在真实冲突样本上验证，其余幂等语义已实测）。**建议：等负责人审查本报告后再启动 W2**，以便把 §10.1 的口径确认一并纳入 W2 的起点。

### 10.4【知悉】推送

按既定约束，**M1 及之后的所有提交一律不推送**，等负责人审查后再决定。本批次所有提交（`3f361b7` / `75a8893` / `f09ad68` / `bcb4320` / `0f6be4f` / `3514b0a`）均只在本地分支 `standalone/mcp-service`，远程仍为 `0edea50`。

