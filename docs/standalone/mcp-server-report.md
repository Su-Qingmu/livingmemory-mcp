# MCP 服务成品面 + Issue #4 交付报告（2026-12-25）

- Issue #4 路径 3 落地：ADR-030，`legacy:&lt;umo&gt;` 别名寻址遗留图谱条目，不改写历史数据，与新 space 隔离。测试 test_legacy_alias_addresses_umo_graph_entries。
- MCP server：`livingmemory/mcp_server.py`，stdio，六工具 remember/recall/search/forget/list/stats，namespace 隔离（grant 只给请求 namespace），server info 含 AGPL 源码链接。依赖 `requirements-mcp.txt`（mcp==2.3.0、faiss-cpu==1.16.1），未改上游 requirements。
- 启动：`python -m livingmemory.mcp_server --db <path>`，`LM_DB_PATH` / `LM_EMBEDDING_*` 环境变量；无 embedding 时 BM25-only。
- 测试：tests_new/integration/test_mcp_server.py 3 条（六工具全流程+隔离、工具注册、legacy 别名）。
- README：保留 AGPL 修改声明与 NOTICE（PR #2 内容已合并进本分支），新增独立 MCP 服务使用说明。
