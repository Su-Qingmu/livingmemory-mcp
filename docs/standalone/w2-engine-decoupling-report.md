# W2a 交付报告：引擎解耦（BM25 路 + 写侧 + 读侧 + 装配）

> 批次：W2a（W2 的第一子批）｜日期：2026-12-23｜主架构师：MCode
> 上游参考：`reference/astrbot_plugin_livingmemory`（只读，copy-on-extract）
> 决策依据：ADR-025｜契约扩展：ports-contract.md §12（A5）

## 0. 结论

- **启动决策**：M1/M1.5 门禁全绿后，主架构师按负责人授权「根据现状自主评估」裁定 **W2 启动**，并按 ADR-025 切分为 W2a / W2b / W2c。本批只交付 **W2a**；W2b（W2c）**未启动**。
- **不向原仓库提交任何 PR**：全程只在 `livingmemory-mcp` 本地分支工作，上游保持只读；远程 `origin/standalone/mcp-service` 仍停在 M0.1 的 `0edea50`，**未推送**。
- **补齐的 M1 缺口**：M1 完成判据第 2 条「BM25-only 写入→检索闭环可跑通，health 标记 vector=disabled」此前**无引擎层、无法验收**；本批交付后已可验收（实测通过）。
- **实测结果**：主分支 `tests_new` **277 passed / 2 skipped / 3 deselected**（+45 项新测试）；W2 门禁脚本 **19/19 PASS**；M1 脚本 **27/27 PASS**；M1.5 脚本 **61/61 PASS**；独立服务覆盖率 **82%**（≥ ADR-024 的 80 门槛，`coverage report` exit 0）。

## 1. 为什么现在是启动 W2 的时点（自主评估依据）

| 维度 | 现状 | 判断 |
| --- | --- | --- |
| M1/M1.5 验收 | 232 passed、M1 27/27、M1.5 61/61、上游 1762 passed / 86% 零退化 | 门禁全绿，无未决阻断 |
| 契约完备性 | 八端口 + DTO + 错误分类 + selftest 已冻结（ADR-022/A1/A2-A4） | 引擎有稳定落点，无需再定契约 |
| 存储/向量底座 | documents + FTS 同事务、代际元数据、全表迁移与关系对账已完成 | 引擎不必自己碰 SQLite |
| 宿主耦合面 | 已量化：约 60 个文件只差一行 logger；真正阻力集中在 C/D 级模块 | 可控：只搬 A/B 级 |
| 残余风险 | Recall@5 真实对拍、3.12 实跑、Node 资产构建仍**未验证** | 其中前两项**只能靠 W2 推进**，推迟不消除 |
| 结论 | — | **启动 W2**；若继续空转，唯一能闭环的 M1 判据将长期悬空 |

## 2. 交付清单

### 2.1 新增引擎层（`livingmemory/engine/**`）

| 文件 | 行数级 | 职责 | 上游来源 |
| --- | --- | --- | --- |
| `engine/retrieval/bm25_retriever.py` | 中 | 文档路 BM25 检索（分词 + CJK 二元组 + FTS 匹配 + 分数归一化） | `core/retrieval/bm25_retriever.py` |
| `engine/retrieval/rrf_fusion.py` | 中 | RRF 排名融合 + 归一化分数融合（0.5/0.25） | `core/retrieval/rrf_fusion.py` |
| `engine/retrieval/hybrid_retriever.py` | 大 | 路线隔离 + 融合 + 相关性加权 + MMR 去重 | `core/retrieval/hybrid_retriever.py` + `route_execution.py` + `recall_diagnostics.py` |
| `engine/retrieval/vector_retriever.py` | 小 | 向量路（`VectorIndex` 端口适配器） | `core/retrieval/vector_retriever.py`（接缝重写） |
| `engine/write.py` | 大 | WritePort 实现（write/update/supersede/archive/forget） | `core/managers/memory_engine_crud.py` |
| `engine/search.py` | 大 | SearchPort + RecallPort 实现（search/get/list/stats/recall/recent） | `core/managers/memory_engine_queries.py` |
| `engine/service.py` | 中 | 装配与生命周期（initialize/close/health） | 新增（对应 `plugin_initializer*` 的独立服务等价物） |
| `logging.py` | 小 | 宿主 logger 垫片（标准库 logging） | 替换 `from astrbot.api import logger` |

### 2.2 契约与存储

- `livingmemory/ports/types.py`：`DocumentQuery` 新增 `session_ids` / `persona_id` / `origins` / `before`（A5）。
- `livingmemory/storage/document_store.py`：`_build_filters` 支持上述四个过滤字段（SQL 全部留在存储层）。
- `docs/standalone/architecture-decisions.md`：追加 ADR-025。
- `docs/standalone/ports-contract.md`：追加 §12（A5）。

### 2.3 测试与门禁

- `tests_new/engine/**`：45 项（闭环 6 + 写侧 7 + 读侧 8 + 算法 11 + 分支 13）。
- `scripts/verify_standalone_w2.py`：19 项门禁（结构 3 + 行为 9 + 算法对拍 7）。

## 3. 上游搬运对照：改了什么、没改什么

### 3.1 只换宿主接缝（算法与参数一律未动）

| 上游 | 独立服务 | 影响 |
| --- | --- | --- |
| `from astrbot.api import logger` | `livingmemory.logging.logger` | 无（仅日志出口） |
| `aiosqlite` / `open_connection`（BM25 自建连接） | 冻结的 `DocumentStore` 端口 | 无（同一 SQL 语义下沉到存储层；单写连接与 WAL 策略由存储层统一） |
| BM25 `add_document/update_document/delete_document` 直写 FTS 表 | 存储层在文档写事务内同步 FTS 行 | 无（上游本就要求 BM25 与文档一致；现在由存储层保证） |
| 宿主 FAISS（`FaissVecDB`） | 冻结的 `VectorIndex` 端口 | 无（provider 未配置时 `enabled=false`，走 BM25 降级） |

### 3.2 算法与参数（逐项对拍，见 `scripts/verify_standalone_w2.py`）

| 项 | 上游值 | 本批实测 | 结论 |
| --- | --- | --- | --- |
| BM25 分数归一化 | `(max-score)/(max-min)`，最佳命中 = 1.0 | 一致（门禁断言 1.0） | 一致 |
| 过滤先于 LIMIT | 上游注释明确要求 | 本端口由 `DocumentQuery` 下推到 SQL | 一致 |
| 单字汉查询前缀 | `fts_query += "*"` | 一致 | 一致 |
| RRF k | 60 | 一致（门禁对拍 1/(60+rank+1)） | 一致 |
| 融合模式 | 默认 `score` | 一致 | 一致 |
| 分数融合权重 / 共识加成 | 0.5 / 0.25 | 一致（门禁对拍 0.625 等值） | 一致 |
| 相关性加权 alpha/beta/gamma | 0.5 / 0.25 / 0.25 | 一致 | 一致 |
| 时间衰减 | `decay_rate=0.01`，参考时间 `max(create_time, last_access_time)` | 一致（门禁对拍 10 天场景） | 一致 |
| MMR lambda / 候选倍数 | 0.7 / 3 | 一致 | 一致 |

### 3.3 刻意的偏离（均已在代码文档中登记）

1. **scope 映射**：上游 `session_id`（unified_msg_origin）→ 独立服务 `space_id`；`adapter_id` 维度在独立服务不存在（上游无适配器上下文时本就不过滤）；上游 `visibility` 由 space 隔离 + grant 表达；上游 `origin` 过滤路径（公开共享池）**本批未实现**，列入 W2c。
2. **去重（0.92 阈值）依赖向量**：上游在无向量时同样跳过（`find_similar_memory` 返回 None）→ 无 provider 时不产生 duplicate/merged，与上游降级分支一致。
3. **atoms / graph entries / source 记录未写**：上游对应 store 未接线时同样跳过；列入 W2b。
4. **向量路 scope 过滤在检索之后**（冻结端口无 scope 参数），候选不足时可能少于 k；列入 W2c。
5. **graph 路未接线**：显式请求抛 `CapabilityUnavailableError`，不静默返回空集。

## 4. 授权边界（本批实测）

- 写入：`ctx.resolve_write_space` → 无写授权抛 `PermissionDeniedError`（实测 1 例）。
- 读取：`ctx.resolve_read_spaces` → 不可读空间在 SQL 层过滤（实测：另一个空间的记忆对只读 agent **不可见**）。
- 无可读空间：`PermissionDeniedError`（实测 1 例）。
- `get()` 对不可见记忆抛 `NotFoundError`（不泄露存在性）。

## 5. 验收证据（实测数字）

| 项 | 命令 | 结果 |
| --- | --- | --- |
| 主分支全量 | `pytest -c tests_new/pytest.ini tests_new` | **277 passed / 2 skipped / 3 deselected**（69.32s，零失败） |
| 引擎子集 | `pytest ... tests_new/engine` | **45 passed** |
| W2 门禁 | `python scripts/verify_standalone_w2.py` | **19/19 PASS**，exit 0 |
| M1 端到端 | `python scripts/verify_standalone_m1.py` | **27/27 PASS**，exit 0 |
| M1.5 端到端 | `python scripts/verify_standalone_m15.py` | **61/61 PASS**，exit 0 |
| 独立覆盖率 | `coverage run --rcfile=tests_new/coveragerc-standalone.ini ...` | **82%**（5201 语句 / 778 未覆盖），`--fail-under=80` **exit 0** |
| 端口自检 | `python -m livingmemory.ports.selftest` | OK |

两个 skip 均带触发条件：`test_recall_parity.py`（需 `LM_PARITY_LEGACY_DRIVER` + `livingmemory.core`，属 W2c）、`test_legacy_regression.py`（opt-in `LM_RUN_LEGACY_REGRESSION=1`）。

## 6. 集成中发现并修复的缺陷（3 处产品缺陷 + 1 处门禁问题）

| # | 位置 | 现象 | 根因 | 处置 |
| --- | --- | --- | --- | --- |
| 1 | `engine/search.py` 路由判定 | 所有召回路径抛 `TypeError: unsupported operand type(s) for &: 'tuple' and 'set'` | `routes & _QUERY_ROUTES` 混用 tuple 与 set | 改为 `set(routes) & _QUERY_ROUTES`（测试当场抓到） |
| 2 | `engine/search.py` `get()` | `MemoryDetail.__init__()` 参数不匹配（多传 `persona_id/session_id`、漏传必填 `status`） | 读契约时漏看必填字段 | 补 `status/superseded_at`，人设与会话下沉到 metadata |
| 3 | `engine/retrieval/vector_retriever.py` `rebuild()` | 向量索引禁用态下仍可触发重建 | 只判 `vector_index is None`，未判 `enabled` | 改为 `if not self.enabled: raise CapabilityUnavailableError`（符合契约「直接对禁用 VectorIndex 调 rebuild 抛 CapabilityUnavailableError」） |
| 4 | 独立服务覆盖率 | 新引擎代码使覆盖率跌到 **78%**，低于 ADR-024 的 80 门槛 → CI 会红 | 新增代码分支未覆盖 | **补 24 项分支测试**（算法/过滤/写侧/向量路），覆盖率回到 **82%**。**未下调门槛** |

另有 4 处**测试侧**断言口径错误（RRF 共识加成算式、时间范围过滤列、`reindex` 语义、`MemoryWrite` 构造），已修正；不计入产品缺陷。

## 7. 未验证事项（不得写成已完成）

1. **Recall@5 宏平均 ≥95% 真实对拍未执行**：需要真实老库 + 上游同源驱动（`LM_PARITY_LEGACY_DRIVER`），属 W2c。本批只做了算法数值对拍（门禁 7 项）。
2. **Python 3.12 侧完全未实跑**：本机仅 3.14.2；ADR-021 的 CI 双版本矩阵尚未接入真实 CI。
3. **Node 24 资产构建未验证**：上游唯一失败项 `test_dashboard_assets.py` 与本批无关，但仍未在本机验证。
4. **真实上游老库（非合成夹具）未实测迁移**：M1.5 的结论建立在合成夹具上。
5. **向量路未在真实 embedding provider 下端到端验证**：本批只验证了「禁用降级」与「用替身注入的启用路径」。
6. **WAL 多连接并发压测未做**：W2 接入多连接读上线后需压测（沿用 M1 记录的风险）。

## 8. 缺口与后续批次

| 批次 | 内容 | 状态 |
| --- | --- | --- |
| **W2a（本批）** | 引擎底座 + BM25 路 + 写侧 + 读侧 + 装配 + 门禁 | **已交付** |
| W2b | atom / graph 存储移植 + 图谱路接线 + `WritePort` 完整原子集（atoms+graph+source） | 未启动 |
| W2c | 向量路完整接线（scope 前置过滤、真实 provider）+ Recall@5 真实对拍 + 上游同源驱动 | 未启动 |

## 9. 需负责人知悉

1. **决策请求（低风险）**：是否接受「W2 继续按 ADR-025 的三批推进」，下一步启动 **W2b**（atom/graph 存储移植与图谱路）——它会把 `WritePort` 的原子集补成上游的完整形态（documents + FTS + atoms + graph + source）。
2. **口径知悉**：本批 `WritePort` 的原子集暂为 **documents + FTS**（上游在对应 store 未接线时同样跳过 atoms/graph/source），不构成契约削弱，但与冻结契约文档的字面表述存在差异，已在 ADR-025 登记，W2b 后自动收敛。
3. **覆盖率**：ADR-024 的 80 门槛在 W2a 收尾时**被新代码打到 78%**，已通过补测试回到 82% 越过门槛；「是否统一到 84」仍按 ADR-024 推迟到 W2 完成后评估，届时按实测再定。
4. **远程状态**：远程仍是 M0.1 的 `0edea50`，本批 10 个提交**一律不推送**，等待负责人审查。

## 9.5 上游回归证据（零退化）

在 AstrBot CI 布局副本（`reference/AstrBot/data/plugins/astrbot_plugin_livingmemory`）中同步本批变更的 17 个文件后，按上游 CI 同款命令复跑：

| 项 | M1/M1.5 基线 | W2a 后实测 | 判定 |
| --- | --- | --- | --- |
| 上游测试 | 1 failed / 1762 passed / 2 deselected | **1 failed / 1762 passed / 2 deselected**（332.74s） | 逐项一致 |
| 唯一失败项 | `tests/test_dashboard_assets.py::test_dashboard_build_outputs_are_current` | **同一项**（Node 24 资产构建，与本批无关） | 非本批引入 |
| 插件覆盖率门禁 | `coverage report --fail-under=84` exit 0 | **exit 0** | 零退化 |
| `livingmemory/`、`tests_new/` 是否被上游收集 | 否（CI 布局 `pytest.ini` 的 `testpaths = tests`） | 否 | 收集面恒定 |

## 6.5 上游回归零退化的边界

上游插件代码**一个字节都没有改**（copy-on-extract：只复制、不移动/删除/修改上游 `storage/`、`core/`、`tests/`、`main.py`、`pytest.ini`、`.github/**`；唯一例外 `.coveragerc` 已获批保留并在 ADR-023 登记）。本批新增的 `livingmemory/engine/**` 位于移植分支的新增目录内，上游 CI 布局的 `pytest.ini` 不收集它，故上游测试面与覆盖率口径保持恒定。

## 10. 独立复审子代理的实况（如实登记）

本批按协作约定派了 1 个**只读**复审子代理（verifier）做上游算法对拍。派工时计划使用 `custom_provider:qiqi/gpt-6.2-sol`，但该键在当前模型目录**已不可用**（运行时直接拒绝派工：*"Model ... from task-model-override is unavailable in the current catalog"*），改用**继承模型**重派。

该子代理运行约 **30 分钟、零输出**，判定为上游挂起，已终止。**因此本批没有拿到独立第三方复审结论**，这一点如实登记，不得当作「已复审通过」。

替代的保真证据（本批实际做过的）：

1. **数值对拍（可复现）**：`scripts/verify_standalone_w2.py` 的 7 项算法断言把 BM25 归一化、RRF 排名融合（k=60）、分数融合（0.5 权重 + 0.25 共识加成）、混合加权（alpha/beta/gamma + decay_rate）、时间衰减参考时间（`max(create_time, last_access_time)`）逐条与上游公式比对，19/19 PASS。
2. **逐行等价抽检（人工核对）**：CJK 字符范围 —— 上游 `re.compile(r"[一-鿿]+")` 与本端口 `re.compile(r"[\u4e00-\u9fff]+")` 编译后 pattern **完全相同**、对同一中英混排样本命中一致；MMR 词袋与打分 —— 上游与本端口的 `_token_set`、`[a-z0-9]+` 词元正则、CJK 连续段切分、Jaccard 计算式、`mmr_lambda * final_score - (1 - mmr_lambda) * max_sim` **逐字符一致**。
3. **回归兜底**：上游 1762 项测试逐项一致（零退化），上游对检索与加权有大量既有断言。

**建议**：若负责人要求独立第三方复审结论，需在模型目录恢复后再派一轮；本批不据此宣称「已复审通过」。
