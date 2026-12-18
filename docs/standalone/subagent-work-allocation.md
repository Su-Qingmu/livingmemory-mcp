# 子代理工作边界与派工规则（M0 起生效）

## 1. 本轮（M0）已派工
| 子代理 | 任务 | 模型/强度 | 权限 | 产出 |
| --- | --- | --- | --- | --- |
| A（依赖与测试基线） | 依赖矩阵、Python 兼容性、AstrBot 桩机制、测试运行记录与错误归类 | GLM-5.3-Flash @ high | 只读；禁止安装包；pytest 必须加 -p no:cacheprovider | 结论回填 testing-baseline.md |
| B（模块耦合审计） | 24 个模块的 import 级耦合清单与 A–E 分级证据 | GLM-5.3-Flash @ high | 只读；禁止改文件/装包 | 结论回填 module-migration-map.md v1 |

## 2. 通用规则
1. **文件所有权**：同一轮内，两个子代理不得写同一文件；M0 两者均只读、零文件写入。
2. **契约文件独占**：ports 定义、ADR、schema/迁移脚本、identity 模型由主架构师独占，子代理只读。
3. **并行写作分工（M1 起）**：按目录切分（storage / retrieval / ingestr / mcp / tests），每个写者声明其目录；跨目录改动由主架构师合并。
4. **角色选择**：取证/审计用 verifier（只读）；有界改动用 worker；探索性定位用 explore。
5. **模型与强度**：默认 GLM-5.3-Flash @ high；复杂对抗性审查可申请更高强度（需记录理由）。
6. **产出格式**：Markdown + file:line 证据 + 未验证事项小节；禁止把推断写成事实。

## 3. M1 拟派工（待负责人批准）
| 工作流 | 类型 | 建议角色 | 产物 |
| --- | --- | --- | --- |
| W1 存储自有化 | 有界改动 | worker | storage 适配层 + 迁移/校验脚本 + 测试 |
| W2 Ports 解耦 | 有界改动 | worker | ports.py + engine 注入改造（不改算法） |
| W3 测试与回归 | 只读审计 + 有界改动 | verifier → worker | 测试环境与基线报告 |

---

## 4. M1 工作契约（M0.1 修订：文件所有权与特别检查）

| 工作流 | 所有者 | 允许写入 | 只读来源 | 禁止 |
| --- | --- | --- | --- | --- |
| W1 存储自有化 | worker-A | livingmemory/storage/**、livingmemory/migrations/**、scripts/migrate_*.py | 上游 storage/**（仅作复制来源） | 移动/删除/修改上游任何文件；改动 AstrBot 插件业务代码 |
| W2 Ports 与引擎解耦 | worker-B | livingmemory/ports/**、livingmemory/core/engine_*（注入改造白名单由主架构师先冻结）、livingmemory/config/** | 上游 core/managers/** | 在 ports/上层直接 import sqlite3/aiosqlite；绕过 Port 读写 SQLite |
| W3 测试与回归 | verifier → worker-C | tests_new/**（新建目录） | 全部 | 修改上游 tests/**；与 W1/W2 同文件写作 |
| 契约文件（ports 定义、schema、ADR、identity 模型） | **主架构师独占** | 仅主架构师 | — | 子代理一律只读 |

### 特别检查（本轮回合审查强调，逐条落地）
1. **W1 不破坏插件可导入性**：copy-on-extract（原 storage 原地保留）；交付前在 AstrBot（a5fc0af）环境下做导入冒烟：`python -c "import astrbot_plugin_livingmemory"`。
2. **W2 不绕过 Port**：grep 门禁——ports/ 及上层目录禁止出现 sqlite3/aiosqlite/execute；违规即驳回。
3. **W3 先测后改**：新测试目录与 worker 修改文件零交叉；集成用例在 W1/W2 产出后追加。
4. **存储实现唯一**：任何第二套业务存储实现（例如另一处 SQLite 表访问）视为违规。

---

## 5. M1 第一批文件所有权（2026-12-18 主架构师冻结，补 §4）

| 任务 | 分支 / worktree | 允许写入（独占） | 只读 | 禁止 |
| --- | --- | --- | --- | --- |
| 主架构师 | `standalone/mcp-service` | `livingmemory/ports/**`、`livingmemory/__init__.py`、`docs/standalone/**`、`.coveragerc` | — | 业务实现（M1 第一批交由 Worker） |
| W1-core（Storage） | `m1/w1-storage` → `wt-w1-storage` | `livingmemory/storage/**`、`tests_new/storage/**` | `livingmemory/ports/**`、上游 `storage/**`（仅复制来源） | 改上游任何文件；改 ports；碰 vector/migrations |
| W1-vector（FAISS） | `m1/w1-vector` → `wt-w1-vector` | `livingmemory/vector/**`、`tests_new/vector/**` | 同上 | 同上；不得改 storage 文件（用 DocumentStore.tx 写代际表） |
| W1-migrate（迁移工具） | `m1/w1-migrate` → `wt-w1-migrate` | `livingmemory/migrations/**`、`scripts/migrate_legacy_db.py`、`tests_new/migration/**` | 同上 | 对源库任何写操作（源库必须只读）；原地迁移 |
| W3（测试与回归） | `m1/w3-testing` → `wt-w3-testing` | `tests_new/{contract,integration,parity,regression,eval,fixtures}/**`、`.github/workflows/**`（仅新增 standalone workflow） | 全部 | 改上游 `tests/**`、`pytest.ini` 的既有语义、任何 `livingmemory/**` 业务代码 |
| MCP Spike | `m1/mcp-spike` → `wt-mcp-spike` | `docs/standalone/spikes/**`、`spikes/mcp_sdk_v2/**` | 全部 | 实现正式 MCP Server；改 `livingmemory/**` |

补充规则：
1. 上游 `tests/**` 与 `pytest.ini` 的 `testpaths = tests` **不得改变**（原插件测试收集面保持恒定）；standalone 测试用独立配置（`tests_new/pytest.ini` + `-c`）运行。
2. `.coveragerc` 已由主架构师加 omit（`livingmemory/*`、`tests_new/*`），保证原 84% 门禁只量插件代码；不得再改。
3. `tests_new/storage/**`、`tests_new/vector/**`、`tests_new/migration/**` 属各自 W1 任务的单元测试；W3 只写其余子目录，互不重叠。
4. 所有 Worker 交付前跑：`python -m livingmemory.ports.selftest` 与各自测试；并在报告里写明使用的 Python 解释器绝对路径。
> **注（2026-12-18，主架构师）**：本节「移植分支只新增目录，不改动上游既有文件」有一处已记录的例外——上游 .coveragerc 的 omit 追加了 livingmemory/*、tests_new/*，理由与备选方案见 implementation-roadmap.md「M1 第一批后更正注记」更正 2。该例外待负责人确认。

---

## 6. M1.5 批次文件所有权（2026-12-19）

| 任务 | 分支 / worktree | 允许写入（独占） | 只读 | 禁止 |
| --- | --- | --- | --- | --- |
| 主架构师 | `standalone/mcp-service` | `livingmemory/ports/**`、`docs/standalone/**` | — | 业务实现 |
| W1-migrate-ext | `m1/m15-migrate` → `wt-m15-migrate` | `livingmemory/storage/{legacy_import.py,document_store.py}`、`livingmemory/migrations/**`、`scripts/migrate_legacy_db.py`、`tests_new/storage/legacy_import*` | `livingmemory/ports/**`（只读） | 改上游文件；直接对源库写；改 `livingmemory/vector/**` |
| W3-ext | `m1/m15-tests` → `wt-m15-tests` | `tests_new/{fixtures,parity,integration}/**` | 全部 | 改上游 `tests/**`、根 `pytest.ini`、`.coveragerc`、`livingmemory/**` |

规则沿用 §4：契约文件（ports / ADR / schema / identity）由主架构师独占；Worker 不得直接修改其他 Worker 的文件；不得用覆盖文件解决冲突；所有集成修改由主架构师审查。

> **模型**：自 2026-12-19 起子代理统一使用 `custom_provider:nvidia/minimaxai/minimax-m3.1-flash`（负责人指定；该模型无 thinking effort 档位）。
