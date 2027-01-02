# M1 第一批交付报告（主架构师统稿）

> 日期：2026-12-18｜主架构师：MCode｜分支：standalone/mcp-service（本地，未推送）
> 范围：M1 第一批（W1 Storage / W3 测试与回归）+ 独立 MCP Spike；**不含 W2 引擎解耦**
> 基线：上游 lxfight-s-Astrbot-Plugins/astrbot_plugin_livingmemory @ 8864655（v2.18.1）

## 0. 一句话结论

第一批 5 条工作流全部交付并合入主分支：**W1-core（Storage）/ W1-vector（FAISS）/ W1-migrate（迁移）/ W3（测试与 CI）/ MCP Spike**；主分支复跑 **188 passed / 2 skipped / 3 deselected**，主架构师端到端集成脚本 **27/27 PASS**，上游插件回归 **1762 passed / 1 failed（仅 Node 资产用例）/ 覆盖率 86%（门禁 84 通过）**；集成过程中发现并修复 **1 处产品缺陷（向量游标校验）+ 3 处测试侧适配错误**；**W2 具备启动条件**，但按指令**本轮到此停止，等待审查**。

## 1. 集成结果

### 1.1 合并轨迹（主分支 standalone/mcp-service）

| 提交 | 内容 | 来源 |
| --- | --- | --- |
| 0edea50 | M0.1 文档基线（8 份文档 + 3 份基线日志） | 主架构师 |
| 06ceaaf | 端口冻结修订 A1（DocumentStore 增补 6 个向量代际方法） | 主架构师 |
| 1f575ed | W1-migrate：旧库只读迁移工具 | m1/w1-migrate |
| 007739b | W1-vector：独立 FAISS VectorIndex 适配器 | m1/w1-vector |
| 2011b23 | MCP SDK 2.3.0 集成预研（51/51 实测） | m1/mcp-spike |
| 86acd3e | W3：独立测试与回归层 + CI 矩阵 | m1/w3-testing |
| 5381b6f | W1-core：独立 SQLite DocumentStore 实现 | m1/w1-storage |
| ea1f820 | 集成修复 + 端到端验证脚本 | 主架构师 |

分支合并点：10fec6f / 3657645 / b58f0f8 / 92f005d。

### 1.2 端到端集成（真实组件，非 mock）

验证器：scripts/verify_standalone_m1.py（主架构师独占），使用**真实** SQLiteDocumentStore + **真实** FaissVectorIndex + **真实** FAISS 1.16.1（cp314 win_amd64）。

| 段 | 内容 | 结果 |
| --- | --- | --- |
| part 1 | 老库（老 schema documents + metadata JSON）→ 独立库；**源库只读** | 源库迁移前后**字节一致**；3/3 行导入；importance / session_id 提升为物理列；tx_from=created_at、tx_to=superseded_at 推断正确；supersede 链重映射到新 rowid；FTS 重建 3 行 |
| part 2 | 真实 DocumentStore 生命周期 / 事务 / FTS | migrate()→v1；写入→search_fts 命中中文 bigram；rebuild_fts(resume=False) 全量重建；**事务异常回滚并原样上抛**，回滚后行不存在；health() = WAL / schema=1 |
| part 3 | 真实 FAISS + BM25-only 降级 | provider 存在 → enabled / dimension=32；rebuild 处理 2 条；代际元数据 generation=1；search_by_text 命中 2 条；无 provider → **enabled=False、add_texts 返回 0（BM25-only）** |

结果：**total=27 passed=27 failed=0，exit 0**。

### 1.3 集成中修复的问题（跨组件契约缝，单测无法发现）

| # | 位置 | 现象 | 根因 | 处理 |
| --- | --- | --- | --- | --- |
| 1 | livingmemory/storage/document_store.py | 真实 FAISS rebuild 失败：InvalidRequestError: last_memory_id must be a positive integer or None | W1-vector 用 last_memory_id=0 表示「尚未处理任何行」（游标语义，ADR-017），W1-core 按文档 id 校验要求 >0 | 游标语义归一：storage 改为接受 >=0（游标非文档 id），依据写入代码注释与本报告 |
| 2 | tests_new/integration/test_end_to_end.py | 适配器发现失败：no class matching store implements the frozen DocumentStore protocol | 发现逻辑要求类直接定义在包 __init__，而真实实现在子模块并被再导出 | 放宽为「包或其子模块内定义」，仍要求结构化满足冻结 Protocol 成员 |
| 3 | tests_new/integration/test_end_to_end.py | 向量 e2e 失败：CapabilityUnavailableError: vector index disabled | 冻结契约规定 provider 缺失即 BM25-only（enabled=False），而 e2e 想用注入的 embed 回调直接重建 | 测试改为按契约**注入确定性 provider**（HashingEmbedder(dim=8)），查询向量同源；BM25-only 用例仍保持无 provider |
| 4 | tests_new/parity/test_migration_reconciliation.py | 对账报 missing_doc_ids=(doc-004, doc-010)、is_clean() False | 对账用 store.list() 默认只列 status=active，把**已成功导入**的 superseded 行误判为缺失 | 对账改用 DocumentQuery(statuses=(active, archived, superseded, deleted)) |

结论：4 个问题全部是**契约理解偏差**，不是算法缺陷；#1 是产品侧真实缺陷（会让真实向量重建不可用），#2–#4 是测试侧适配错误。均未改动任何记忆算法、参数或默认行为。

## 2. 测试结果

### 2.1 独立服务测试（主分支）

| 命令 | 结果 |
| --- | --- |
| pytest -c tests_new/pytest.ini tests_new | **188 passed / 2 skipped / 3 deselected**（24.43s） |
| pytest -m eval -c tests_new/pytest.ini tests_new | 3 passed / 190 deselected |
| python -m livingmemory.ports.selftest | OK（8 端口 / DTO frozen+slots / 错误分类一致 / 鉴权 helper 生效） |
| python scripts/verify_standalone_m1.py | **27/27 PASS**，exit 0 |

2 个 skip 与触发条件：tests_new/parity/test_recall_parity.py（需 legacy 召回驱动 + livingmemory.core 双到位，属 W2 之后范围）。3 个 deselected 为 eval 标记项（默认排除，单独跑已通过）。

### 2.2 上游插件回归（无退化证明）

把主分支内容同步进 AstrBot CI 布局（reference/AstrBot/data/plugins/astrbot_plugin_livingmemory；git status 仅显示 .coveragerc 修改 + 新增目录，**上游插件文件零改动**）后实测：

| 命令 | 实测结果 | 与 M0.1 基线对比 |
| --- | --- | --- |
| coverage run -m pytest -q | **1 failed / 1762 passed / 2 deselected**（183.01s） | 完全一致（唯一失败仍是 tests/test_dashboard_assets.py::test_dashboard_build_outputs_are_current，Node 资产用例，环境根因） |
| coverage report --fail-under=84 | **TOTAL 86%**，exit 0 | 一致（基线 86%，门禁 84 通过） |
| pytest --collect-only -q | **1763 collected + 2 deselected** | 一致（collect 1763 = 基线的 1762 passed + 1 failed） |

**收集面差异解释（负责人提出的「102 项」）**：实测**没有**多出 102 项。CI 布局中不存在 tests_new/，收集面不可能受新增目录影响；「102」这一数字在实测收集输出中没有对应物，本报告如实写明**无法为它找到实测来源**，不做推测性解释。

## 3. 接口一致性

### 3.1 冻结契约执行情况

| 项 | 状态 | 证据 |
| --- | --- | --- |
| 八端口签名 | ✅ 冻结未改 | livingmemory/ports/** 自 M0.1 起未再修改；selftest 校验签名/协程白名单/错误分类 |
| DocumentStore 24 个方法 | ✅ 全部实现 | W1-core：生命周期 3 + 事务 1 + 写 5 + 读 7 + FTS 2 + health 1 + 向量代际 6（SQL 全部收敛在 storage 包） |
| VectorIndex | ✅ 全部实现 | W1-vector：代际/断点/reconcile/BM25-only 降级；faiss 只在 livingmemory/vector/** |
| 事务工厂 | ✅ | transaction()：BEGIN IMMEDIATE + asyncio 槽位；嵌套/并发 → TransactionBoundaryError；异常回滚并原样上抛 |
| 错误分类（12 类） | ✅ | 全部映射到冻结 code/http_status；sqlite 异常翻译集中在 storage/errors.py |
| 导入边界 | ✅ | livingmemory/** 无 astrbot import；sqlite3/aiosqlite 仅在 storage/ 与 migrations/legacy_reader.py（只读）；faiss 仅在 vector/ |
| 存储实现唯一 | ✅ | 无第二套业务存储；代际元数据 SQL 统一走 DocumentStore 端口（vector → 端口，不反向） |
| 降级语义 | ✅ | 无 provider → enabled=False、add_texts 返回 0、召回走 BM25+图谱、health 显式 vector=disabled |

### 3.2 W1/W3/Spike 报告（8 段摘要）

**W1-core（Storage，英伟达 GLM-5.3-Flash）**

- Result：SQLiteDocumentStore + create_document_store 工厂落地，覆盖全部 24 个端口方法。
- Files：livingmemory/storage/{document_store.py(约1500行), __init__.py, connection.py, errors.py, logging.py, migrations_runner.py, schema.py}、livingmemory/kernel/text_processor.py、tests_new/storage/**（7 文件 / 67 测试）。
- Architecture：无 astrbot/faiss import（运行时实测 False）；依赖方向 storage → kernel → ports。
- Tests：tests_new/storage **67 passed in 4.30s**；selftest OK。
- Data Integrity：FTS 与文档同事务、无触发器、rowid=id；双时态不被普通 upsert 破坏；并发写串行化；迁移 checksum 每次启动复核（篡改 → DataIntegrityError）。
- Performance：全套件 4.30s；分词走 asyncio.to_thread；写临界区前置预处理；批量参数分块 500 以内。
- Assumptions：initialize 只开连接+pragma，建表归 migrate()；DocumentQuery.space_ids=() 视同 None；list 排序 created_at DESC, id DESC。
- Blockers：**WAL 第二连接 BUSY**（本机 aiosqlite + WAL 下 writer 未写过数据时第二连接加入即 BUSY，修复为设 WAL 后执行一次空 BEGIN IMMEDIATE; COMMIT）——属环境经验性修复，已并入 connection.py 审查重点；livingmemory/kernel/ 缺 __init__.py（namespace package 可用，打包时需补）。

**W1-vector（FAISS）**

- Result：独立 FAISS 适配器（代际 / 断点续跑 / reconcile / BM25-only）。
- Files：livingmemory/vector/{embedding.py, faiss_index.py, generations.py, checkpoint.py, __init__.py}、tests_new/vector/**（3 文件 / 28 测试）。
- Architecture：faiss 仅在 vector 包；代际元数据全部经 DocumentStore 六个端口方法。
- Tests：**28 passed in 0.71s**。
- Data Integrity：索引「临时文件 + os.replace」原子替换；rebuild 用 shadow generation + 每批 checkpoint，成功后原子切换，旧代际保留至 cleanup。
- Performance：IndexIDMap2(IndexFlatL2)；allowed_ids ≤8192 走 IDSelectorBatch，超出走窗口翻倍回退；FAISS 与 HTTP 调用均 asyncio.to_thread。
- Assumptions：相似度严格 1 - L2²/2 不截断；禁用态 remove 无操作、add_texts 返回 0。
- Blockers：真实 storage 集成验证待主架构师合并后执行（**已由本报告 §1.2 完成**）；3.12 未实跑。

**W1-migrate（迁移工具）**

- Result：老库 → 新库迁移（只读源库），dry-run / 逐行失败报告 / --resume 幂等续跑 / JSONL staging / 迁移后校验与行数对账。
- Files：livingmemory/migrations/{legacy_reader, documents_importer, verify, staging, cli}.py、scripts/migrate_legacy_db.py、tests_new/migration/**（28 测试）。
- Architecture：源库 file:...?mode=ro + PRAGMA query_only=ON；目标库只经 DocumentStore 端口写入。
- Tests：**28 passed in 0.35s**；scripts 入口 dry-run / 完整迁移 / validate / resume 均 exit 0。
- Data Integrity：迁移前后源库 sha256 逐字节一致，无 -wal/-shm 残留；对账按 doc_id 归齐后逐行 equals 才判 checksum_match，缺行单独列出。
- Performance：流式逐行读取/导入 + JSONL staging，不整库入内存；未做生产规模基准。
- Assumptions：老 documents 结构为 id/text/metadata/doc_id/created_at/updated_at；老 superseded_by 视为旧 rowid。
- Blockers：其余表本批只做结构+行数对账并标注未迁移（待架构决策）；生产规模耗时/锁竞争未基准。

**W3（测试与回归，英伟达 GLM-5.3-Flash）**

- Result：契约/集成/对拍/回归/eval/夹具六层 + tests_new/pytest.ini + tests_new/coveragerc-standalone.ini + .github/workflows/standalone.yml（3.12/3.14 矩阵 + Node 24 资产构建）。
- Architecture：上游 tests/**、根 pytest.ini、.coveragerc、livingmemory/** 零改动；未删弱任何既有测试；所有 skip 显式带触发条件。
- Tests：worktree 56 passed / 4 skipped / 3 deselected，eval 3 passed，livingmemory/** 覆盖率 **83%**（临时门槛 80，最终 84 由主架构师确认）。
- Data Integrity：CI 布局 collect 1763 + 2 deselected 与基线一致；基线复现 1 failed（仅 Node 资产）/ 1762 passed / 2 deselected。
- Performance：主套件 7.81s；eval 0.15s；插桩 65.18s；CI timeout 20 分钟余量充足。
- Assumptions：integration 适配器按「db 路径首参」构造（已由主架构师扩展为多签名回退）；对拍 legacy 驱动接口 recall(query, k=5)；老库夹具按 staging 形状建模。
- Blockers：CI 3.14 腿的依赖可安装性未实测（回退仅 3.12 亦可）；上游基线数字随上游更新会漂移，需更新常量并注明新基线来源。

**MCP Spike（独立预研）**

- Result：**51/51 项实测通过**（spikes/mcp_sdk_v2/verify.py 可复现，主分支复跑 exit 0）。
- 关键结论：① SDK 2.3.0 **原生支持协议 2026-07-28**（MODERN_PROTOCOL_VERSIONS=("2026-07-28",)，FastMCP 已移除 → MCPServer），同时保留 legacy 握手；② streamable_http_app 默认 stateful + SSE，**M3 必须显式 stateless_http=True**（ADR-002）；③ **Origin/Host 校验内置**（TransportSecuritySettings：恶意 Origin → 403、非法 Host → 421），无需自写；④ Bearer 认证用自写 ASGI 中间件（SDK 自带为 OAuth RS 形态，不适合本地静态 token）；⑤ 同端口统一 ASGI（REST + /mcp）与双端口两种共存方式**均实测通过**；⑥ stdio 用 SDK 薄代理（旧零依赖 bridge 保留作过渡，它会回显客户端版本号）。
- 未做：正式 MCP Server、真实业务服务接入、并发压测、SSE 响应流模式、OAuth 路径。

## 4. 未解决问题

| # | 问题 | 影响 | 处置建议 |
| --- | --- | --- | --- |
| 1 | **WAL 第二连接 BUSY**（本机 aiosqlite + WAL，writer 未写过数据时第二连接加入即 BUSY，等 busy_timeout 无效） | 多连接读路径 | W1-core 已用「设 WAL 后执行一次空 BEGIN IMMEDIATE; COMMIT」绕过（经验性修复）；W2 多连接读上线后需压测确认 |
| 2 | livingmemory/kernel/ 缺 __init__.py（现按 namespace package 工作） | 打包/安装可能漏包 | W2 前由主架构师补齐 |
| 3 | 独立覆盖率门槛暂设 80（W3 按授权设定），原插件门禁仍 84 | 口径不一致 | 由主架构师决定是否统一为 84 |
| 4 | CI 3.14 矩阵腿的 requirements-dev.txt 钉版依赖可安装性未实测 | CI 可能红 | 本机 3.14 已验证 pytest 9.1.1 / pytest-asyncio 1.4.0 可用；若失败先回退仅 3.12 |
| 5 | 3.12 侧**完全未实跑**（本机只有 3.14.2） | 向下兼容只靠 ADR-021 的 CI 矩阵保证 | CI 双版本矩阵上线后验证；在此之前不得宣称 3.12 兼容 |
| 6 | Node 24 资产构建用例本机未验证（本机无 Node 24） | 唯一失败项仍是它 | CI 覆盖；不影响业务判定 |
| 7 | 迁移只搬运 documents；atoms/graph/sessions/messages/sources/profiles/external_api_keys 仅结构+行数对账 | 完整迁移范围未定 | 需负责人决策下一批是否纳入（建议 W2 之后单独一批做全表搬运 + 图谱关联对账） |
| 8 | Recall@5 宏平均 ≥95% 的**真实对拍尚未执行**（缺 legacy 召回驱动与 livingmemory.core） | 召回质量门槛未验证 | W2 引擎解耦后立即执行；当前仅有分路口径与夹具框架 |
| 9 | 反思 token 上限等数值仍为「待实测」（ADR-018） | 成本闸门未定值 | 需真实会话样本测算（M4 前） |
| 10 | worktree 残留：wt-w3-testing 的 *.body 编辑残留与 .coverage-w3*、wt-w1-storage 的 .pyc | 仅未跟踪残留，未进入提交 | 删除被本机安全策略拦截；主分支不受影响（提交时按路径精确 add） |
| 11 | 多 provider 额度不稳定（SiliconFlow 402、inferbase 单请求 8192 token 上限、qiqi 502/流中断、minimax Token Plan 上限） | 期间多次中断子任务 | 已改用英伟达 GLM-5.3-Flash（直连实测可用）；后续派工默认走该 provider |

## 5. W2 是否具备启动条件

**结论：具备（建议按冻结契约启动）。**

依据：
1. 八端口已冻结（ADR-022 + 修订 A1），签名、错误语义、事务边界、异步约定、生命周期全部书面化，livingmemory.ports.selftest 持续校验；
2. 端口有**可运行的真实实现**（DocumentStore / VectorIndex）与**可运行的契约测试替身**（W3 的 8 端口假实现 + 签名快照测试），W2 可按契约注入而不必反推接口；
3. 集成缝已打通：真实 store + 真实 FAISS + 真实迁移 CLI 三者已在同一进程内端到端跑通（27/27），W2 只需在其上装配 Retrieval / Recall / Write / Dialogue / Queue / Identity；
4. W2 禁行项已明确且可机检：livingmemory/ports/** 与 livingmemory/core/** 禁止 import sqlite3/aiosqlite/faiss；SQLite 只允许在 livingmemory/storage/**，faiss 只允许在 livingmemory/vector/**；不得存在第二套业务存储实现。

W2 启动前建议主架构师先做两件小事（不影响启动）：补 livingmemory/kernel/__init__.py；决定 livingmemory/core/ 的目录切分与 W2 文件所有权矩阵（建议沿用派工表格式，契约文件继续由主架构师独占）。

## 6. M1 第一批完成条件核对（负责人 §七 10 条）

| # | 条件 | 结论 | 证据 |
| --- | --- | --- | --- |
| 1 | 原插件测试不发生未经批准的退化 | ✅ | CI 布局 collect 1763 + 2 deselected 与基线一致；全量 1 failed（仅 Node 资产用例）/ 1762 passed / 2 deselected；上游插件文件零改动 |
| 2 | 独立 Storage 不依赖 AstrBot | ✅ | 运行时实测 import astrbot = False；livingmemory/** grep 无 astrbot import；上游 storage/ 原样保留（copy-on-extract） |
| 3 | 文档和图谱数据能够迁移 | ⚠️ 部分 | documents 已实测迁移 + 对账 + 物理列提升 + 双时态推断 + supersede 链重映射；**图谱/atoms 等表本批只做结构与行数对账并明确标注未迁移**（待决策） |
| 4 | FTS 可以完整重建 | ✅ | rebuild_fts(resume=False) 全量重建实测通过；中断续跑与重复运行幂等由 W1-core 单测覆盖 |
| 5 | FAISS 可以独立运行 | ✅ | 真实 faiss 1.16.1 + 真实 store：rebuild → 代际元数据 → search_by_text → stats 全通过 |
| 6 | Vector Disabled 时 BM25 + Graph 正常运行 | ⚠️ 部分 | **BM25 侧实测通过**（无 provider → enabled=False、写入不失败、search_fts 正常、add_texts 返回 0）；**Graph 侧未验证**（图谱召回属 W2 Retrieval 范畴，当前无图谱召回实现） |
| 7 | 数据迁移可校验、可恢复 | ✅ | --dry-run 零写入、逐行失败报告 + 非零退出码、--resume 按 doc_id 幂等、checksum 对账、staging JSONL 往返 |
| 8 | 迁移前后数据能够对账 | ✅ | 行数 + 按 doc_id 归齐的逐行 equals + 12 字段抽样 diff + 链完整性 + 聚合 sha256；端到端实测 checksum_match |
| 9 | 测试覆盖真实失败场景 | ✅ | 事务回滚/嵌套拒绝/并发串行、唯一键冲突、busy 超时、坏库文件、checksum 篡改、索引续跑、幂等；集成脚本 27 项断言；契约层含签名冻结看门狗 |
| 10 | 无未经授权的公共契约修改 | ✅ | 端口与 ADR 自 06ceaaf 起未再修改；本轮唯一产品改动是 last_memory_id 游标校验（实现层，非契约层），已在 §1.3 记录依据 |

## 7. 实测记录（命令与环境）

- 解释器：D:\SQM\desktop\gowork\LM-MCP\.venvs\lm-standalone\Scripts\python.exe（Python 3.14.2）/ .venvs\lm-astrbot\（AstrBot 全依赖）/ .venvs\lm-mcp-spike\（MCP SDK 2.3.0）
- faiss-cpu 1.16.1（cp314 win_amd64）；pytest 9.1.1；pytest-asyncio 1.4.0
- 所有命令执行前清空 HTTP_PROXY/HTTPS_PROXY、置 NO_PROXY=*
- 子代理模型：W1-core 与 W3 = custom_provider:nvidia/z-ai/glm-5.3-flash（该模型无 thinking effort 档位）；W1-vector / W1-migrate / Spike = minimax/DeepSeek-Flash（qiqi / SiliconFlow / inferbase 因额度与限流不可用）
- 上游回归实测：1 failed / 1762 passed / 2 deselected（183.01s）；coverage TOTAL 86%，--fail-under=84 exit 0

## 8. 需要负责人拍板的三件事

1. **`.coveragerc` 是唯一被改动的上游已跟踪文件**（omit 追加 `livingmemory/*`、`tests_new/*`，理由：上游 `source = .` 会把新目录计入插件 84% 门禁）。这与「移植分支只新增目录、不改动上游既有文件」存在偏差，**请确认保留，或改为在 standalone workflow 用 `--rcfile` 传参并接受上游插件 job 覆盖率被新目录稀释**。
2. **图谱/atoms 等非 documents 表本批未迁移**（完成条件 3 只达成一半）：迁移工具已具备只读源库 + 逐行报告 + 幂等续跑 + 对账能力，扩展到全表搬运与图谱关联对账是独立一批的工作量。**请决策：W2 之后单独排一批做全表迁移，还是先跑 W2。**
3. **「102 个新增测试项」的来源**：实测（CI 布局 collect = 1763 + 2 deselected，与 M0.1 基线逐项吻合）**没有**这一增量，「102」在收集输出中找不到对应物。若该数字来自某次特定审查记录或人工观察，请指出来源，我据此补测或更正文档；否则文档维持「无对应物」的如实表述。

## 9. 补充说明（主架构师自审）

- 本轮唯一产品侧改动（`last_memory_id` 游标校验）**已补针对性单测**：`tests_new/storage/test_storage_vectors.py::test_checkpoint_cursor_accepts_zero`（0 被接受、-1 抛 InvalidRequestError）。
- WAL 绕过（设 journal_mode 后执行一次空 `BEGIN IMMEDIATE; COMMIT`）**只在启动路径 `apply_journal_mode=True` 且 journal_mode=WAL 时执行**，热路径连接不触发。
- MCP Spike 报告（44.7KB / 399 行）已通读，结尾为「M3 实施建议清单 + 实测依赖清单」，无截断。
- CI 布局副本（reference/AstrBot/data/plugins/astrbot_plugin_livingmemory）当前为**脏状态**（`.coveragerc` 已修改 + 新增 livingmemory/、tests_new/、spikes/、docs/standalone/ 未跟踪），这是本轮为做回归验证同步主分支内容的结果；下次基线对比前需恢复或书面记录其状态。

## 10. 负责人决策与后续批次（2026-12-19）

| 决策 | 内容 | 落点 |
| --- | --- | --- |
| `.coveragerc` omit | **保留**（负责人批准）。这是移植分支中唯一被改动的上游已跟踪文件，理由与备选方案已在 implementation-roadmap.md 登记 | ADR-023 决策 1 |
| 「102 个新增测试项」 | 定性为**人工观察的印象数**；实测 collect = 1763 + 2 deselected，与 M0.1 基线逐项吻合，**无 102 项增量**；文档维持如实表述 | ADR-023 决策 2 |
| 批次顺序 | **先补全表迁移（M1.5），再开 W2**；M1.5 把图谱/原子/会话/档案/来源等表全部搬入新库并给出关系完整性对账 | ADR-023 决策 3；implementation-roadmap.md「M1.5 批次」 |

**M1.5 的契约扩展**：`DocumentStore` 新增 `import_legacy_rows(...)` 与 `rebuild_fts_table(...)` 两个迁移专用方法（ADR-023、ports-contract.md §11），使迁移工具**不直接写业务表 SQL**，全部 SQL 仍收敛在 storage 层。

> **当前主分支状态说明（批次中间态，非回归）**：端口扩展已合入（`ad20d7d`），实现由 W1-migrate-ext 交付。因此主分支此刻有 **5 个失败**：`tests_new/storage/test_storage_lifecycle.py::test_isinstance_frozen_port` 与 `tests_new/integration/test_end_to_end.py` 的适配器结构检查等——它们断言真实适配器满足冻结端口，而两个新方法尚未实现。M1.5 实现合入后自动转绿。期间不得通过删除或弱化这些断言规避。

> **子代理模型**：自 2026-12-19 起统一 `custom_provider:nvidia/minimaxai/minimax-m3.1-flash`（负责人指定，该模型无 thinking effort 档位）。
