# W2c 交付报告：向量路完整接线 + Recall@5 同源对拍

> 批次：W2 引擎解耦的最后一段（ADR-025 划分 W2a / W2b / W2c），对应 Issue #3。
> 日期：2026-12-25 ｜ 决策记录：ADR-028（追加式，不覆盖 ADR-015 / 016 / 017 / 025 / 027）+ 契约修订 A8（ports-contract §15）。
> 本批改动在本分支提交，**不 push**（按本批指示）；上游文件零改动，不向原仓库提任何 PR/Issue。

---

## 1. 交付范围

| 项 | 内容 |
| --- | --- |
| 目标 | 向量路 scope 前置过滤、真实 Embedding Provider 接线、图谱向量半边、Recall@5 同源对拍（ADR-015 量化门槛） |
| 新增文件 | `livingmemory/engine/retrieval/graph_vector_retriever.py`（291 行，上游搬运）、`tests_new/parity/corpus.py`、`tests_new/parity/driver.py`、`tests_new/parity/test_corpus.py`、`tests_new/vector/test_w2c_vector_wiring.py`、本报告 |
| 修改文件 | 引擎 5（vector/hybrid/graph retriever、service、write）、端口 1（A8）、存储 2、vector 3（embedding 工厂、generations 文件代际存储、包导出）、契约测试 2、parity 测试 1、文档 2（ADR-028、契约 §15） |
| 新增测试 | 19 项（向量接线 15 + 语料夹具 3 + parity 真实驱动 1，替代原 placeholder skip） |
| 算法参数 | 不动：alpha/beta/gamma/delta = 0.55/0.2/0.15/0.1、decay_rate 0.01、去重阈值 0.92、RRF k=60 |

## 2. 向量路 scope 前置过滤

W2a 登记的偏差（检索后过滤、候选不足 k）已修正，与 BM25/Graph 同口径「过滤先于 LIMIT」：

- 端口 A8 新增 `list_document_ids(space_ids, persona_id, statuses)`，SQL 中收敛 in-scope id 集；
- `VectorRoute.search` 检索前取候选集，作为冻结 `VectorIndex.search_by_text(allowed_ids=...)` 选择器传入 FAISS；hybrid 路同步传入 statuses；
- 空 space 元组 = 无可读空间，短路返回空，绝不退化为无过滤检索；候选不足 k 返回实际条数；检索后 scope/persona/status 复核保留为纵深防御；
- 独立测试覆盖：他空间命中排前不挤占 in-scope 候选（后过滤回归形状）、候选不足 k、空 scope、persona 与 status 前置过滤、真实 FAISS 端到端 scope 隔离。

## 3. 真实 Embedding Provider 接线

- `OpenAICompatEmbedder`（M1 已有实现，OpenAI 兼容 `/embeddings` HTTP）完成接线：`provider_from_config` / `provider_from_env` 工厂，配置走构造参数 / `config` 的 `embedding_*` 键 / 环境变量 `LM_EMBEDDING_*`（`MemoryService.from_env`），不硬编码任何云服务；
- 半配置（给了 base_url 缺 key/model/dim 等）启动时 fail-fast，报错只列缺失键名、不回显值；未知 provider 类型直接报错；
- 无 provider 时 BM25-only + 图谱关键词路闭环可跑，health 报 `vector="disabled"`、`graph_vector="disabled"`、`degraded=true`（ADR-016）；
- mock HTTP 测试覆盖：请求 URL/鉴权头/payload、响应按 index 重排、401/403→AuthenticationError、429→RateLimitedError、5xx→TransientError、维度不符/畸形 payload→DataIntegrityError，且错误信息不含密钥。

## 4. 图谱向量半边

上游 `core/retrieval/graph_vector_retriever.py`（origin/master 实测 341 行，Issue 登记的 292 行已随上游增长）搬运至 `livingmemory/engine/retrieval/`：

- 聚合语义照搬：条目内容去重拼接、上限 4000 字、`graph_vector_granularity` / `graph_entry_count` 元数据、批量插入与按 id 删除形状；
- 写路径照上游 manager：每条记忆一个聚合向量，提交后索引，`vector_doc_id` 只写在第一条 graph entry 上（A8 `update_graph_entry_vector_doc_ids`）；索引失败不回滚已提交文档，`vector_doc_id` 保持 NULL 由关键词腿兜底；`forget` 连带删除图向量；
- 读路径 scope 前置：A8 `list_graph_vector_entries` 在 SQL 中按 space/persona 收敛带 `vector_doc_id` 的入口（非 active 源文档排除），候选 id 集传 `allowed_ids`；
- 接缝差异（ADR-028 逐条登记）：上游专用图 FAISS 库 → 第二个 `VectorIndex` 端口实例（独立 data_dir，代际元数据走 `FileGenerationStore` JSON 文件，避免与文档索引共用单 active 代际表互相退役，代际元数据 embedding_model/dimension/version/fingerprint/generation/created_at 齐备、切换原子，ADR-017）；向量文档 id 由调用方选 = `source_memory_id`，重索引原地替换；`update_metadata` 无对应物（元数据权威在 `graph_entries`），调用抛 `CapabilityUnavailableError`；无 provider 时 add 返回 None、search 返回空向量腿（上游降级分支）；
- 顺带修正：`WriteResult.graph_entries` 此前误填 entry id 列表，现为条数（int，符合冻结 DTO）。

## 5. Recall@5 同源对拍（ADR-015）

同源驱动（`tests_new/parity/driver.py`）：同一批程序化生成文档（400 篇，其中 200 篇为同词表干扰文档）与 200 条 query（中文 67 / 中英混排 67 / 指代 66，种子 20261225 固定、夹具可复现）同时跑新服务四路与上游旧路。旧路为上游 `core/retrieval/bm25_retriever.py` 在测试进程内驱动（同文档进上游形状 `documents` 表、经上游 `add_document` 建 FTS，仅 stub `astrbot.api.logger`）。`tests_new/parity/test_recall_parity.py` 的 placeholder skip 已被真实驱动替代转绿；剩余 skip 触发条件写在测试里（faiss 未装 / 上游 `core/` 缺失）。

| 路 | Recall@5 | Recall@1（非门禁参考） |
| --- | --- | --- |
| BM25（新） | 1.000 | 0.995 |
| Vector（新） | 1.000 | 0.950 |
| Graph（新） | 1.000 | 0.685 |
| Hybrid（新） | 1.000 | 0.980 |
| BM25（上游旧路） | 1.000 | 0.995 |
| **宏平均（新四路 RRF 融合口径，metrics.evaluate_parity）** | **1.000** | — |

- 门槛：宏平均 ≥ 0.95 且任一路不低于门槛 —— **达成**（四路与旧路均为 1.000，分路单独出数，未用融合分掩盖单路）；
- top-5 重叠率（旧路 vs 新融合）0.811，RRF 前后 top-5 变化 135/200 条；
- 分类别四路 Recall@5 均为 1.000（中文/中英混排/指代）；
- **口径如实登记**：合成语料、query 为目标文档区分性事实（人/地点/物品/动作）的改写模板、期望命中 = 源文档、embedding 为 hashing provider（离线确定性，dim=512）。量的是接线与排序回归，不是真实 embedding 模型的语义质量；指代 query 带区分性内容词，不量指代消解。真实模型/真实记忆的语义召回不在本批证据范围内；
- **差距定位（不调参）**：Graph 路 Recall@1 = 0.685，明显弱于其余路（0.95–0.995），Recall@5 不受影响。定位在图谱融合排序：关键词腿与向量腿 RRF 融合后再按 alpha/beta/gamma/delta 加权，top-1 经常被同地点/同物品的干扰记忆占位。本批按约束不调参，登记为后续观察项；若后续要动图谱排序语义，需另开 ADR。

## 6. 门禁实测（本地，Python 3.12.3 / faiss-cpu 1.16.1）

| 门禁 | 结果 |
| --- | --- |
| 独立测试 `tests_new` 全量 | **338 passed / 2 skipped / 3 deselected**（基线 319/3/3；2 个 skip 为上游回归 opt-in 与 AstrBot CI 布局缺失，均写明触发条件） |
| W2 门禁 `scripts/verify_standalone_w2.py` | **66/66** |
| 独立覆盖率（门槛 80，ADR-024） | **83%** |
| ruff（CI 口径：select F/W/E/ASYNC/C4/Q/I/UP、line-length 88、livingmemory first-party，改动文件集） | 新增文件 0 错误且 format 干净；改动文件集共 33 条，均为既有行 E501/ASYNC240/I001（基线同文件集 35 条，本批净减 2），未新增 |
| 上游文件零改动 | `core/ storage/ tests/ main.py pytest.ini requirements*.txt .github/` 相对 HEAD diff 为空 |
| Python 3.12 | 本机 venv 即 3.12.3，全量实跑通过；未用 3.13/3.14 专属特性 |

## 7. 未做 / 后续

- 真实 embedding 模型下的语义召回质量（需真实 provider 与真实语料，另行评测）；
- Graph 路 top-1 排序（见 §5 差距定位，动排序语义需另开 ADR）；
- 遗留图谱 `session_id` 命名空间问题（Issue #4，未在本批范围）；
- 图快照/WebUI、`replace_all_from`/`clear_all`（M4，与 Issue #3 划界一致）。
