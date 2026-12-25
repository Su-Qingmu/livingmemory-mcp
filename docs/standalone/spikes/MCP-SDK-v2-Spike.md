# MCP SDK v2 Spike 报告（M1 独立技术预研）

| 项 | 值 |
| --- | --- |
| worktree / 分支 / 基线 | `D:\SQM\desktop\gowork\LM-MCP\wt-mcp-spike` · `m1/mcp-spike` · `06ceaaf` |
| 日期 | 2026-12-18 |
| 环境 | Windows 11 · Python 3.14.2（venv：`D:\SQM\desktop\gowork\LM-MCP\.venvs\lm-mcp-spike`） |
| 依赖 | `mcp==2.3.0`、`mcp-types==2.3.0`（清华 PyPI 镜像安装成功） |
| 验证入口 | `spikes/mcp_sdk_v2/verify.py`（51 项检查，实测 51/51 PASS，退出码 0） |
| 一句话结论 | SDK 2.3.0 原生支持协议 2026-07-28（modern 无状态信封）并保留 legacy 握手；Streamable HTTP、内置 Origin/Host 防护、自写 Bearer 中间件、同端口/双端口共存、SDK stdio 薄代理均实测可用。 |

## 1. Result

6 项必须验证全部完成；其中「真实 `ExternalApiService` 在 unified ASGI 中的端到端调用」仅做了代码分析 + stub 形状实测，**未**实测真实业务服务（原因：本 spike 禁止改 `livingmemory/**` 与上游代码，且真实服务尚在 M1 并行移植中）。

| # | 验证项 | 结论 | 证据等级 |
| --- | --- | --- | --- |
| 1 | SDK 导入与 API 形态 | `mcp==2.3.0` 存在 `MCPServer`（v2 已移除 `FastMCP`）；协议注册表 `MODERN_PROTOCOL_VERSIONS=('2026-07-28',)`、`LATEST_PROTOCOL_VERSION='2026-07-28'` → **2026-07-28 被原生支持**（modern = 无 initialize/无会话的 per-request 信封，`server/discover` 探测；legacy 握手 2024-11-05…2025-11-25 同时保留，dual-era）。 | 实测（import + 常量打印 + 请求） |
| 2 | Streamable HTTP 挂载 | `server.streamable_http_app(stateless_http=True, json_response=True)` + uvicorn 可启动；实测 legacy initialize、legacy modern tools/list、tools/call、modern 2026-07-28 tools/list + tools/call + server/discover 全部 200；SDK `Client` `mode='legacy'` 得 2025-11-25、`mode='auto'` 协商得 2026-07-28。另实测 SDK 默认 stateful 会发 `Mcp-Session-Id`，故 ADR-002 必须显式 `stateless_http=True`。 | 实测 |
| 3 | 与现有 HTTP API 共存 | (a) 同进程/同端口（统一 Starlette/uvicorn：REST stub `/page/external/*` + MCP `/mcp`）**实测通过**；(b) 独立端口（stdlib `ThreadingHTTPServer` REST stub + uvicorn MCP）**实测通过**。上游 `external_api_server.py` 是 stdlib 非 ASGI，无法直接挂载 ASGI app（代码分析）。推荐目标形态 (a)，过渡可用 (b)。 | (a)(b) 挂载机制实测；真实 REST 业务迁入仅分析 |
| 4 | stdio bridge 共存 | 上游零依赖 `scripts/memory_mcp_server.py` 只读运行实测：SDK `Client` `mode='auto'` 探测 discover 被拒后回退 initialize，3 工具可用并向权威 REST 转发（注意：旧 bridge 回显客户端 offer 的版本号，源码实际按 2024-11-05 写）。SDK stdio 薄代理（`MCPServer.run(transport='stdio')`）实测：直接协商 **2026-07-28**，2 工具，转发权威 REST 成功。结论：stdio 仅作可选薄代理；新写用 SDK 薄代理，旧零依赖 bridge 仅作过渡兜底。 | 实测（两方案） |
| 5 | Origin 校验 | SDK 2.3.0 **内置** `TransportSecuritySettings`（`enable_dns_rebinding_protection` / `allowed_hosts` / `allowed_origins`）与 `TransportSecurityMiddleware`；显式开启后实测 `Origin: http://evil.example` → **403 Invalid Origin header**，`Host: evil.example` → **421 Invalid Host header**，合法 loopback Origin/无 Origin → 200。注意 `allowed_origins` 的 `:*` 会匹配任意 loopback 端口；host 非 loopback 时默认不自动开启（代码分析）→ M3 必须显式传 settings 并考虑收紧。无需在 ASGI 层重写该检查。 | 实测（+ 少量代码分析注意点） |
| 6 | Token 认证 + 工具发现/调用 | 自写纯 ASGI `BearerTokenMiddleware`（常量时间比较）：无 token → **401 + WWW-Authenticate: Bearer realm="livingmemory-mcp"**；错 token → 401；正确 token → tools/list 返回 2 工具（`health_check`, `search_memory`）→ tools/call 成功（content + structuredContent，isError=false）。SDK `Client` 无 token 也报错（MCPError: Server returned an error response）。SDK 自带 auth 为 OAuth RS 形态（`AuthSettings` 要求 issuer/resource URL），不适合本地静态 token。 | 实测 |

**未做/明确边界**：未实现正式 MCP Server；工具是 stub（不接 Ports、不读写数据库）；未做并发/压测；未验证 SSE 响应流模式（`json_response=False`）与 `sse_app`；未验证 `AuthSettings`/`TokenVerifier` OAuth 路径；未做 `Mount` 方式挂载对比。

**统一复现命令**（PowerShell）：

~~~powershell
$env:HTTP_PROXY=''; $env:HTTPS_PROXY=''; $env:NO_PROXY='*'
$env:PYTHONIOENCODING='utf-8'
Set-Location -LiteralPath 'D:\SQM\desktop\gowork\LM-MCP\wt-mcp-spike\spikes\mcp_sdk_v2'
& 'D:\SQM\desktop\gowork\LM-MCP\.venvs\lm-mcp-spike\Scripts\python.exe' verify.py
~~~

最近一次实测结尾：`total=51 passed=51 failed=0`（退出码 0）；完整留档在 `spikes/mcp_sdk_v2/verify_last_run.txt`。

## 2. Files Changed

仅新增以下文件（全部在允许写入的路径内）；**没有**修改 `livingmemory/**`、`docs/standalone` 其它文件、上游 `reference/**` 或 worktree 的 `scripts/`；**没有** git commit。

| 文件 | 行数/大小 | 说明 |
| --- | --- | --- |
| `spikes/mcp_sdk_v2/spike_app.py` | 9.0 KB | `build_mcp_server()`（MCPServer + 2 stub 工具，spike_app.py:46）、`local_transport_security()`（:93）、`BearerTokenMiddleware`（:108）、`build_mcp_only_app()`（:159）、`build_unified_app()`（:180） |
| `spikes/mcp_sdk_v2/run_server.py` | 6.3 KB | CLI 启动器：`--mode mcp|unified|split`，`--stateful`、`--sse`、`--port/--rest-port/--mcp-port`、`--token`；split 模式内置 stdlib `ThreadingHTTPServer` REST stub |
| `spikes/mcp_sdk_v2/stdio_wrapper.py` | 3.4 KB | SDK stdio 薄代理（`MCPServer.run(transport="stdio")`），工具经 urllib 转发权威 REST（`LM_SPIKE_REST_BASE` / `LM_SPIKE_TOKEN`） |
| `spikes/mcp_sdk_v2/verify.py` | 38.9 KB | 可复现验证脚本：§1 形态（:227）、§2/5/6 HTTP（:305）、SDK Client（:563）、stateful 探测（:618）、§3 共存（:697）、§4 stdio（:831）与旧 bridge（:878） |
| `spikes/mcp_sdk_v2/README.md` | 6.5 KB | 环境重建、运行方式、手工请求示例、设计说明 |
| `spikes/mcp_sdk_v2/verify_last_run.txt` | 11.1 KB | 最终一次 51/51 PASS 的完整输出（UTF-8） |
| `docs/standalone/spikes/MCP-SDK-v2-Spike.md` | 本文件 | 8 段报告 + M3 实施建议清单 |

环境侧改动（任务指示允许，位于 worktree 外）：创建 `D:\SQM\desktop\gowork\LM-MCP\.venvs\lm-mcp-spike` 并安装 `mcp==2.3.0` / `mcp-types==2.3.0`（含传递依赖，见 M3 清单）。`verify.py` 每次运行会在 spike 目录生成 `_server_<mode>.{out,err}.log`（临时调试日志，未提交，可忽略）。

## 3. Architecture Compliance

| 契约/决策 | 对齐情况 |
| --- | --- |
| **ADR-002**（协议 2026-07-28 + SDK 2.3.0 + 不使用服务端会话状态 + 工具无状态） | ✅ SDK 2.3.0 原生支持 2026-07-28 实测；⚠️ SDK `streamable_http_app` 默认 `stateless_http=False`（会发会话 id）且 `json_response=False`（SSE），spike 已实测差异并显式传 `stateless_http=True, json_response=True`；M3 必须显式设置。 |
| **ADR-020**（锁 mcp==2.3.0 + mcp-types==2.3.0；httpx2、pyjwt[crypto]、opentelemetry-api 等） | ✅ 实测安装成功（Python 3.14.2），实际拉入的依赖版本见 M3 清单；实际使用 `httpx2.AsyncClient` 作为带 Authorization 头的客户端传输（SDK v2 client 用 httpx2 而非 httpx）。 |
| **architecture.md**：单实例权威、MCP + HTTP 双入口共用 Ports 层、stdio 仅薄代理 | ✅ spike 的 unified 形态即为「一个进程/端口同时提供 /mcp 与 /page/external/*」，且 stdio 只做 HTTP 转发薄代理；⚠️ spike 工具未接 Ports（stub，属预期范围）。 |
| **identity-and-permission.md**：入口先 `AgentIdentityResolver.resolve(credential)`；无凭据一律拒绝（本地 loopback 也不例外） | ✅ 无 token 一律 401（实测，含 SDK 客户端被拒）；⚠️ spike 仅静态共享密钥常量时间比较，未做 token 哈希查表、grants、限流、审计、身份注入 —— 中间件位置已预留为 resolve 接缝。 |
| **ports-contract.md**：`health` 必须显式暴露 `vector=disabled` | ✅ stub 的 `health_check` / REST health 返回 `vector: "disabled"`（占位，非真实 StorageHealth）。 |
| **implementation-roadmap.md M3**：MCP Server + 工具集 + 官方客户端端到端测试 | ✅ 用 SDK 官方客户端（`mcp.Client`，mode legacy/auto）做了 tools/list + tools/call 端到端实测；工具名仅验证 2 个 stub（`search_memory`、`health_check`）。 |
| ADR-003（scope_id 仅作意图，不作权限） | 未涉及（stub 无权限逻辑）；已写入 M3 清单提醒。 |

未触碰任何其他所有权文件；未实现正式 MCP Server（roadmap 明确禁止）。

## 4. Tests

### 统一复现命令

~~~powershell
$env:HTTP_PROXY=''; $env:HTTPS_PROXY=''; $env:NO_PROXY='*'
$env:PYTHONIOENCODING='utf-8'
Set-Location -LiteralPath 'D:\SQM\desktop\gowork\LM-MCP\wt-mcp-spike\spikes\mcp_sdk_v2'
& 'D:\SQM\desktop\gowork\LM-MCP\.venvs\lm-mcp-spike\Scripts\python.exe' verify.py
~~~

实测结果：`total=51 passed=51 failed=0`（退出码 0）。以下摘录均来自 `verify_last_run.txt`（实测原文，节选）。

### 项 1：SDK 导入与 API 形态（实测）

命令：`verify.py` 内 `section1_sdk_shape()`（verify.py:227）；等价手工命令：

~~~powershell
& $py -c "import mcp, importlib.metadata as m; from mcp_types import version as v; print(m.version('mcp'), m.version('mcp-types')); print(v.KNOWN_PROTOCOL_VERSIONS); print(v.HANDSHAKE_PROTOCOL_VERSIONS); print(v.MODERN_PROTOCOL_VERSIONS); print(v.LATEST_PROTOCOL_VERSION, v.LATEST_MODERN_VERSION)"
~~~

实测输出摘录：

~~~text
[PASS] (§1) mcp==2.3.0 and mcp-types==2.3.0 importable :: mcp=2.3.0 mcp-types=2.3.0 python=3.14.2
[PASS] (§1) MCPServer (mcp.server.mcpserver) is the v2 server class :: mcp.server exports: MCPServer, Server, NotificationOptions, InitializationOptions, CacheHint
[PASS] (§1) MCPServer entry points present :: methods=tool,streamable_http_app,sse_app,run,run_stdio_async,run_streamable_http_async
[PASS] (§1) FastMCP removed in v2 (clear migration error) :: No module named 'mcp.server.fastmcp'. This is mcp 2.x, where FastMCP was renamed to MCPServer ...
[PASS] (§1) protocol version registry :: HANDSHAKE=['2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25'] MODERN=['2026-07-28'] LATEST=2026-07-28 LATEST_HANDSHAKE=2025-11-25 OLDEST=2024-11-05 KNOWN=['2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25', '2026-07-28']
[PASS] (§1) 2026-07-28 is natively supported by SDK 2.3.0 :: MODERN_PROTOCOL_VERSIONS=('2026-07-28',); modern era = stateless per-request envelope ...
[PASS] (§1) TransportSecuritySettings is built into the SDK :: fields=['allowed_hosts', 'allowed_origins', 'enable_dns_rebinding_protection']
~~~

API 形态要点（读 SDK 源码 + 实测）：

- 服务端类：`mcp.server.mcpserver.MCPServer`（site-packages `mcp\server\mcpserver\server.py:157`）；`mcp.server.fastmcp` 模块存在但导入即抛带迁移指引的 `ModuleNotFoundError`（`mcp\server\fastmcp.py`）。关键方法：`@server.tool()`（:669）、`streamable_http_app(...)`（:1288）、`sse_app(...)`、`run(transport="stdio"|"sse"|"streamable-http")`、`run_stdio_async()`、`run_streamable_http_async()`。
- 低层：`mcp.server.Server`、`StreamableHTTPSessionManager`（`mcp\server\streamable_http_manager.py:45`）、`StreamableHTTPServerTransport`；`Server.streamable_http_app`（`mcp\server\lowlevel\server.py:732`）。
- 客户端：`mcp.Client(server: str | Transport | StdioServerParameters | Server | MCPServer, mode="legacy"|"auto"|"2026-07-28")`（`mcp\client\client.py:267`）；传输辅助 `mcp.client.streamable_http.streamable_http_client(url, http_client=httpx2.AsyncClient(...))`、`mcp.client.stdio.stdio_client` / `StdioServerParameters`；HTTP 客户端依赖是 **httpx2**（不是 httpx）。
- 协议常量（`mcp_types\version.py:24-56`）：`KNOWN_PROTOCOL_VERSIONS` 含 5 个版本；`HANDSHAKE_PROTOCOL_VERSIONS` = 2024-11-05 / 2025-03-26 / 2025-06-18 / 2025-11-25；`MODERN_PROTOCOL_VERSIONS` = `('2026-07-28',)`；`LATEST_PROTOCOL_VERSION` = `2026-07-28`；`DEFAULT_NEGOTIATED_VERSION` = `2025-03-26`（无版本头的 legacy 默认值，读 `mcp_types` 常量）。
- 2026-07-28 的 modern 语义（读 `mcp\server\_streamable_http_modern.py`、`mcp\shared\inbound.py` 并实测）：单个 POST 自包含（无 initialize、无 `Mcp-Session-Id`）；请求以 `MCP-Protocol-Version: 2026-07-28` 头路由到 modern handler，body 的 `params._meta` 必带 `io.modelcontextprotocol/protocolVersion` 与 `io.modelcontextprotocol/clientCapabilities`（可选 `clientInfo`），并带 `Mcp-Method` 头（`tools/call` 另带 `Mcp-Name` 与 body 参数一致），否则报 HEADER_MISMATCH/INVALID_PARAMS；能力探测用 `server/discover`。
- 客户端协商（读 `mcp\client\_probe.py` 并实测）：`mode="auto"` 先发 `server/discover`（最新的 `LATEST_MODERN_VERSION=2026-07-28`），成功则 `adopt`；任何非「modern-only 且互斥版本」的 `MCPError` 回退到 legacy `initialize`；`mode="legacy"` 强制 initialize；也可以 `mode="2026-07-28"` 直接采纳。

### 项 2：Streamable HTTP 挂载（实测）

被测命令（脚本自动用随机空闲端口执行；手工等价：`python run_server.py --mode mcp --port 7801 --token spike-secret-token`）：

~~~powershell
& $py run_server.py --mode mcp --port 7801 --token spike-secret-token
# 另一终端：verify.py 中 raw_request()/legacy_*()/modern_*() 等价请求，或 README「手工请求示例」
~~~

实测输出摘录（verify_last_run.txt）：

~~~text
[PASS] (§2) uvicorn Streamable HTTP server started :: port=43424 process-start-to-listening=893.4 ms
[PASS] (§2) legacy initialize (2025-06-18 offer) responds 200 JSON :: HTTP 200 ct=application/json negotiatedVersion=2025-06-18 serverInfo={"name": "livingmemory-spike", "version": "0.0.1"} sessionIdHeader=None 17.0 ms
[PASS] (§2) legacy tools/list returns the 2 registered tools :: HTTP 200 names=['health_check', 'search_memory'] 15.3 ms search_memory.inputSchema={"properties": {"query": {"title": "Query", "type": "string"}, "k": {"default": 5, "title": "K", "type": "integer"}}, "required": ["query"], "type": "object", "title": "search_memoryArguments"}
[PASS] (§2) legacy tools/call health_check succeeds :: HTTP 200 {"jsonrpc": "2.0", "id": 3, "result": {"content": [{"text": "{\n \"status\": \"ok\", ...}", "type": "text"}], "isError": false, "structuredContent": {...}} 14.8 ms
[PASS] (§2) modern 2026-07-28 tools/list (no initialize, no session id) returns 2 tools :: HTTP 200 names=['health_check', 'search_memory'] sessionIdHeader=None 14.9 ms
[PASS] (§2) modern 2026-07-28 tools/call search_memory succeeds :: HTTP 200 {"content": [{"text": "{\n \"query\": \"hello world\", \"k\": 2, \"degraded\": true, \"vector\": \"disabled\", ...}", "type": "text"}], "isError": false, ... } 15.9 ms
[PASS] (§2) modern server/discover advertises 2026-07-28 :: HTTP 200 supportedVersions=['2026-07-28'] 14.9 ms
[PASS] (§2) SDK Client mode='legacy' initialize + tools/list + tools/call :: protocol_version=2025-11-25 connect=5.0 ms names=['health_check', 'search_memory'] ...
[PASS] (§2) SDK Client mode='auto' negotiates 2026-07-28 via server/discover :: protocol_version=2026-07-28 connect=2.4 ms names=['health_check', 'search_memory'] ...
~~~

挂载方式（`spikes/mcp_sdk_v2/spike_app.py:159`）：

~~~python
app = server.streamable_http_app(
    streamable_http_path="/mcp",
    json_response=True,       # 单 JSON 响应（默认 False = SSE 流）
    stateless_http=True,      # ADR-002：无服务端会话状态（默认 False = stateful）
    transport_security=...,   # 显式 TransportSecuritySettings（见项 5）
    host="127.0.0.1",
)
app.add_middleware(BearerTokenMiddleware, token=token, protected_prefixes=("/mcp",))
# uvicorn.run(app, host="127.0.0.1", port=...)
~~~

额外实测（SDK 默认 stateful 对比，`run_server.py --stateful`）：

~~~text
--- extra: SDK default stateful mode probe (--stateful) ---
[PASS] (§2) stateful SDK default: initialize returns Mcp-Session-Id header :: HTTP 200 mcp-session-id='db64d16a0a344d4bbf5d03894af2135c' negotiatedVersion=2025-06-18 5.4 ms
[PASS] (§2) stateful: notifications/initialized with session id accepted (202) :: HTTP 202 body=
[PASS] (§2) stateful: tools/list WITHOUT session id is rejected :: HTTP 400 body={"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Bad Request: Missing session ID"}}
[PASS] (§2) stateful: tools/list WITH Mcp-Session-Id returns 2 tools :: HTTP 200 names=['health_check', 'search_memory'] 20.7 ms
~~~

结论：SDK 2.3.0 的 Streamable HTTP 可以正常挂载并同时服务 legacy 与 2026-07-28 两代客户端；但默认是 stateful + SSE 响应，**M3 必须显式 `stateless_http=True`**。本 spike 选择 `json_response=True` 是因为最小、最易用 HTTP 客户端验证；SSE 响应流模式未实测。

### 项 3：与现有 HTTP API 共存（(a)(b) 挂载已实测；真实业务服务迁入仅分析）

上游现状（读 `core/external_api_server.py` 代码分析）：stdlib `ThreadingHTTPServer`（`DEFAULT_LISTEN_HOST="127.0.0.1"`、`DEFAULT_LISTEN_PORT=7801`、`API_PATH_PREFIX="/page/external"`），在后台线程 `serve_forever`；每条请求由 `_ExternalApiRequestHandler` 解析 JSON body（`max_request_bytes`）、通过 `asyncio.run_coroutine_threadsafe(service.dispatch(...), loop)` 投递到插件事件循环并 `future.result(timeout=90)`；路由文档串列出的端点：`GET /page/external/health`、`GET /personas`、`POST /recall`、`POST /memories`、`GET /memories/<id>`、`POST /memories/<id>/archive`；支持 OPTIONS/GET/POST/DELETE。它**不是 ASGI**，SDK 的 Starlette 应用无法直接挂到这个 stdlib server 上；做到同一端口必须二选一：把 REST 路由迁到 ASGI（unified），或由 stdlib 做 HTTP 反代到内部 uvicorn（本 spike 未做反代）。

**(a) 同进程/同端口（已实测，REST 为 stub 形状）**

命令：`& $py run_server.py --mode unified --port 7801 --token spike-secret-token`

实现（`spike_app.py:180`）：父 Starlette 应用包含 REST 路由（`GET /page/external/health`、`POST /page/external/recall`，stub 模拟上游响应形状）+ MCP 路由（复用 `mcp_app.routes` 而不是 `Mount`），父应用显式 `lifespan` 进入 `mcp_app.router.lifespan_context(mcp_app)`（Starlette 子应用被 Mount 时 lifespan 不会自动跑；本 spike 没有采用 Mount 方案，也未单独测试 Mount 路径）；整个父应用套一层 `BearerTokenMiddleware` 同时保护 `/mcp` 与 `/page/external`。

实测输出摘录：

~~~text
[PASS] (§3) unified ASGI server started :: port=43552 startup=898.1 ms
[PASS] (§3) unified: REST GET /page/external/health on the same port :: HTTP 200 {"status": "ok", "service": "livingmemory-rest-stub", "vector": "disabled"} 16.4 ms
[PASS] (§3) unified: REST without token -> 401 (shared auth middleware) :: HTTP 401
[PASS] (§3) unified: REST POST /page/external/recall on the same port :: HTTP 200 {"status": "ok", "query": "unified rest recall", "degraded": true, "results": []} 2.8 ms
[PASS] (§3) unified: MCP POST /mcp initialize on the same port :: HTTP 200 negotiatedVersion=2025-06-18 5.2 ms
[PASS] (§3) unified: MCP tools/list on the same port :: HTTP 200 names=['health_check', 'search_memory'] 3.8 ms
[PASS] (§3) unified: MCP Origin guard still active (evil Origin -> 403) :: HTTP 403
[PASS] (§3) unified: MCP modern 2026-07-28 tools/list on the same port :: HTTP 200 names=['health_check', 'search_memory'] 2.8 ms
[PASS] (§3) unified latency (20 each, loopback) :: MCP tools/list avg=14.51 ms p95=18.01 ms; REST /health avg=13.61 ms p95=22.76 ms
~~~

优缺点：

- 优点：单一监听/端口（可沿用 7801）；单进程单事件循环，REST handler 直接 `await service.dispatch(...)`（不再需要 `run_coroutine_threadsafe` 跨线程跳转）；MCP 与 REST 共用同一套认证中间件/身份解析/限流/请求体上限；部署与客户端配置最简单（一个 base URL，MCP 在 `http://127.0.0.1:7801/mcp`，REST 在 `http://127.0.0.1:7801/page/external/...`）。
- 缺点：需要把上游 stdlib 路由迁成 ASGI 路由（保真错误 JSON 形状、OPTIONS、请求体上限/413 vs 上游 400 request_too_large、90s 超时语义等）；本 spike 的 REST 只是 stub，**真实 `ExternalApiService` 端到端尚未实测**；新增 uvicorn/starlette 运行时依赖（mcp 已传递依赖）；父 lifespan 必须手动接线。

**(b) 独立端口并行（已实测，REST 为 stdlib stub）**

命令：`& $py run_server.py --mode split --rest-port 7801 --mcp-port 7802 --token spike-secret-token`

实现（`run_server.py`）：后台 daemon 线程跑 stdlib `ThreadingHTTPServer`（REST stub，形状/前缀同上游），主线程 `uvicorn.run` 跑 MCP app（`build_mcp_only_app`）。

实测输出摘录：

~~~text
[PASS] (§3) split stdlib REST + uvicorn MCP servers started :: rest_port=43559 mcp_port=43560 startup=901.8 ms
[PASS] (§3) split: REST GET /page/external/health on rest port (stdlib server) :: HTTP 200 {"status": "ok", "service": "livingmemory-rest-stub", "vector": "disabled"} 15.1 ms
[PASS] (§3) split: REST without token -> 401 (stdlib handler auth) :: HTTP 401
[PASS] (§3) split: REST POST /page/external/recall on rest port :: HTTP 200 {"status": "ok", "query": "split recall", "degraded": true, "results": []} 13.0 ms
[PASS] (§3) split: MCP tools/list on mcp port (independent uvicorn) :: HTTP 200 names=['health_check', 'search_memory'] 4.0 ms
~~~

优缺点：

- 优点：上游 `external_api_server.py` 几乎可以原样保留（迁移风险最低，可按 M2/M3 独立排期）；REST 与 MCP 故障隔离；spike 的双端口同进程已验证可并存。
- 缺点：两个监听端口（7801 + 例如 7802）与两套认证代码（必须保证 token 语义/错误体一致）；REST 仍需线程→主循环的 `run_coroutine_threadsafe` 桥接（本 spike 的 REST stub 是同步的，未实测这一跳）；对外文档要写两个地址；「单实例权威」需要两边共享同一服务对象与身份层（同进程可行，跨进程则不可）。

**推荐**：目标形态选 **(a) 统一 ASGI 单端口（127.0.0.1:7801）**，沿用旧 REST 路径前缀 `/page/external/*` 并新增 `/mcp`；原因：与「单实例权威、双入口共用 Ports/身份层」一致，单一认证实现，去掉跨线程跳转。前提是 M3 安排把 `ExternalApiService` 的真实 REST 路由迁到 ASGI 并用真实 service 补端到端测试（spike 已验证挂载机制，未验证真实业务路由）。**过渡兜底**：若 M3 不想同时改 REST，可先用 (b)（7801 REST 原样 + 7802 MCP），等 REST 迁 ASGI 后再并到 (a)。标注：两种方案的「MCP+HTTP 同进程共存」已实测；「真实 `ExternalApiService` 经由 ASGI 分发」仅分析、未实测。

### 项 4：stdio bridge 共存（两方案均实测）

上游现状（读 `scripts/memory_mcp_server.py` 代码分析）：零依赖（stdlib `urllib.request`），`PROTOCOL_VERSION = "2024-11-05"`、`SERVER_NAME = "livingmemory-memory"`；3 个工具：`search_memory`→`POST /recall`、`save_memory`→`POST /memories`、`list_personas`→`GET /personas`；环境变量 `LIVINGMEMORY_API_BASE` / `LIVINGMEMORY_API_KEY`（Bearer），30s 超时；stdout 只写 JSON-RPC，stderr 写诊断；initialize 响应回显 `params.get("protocolVersion")`。

**方案 1：保留旧零依赖 bridge，转发到权威 HTTP 服务（实测，只读运行 worktree 的 `scripts/memory_mcp_server.py`；env 指向 unified 的 REST stub）**

~~~text
--- §4 option 1: upstream zero-dependency stdio bridge (read-only run) ---
[PASS] (§4) upstream stdio bridge reachable by SDK 2.3.0 Client mode='auto' (discover rejected -> legacy fallback) :: protocol_version=2025-11-25 (bridge echoes the client's offered handshake version; its source pins 2024-11-05) connect=121.2 ms names=['list_personas', 'save_memory', 'search_memory']
[PASS] (§4) upstream stdio bridge forwards search_memory to authoritative REST /recall :: result={"content": [{"type": "text", "text": "{\"status\": \"ok\", \"query\": \"legacy bridge to rest\", \"degraded\": true, \"results\": []}"}], "is_error": false, "result_type": "complete"}
~~~

观察：SDK `Client(mode="auto")` 对 `server/discover` 的探测被旧 bridge 以 JSON-RPC 错误拒绝后**回退到 legacy initialize 成功**；注意旧 bridge 把 SDK 2.3.0 客户端 offer 的 `2025-11-25` 原样回显（源码按 2024-11-05 编写、并未实现 2025-11-25 的新特性）→ 兼容旧客户端够用，但不要依赖它提供 modern 协议能力。

**方案 2：SDK stdio 薄代理（`MCPServer.run(transport="stdio")`），工具转发权威 HTTP REST（实测）**

文件：`spikes/mcp_sdk_v2/stdio_wrapper.py`（2 个工具 `search_memory` / `health_check`，用 `asyncio.to_thread(urllib...)` 转发 `LM_SPIKE_REST_BASE` 的 `/page/external/recall` 与 `/health`）。验证：SDK `Client(StdioServerParameters(command=PY, args=[stdio_wrapper.py], env=...), mode="auto")`。

~~~text
=== §4 stdio coexistence: SDK stdio thin proxy -> authoritative REST ===
[PASS] (§4) SDK stdio proxy (MCPServer.run(transport='stdio')) connects and lists 2 tools :: protocol_version=2026-07-28 connect(stdio spawn+handshake)=679.0 ms names=['health_check', 'search_memory']
[PASS] (§4) SDK stdio proxy tools/call forwards to authoritative HTTP REST :: health={"meta": {"io.modelcontextprotocol/serverInfo": {"name": "livingmemory-stdio-spike", "version": "0.0.1"}}, "content": [{"type": "text", "text": "{\"status\": \"ok\", \"service\": \"livingmemory-rest-s... search={"meta": {...}, "content": [{"type": "text", "text": "{\"status\": \"ok\", \"query\": \"stdio to rest\", \"degraded\": true, ...
~~~

结论：

- 新架构下 **stdio 只作为可选薄代理**，绝不能每客户端起完整实例（architecture.md 第 85 行「单实例权威」）。
- **M3 推荐**：若需要 stdio 客户端支持，用 **SDK stdio 薄代理**复用同一份工具定义/参数校验，并转发到权威 HTTP 服务；它自动获得 2026-07-28 协商、错误处理、schema 生成，避免与 HTTP MCP 工具定义漂移。
- **旧零依赖 bridge** 保留价值：宿主零依赖即可运行（如不能安装 mcp 的环境）、极简；定位为过渡/兜底，文档标注协议 2024-11-05 且只回显 offer 版本；等 stdio 入口稳定后可标 deprecated。
- 注意：SDK stdio 薄代理要求客户端环境能运行 `mcp==2.3.0`（或其启动器）；旧 bridge 无此要求（实测 spawn+handshake：SDK 版约 679 ms 含 Python+mcp 导入；旧 bridge 约 121 ms）。

### 项 5：Origin 校验（SDK 内置；实测 + 少量代码分析）

读 SDK：`mcp\server\transport_security.py:20`（`TransportSecuritySettings`：`enable_dns_rebinding_protection`、`allowed_hosts`、`allowed_origins`）与 :43（`TransportSecurityMiddleware`）。legacy 的 `StreamableHTTPServerTransport` 和 modern 的 `handle_modern_request` 都调用 `validate_request()`：POST 一律要求 Content-Type 以 `application/json` 开头（否则 400）；开启保护时 Host 不在 `allowed_hosts` → 421 Invalid Host header；Origin 存在且不在 `allowed_origins` → 403 Invalid Origin header；**Origin 缺失 → 放行**（非浏览器/同源客户端正常）；支持 `host:*` / `http://127.0.0.1:*` 端口通配。

spike 在 `build_mcp_only_app` / `build_unified_app` 中**显式**传：

~~~python
TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
    allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
)
~~~

实测输出摘录：

~~~text
--- §5 Origin / Host validation ---
[PASS] (§5) no Origin header -> accepted (same-origin/non-browser client) :: HTTP 200
[PASS] (§5) allowed Origin http://127.0.0.1:<port> -> accepted :: HTTP 200
[PASS] (§5) malicious Origin http://evil.example -> rejected 403 by SDK :: HTTP 403 body=Invalid Origin header
[PASS] (§5) Origin http://127.0.0.1:9999 accepted via wildcard-port allowed_origins (note for M3) :: HTTP 200 (SDK wildcard 'http://127.0.0.1:*' matches any loopback port; pin exact origins if undesired)
[PASS] (§5) malicious Host: evil.example -> rejected 421 by SDK :: HTTP 421 body=Invalid Host header
~~~

代码分析注意点（**仅分析，未在本机以非 loopback 方式实测**）：

- `MCPServer.streamable_http_app(transport_security=None, host=...)` 仅当 `host in ("127.0.0.1", "localhost", "::1")` 时自动开启保护并填默认 allowlist；若 `host="0.0.0.0"` 且未显式传 settings，则中间件默认 `enable_dns_rebinding_protection=False`（`transport_security.py` 构造函数）→ 没有 Origin/Host 防护。**M3 必须显式传 TransportSecuritySettings**，不要依赖 host 推断。
- `allowed_origins` 的端口通配会把任意 loopback 端口都视为可信 Origin（实测 127.0.0.1:9999 被放行）；如果希望只允许固定前端/插件 origin，应写精确列表或收紧策略（M3 决策）。
- 结论：**无需在 ASGI 层自写 Origin 校验**；使用 SDK 内置并显式配置即可。spike 的 Bearer 中间件在最外层（先 401 后 Origin 403），顺序对安全无损但错误码优先级需在 M3 文档里固定。

### 项 6：Token 认证 + 工具发现与调用（实测）

实现：`spike_app.py:108` 的纯 ASGI `BearerTokenMiddleware`（`hmac.compare_digest` 常量时间比较；无/错 Authorization → 401 JSON + `WWW-Authenticate: Bearer realm="livingmemory-mcp"`；保护前缀可配，unified 模式同时保护 `/mcp` 与 `/page/external`，默认仅 `/mcp`）。SDK 自带 `AuthSettings`（`mcp\server\auth\settings.py`）与 `TokenVerifier`/`BearerAuthBackend`/`RequireAuthMiddleware` 是 OAuth resource-server 形态（`AuthSettings` 要求 `issuer_url`、`resource_server_url` 等），不适合本地静态 API key ⇒ 自写中间件（保留 SDK 路径作为未来 OAuth 选项）。

最小工具注册（`spike_app.py:46`）：`@server.tool()` 注册 `search_memory(query: str, k: int = 5)` 与 `health_check()`，异步函数，返回 dict（SDK 自动生成 inputSchema + structuredContent + text content）。

实测输出摘录：

~~~text
--- §6 Bearer token auth ---
[PASS] (§6) no Authorization -> 401 with WWW-Authenticate :: HTTP 401 WWW-Authenticate='Bearer realm="livingmemory-mcp"' body={"error":"unauthorized","message":"Missing or invalid Bearer token"}
[PASS] (§6) wrong Bearer token -> 401 :: HTTP 401
[PASS] (§6) correct Bearer token -> tools/list returns 2 tools :: HTTP 200 names=['health_check', 'search_memory'] 16.2 ms
[PASS] (§6) correct Bearer token -> tools/call search_memory returns stub result :: HTTP 200 {"content": [{"text": "{\n \"query\": \"token ok\", \"k\": 1, \"degraded\": true, ...}", "type": "text"}], "isError": false, "structuredC... 15.7 ms
[PASS] (§6) SDK client without token is rejected :: MCPError: Server returned an error response
~~~

工具发现/调用响应要点：

- `tools/list` 结果形如 `{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"search_memory","description":"...","inputSchema":{"properties":{"query":{"title":"Query","type":"string"},"k":{"default":5,"title":"K","type":"integer"}},"required":["query"],"type":"object",...}},{"name":"health_check",...}]}}`（实测 names 排序后 `['health_check','search_memory']`）。
- `tools/call` 结果：`result.content[0] = {"type":"text","text":"<JSON 字符串>"}` 且 `result.structuredContent = {...}`，`isError=false`。
- 认证与协议版本互不影响：带 token 的 legacy（`MCP-Protocol-Version: 2025-11-25` / 2025-06-18）与 modern（`2026-07-28`）请求都通过；未带 token 时无论 legacy/modern 都由中间件先 401。

**M3 安全提醒**：spike 的 token 是硬编码共享密钥（`LM_SPIKE_TOKEN`，默认值仅用于 spike）；生产必须按 identity-and-permission.md 做 token 哈希查表 → `AgentIdentity{agent_id, grants, limits}` + 限流 + 审计；无凭据一律拒（loopback 不免认证）；不得把 token 写进日志；工具内的 scope/space 参数只作意图，不作权限（ADR-003）。

## 5. Data Integrity

- 无任何持久化写入：spike 无数据库、无存储、无文件落盘数据；两个工具都返回固定 stub 数据（`degraded=true`、`vector=disabled`），REST stub 返回空结果列表。
- 未修改 `livingmemory/ports/**` 或任何契约/上游文件；`livingmemory/**` 保持原样。只读引用了 `livingmemory/ports/**`（grep）、`docs/standalone/*.md`、上游 `reference/.../core/external_api_server.py`、`scripts/memory_mcp_server.py`。
- worktree 内只新增：`spikes/mcp_sdk_v2/` 与 `docs/standalone/spikes/MCP-SDK-v2-Spike.md`（`git status --short` 在写报告前实测只有 `?? spikes/`；写报告后应多出 `?? docs/standalone/spikes/`）。未执行 `git add/commit`。
- 临时产物：`verify.py` 每次运行在 spike 目录写 `_server_<mode>.{out,err}.log`（调试日志，含路径/端口/Origin 拒绝日志，不含 token）；最终留档 `verify_last_run.txt`（不含 token 明文，401 请求只带缺失/错误 token 字面量）。venv 位于 `D:\SQM\desktop\gowork\LM-MCP\.venvs\lm-mcp-spike`（worktree 外，任务指定位置）。

## 6. Performance

均为本机（Windows 11, Python 3.14.2, loopback 127.0.0.1）粗测，**不是压测/容量结论**。

**启动耗时（Popen 子进程 → TCP 端口可连接；含 Python 解释器启动 + 导入依赖 + uvicorn 监听）**

| 模式 | 实测（最近一次运行） | 备注 |
| --- | --- | --- |
| mcp-only（uvicorn） | 893.4 ms | 历次 883–915 ms |
| unified（uvicorn 同端口 REST+MCP） | 898.1 ms | 与 mcp-only 基本同量级 |
| split（stdlib REST 线程 + uvicorn MCP） | 901.8 ms | 端口轮询间隔 30 ms，含少量测量误差 |
| 单独冷导入 spike 依赖（`mcp.server.mcpserver` + `transport_security` + `uvicorn` + `starlette`，子进程） | 703.6 ms | 常驻进程内导入 551.5 ms |

**请求延迟（每次 `http.client` 新建 TCP 连接，n=20 顺序单并发，loopback）**

| 场景 | min | avg | p95 | max |
| --- | --- | --- | --- | --- |
| mcp-only，legacy `tools/list`（stateless + JSON） | 14.03 ms | 15.40 ms | 16.82 ms | 17.10 ms |
| unified，MCP `tools/list`（同上，同端口） | — | 14.51 ms | 18.01 ms | — |
| unified，REST `GET /page/external/health` | — | 13.61 ms | 22.76 ms | — |
| SDK `Client` 连接（服务端已在运行） | — | 5.0 ms（legacy）/ 2.4 ms（auto→2026-07-28） | — | — |

**stdio 启动/握手**

| 方案 | 实测 |
| --- | --- |
| SDK stdio 薄代理（`MCPServer.run(transport="stdio")`；含子进程 Python + 导入 mcp）spawn→协议就绪 | 约 679 ms（历次 645–685 ms） |
| 上游零依赖 bridge（stdlib only）spawn→握手完成 | 约 121 ms |

说明：延迟包含每请求新建 TCP 连接的开销与 Windows 计时粒度（多轮间 avg 在 9–16 ms 波动），仅用于判断量级（~10–20 ms/请求）；真实工具会叠加 Port/数据库耗时，需在 M3 用真实实现复测。

## 7. Assumptions

1. M3 的服务进程形态为 asyncio（uvicorn/Starlette）承载 MCP 与（推荐的）REST；若坚持保留 stdlib REST 线程，则走 split 过渡形态，并接受跨线程 `run_coroutine_threadsafe` 桥接。
2. 目标客户端支持 Streamable HTTP（SDK 2.x 或兼容 2026-07-28 / legacy 2025 handshake）；SSE-only 极老客户端不在本次范围（SDK 有 `sse_app` 但未验证）。
3. Token 为本地静态共享密钥（Bearer），延续上游 `external_api_keys` 语义；若未来采用 OAuth，SDK 内置 `AuthSettings` + `TokenVerifier` 路线可另做 spike。
4. 选择 `json_response=True`（单 JSON 响应）而非 SSE 响应流作为默认最小验证形态；SSE 模式未实测，切换只需改一个参数（`--sse`）。
5. 「unified」方案假定 M3 可将真实 REST 路由迁入 ASGI，并接受在 ASGI 层对齐上游 stdlib 的错误形状/大小限制/超时语义；spike 仅以 stub 形状验证了 MCP 与 REST 共存于同一端口/中间件的机制。
6. 端口 7801/7802 取自上游默认值与惯用递增；spike 验证全部使用随机空闲端口，不占用 7801/7802。
7. Origin 策略的合法来源假定为本机 loopback（127.0.0.1/localhost/[::1]）上的前端/工具；对外暴露场景需要重新设计 allowed_hosts/allowed_origins/TLS/反代。
8. 依赖安装假定可访问 PyPI（或镜像）且能清空本机失效代理（%HTTP_PROXY/HTTPS_PROXY` 指向 127.0.0.1:3067 未监听会 ProxyError）；本次用清华镜像安装成功。

## 8. Blockers / Risks

无硬阻塞：6 项全部完成，`verify.py` 51/51 PASS（退出码 0）。风险与未完成项：

1. **真实业务端到端未实测（中）**：unified/split 的 REST 均为 stub；真实 `ExternalApiService.dispatch` 迁入 ASGI（或保留 stdlib）需要在 M3 首个切片补真实端口级端到端测试，特别注意上游错误形状（`{"status":"error","code":...}`）、请求体超限上游返回 400 `request_too_large` 而 SDK/常见 ASGI 习惯 413、90s 超时、OPTIONS、`/page/external` 前缀。
2. **SDK 默认值陷阱（中）**：`streamable_http_app` 默认 `stateless_http=False`（有状态，发 `Mcp-Session-Id`、无 session 的 tools/list 被 400 拒）与 `json_response=False`（SSE）。若 M3 漏传会违背 ADR-002；代码评审/测试应断言响应无 `Mcp-Session-Id` 且 Content-Type 为 `application/json`。
3. **Origin 保护依赖显式配置（中）**：仅 `host` 为 loopback 字符串时 SDK 才自动开启；`host="0.0.0.0"` 默认关闭（代码分析）。M3 必须显式传 `TransportSecuritySettings`；`allowed_origins` 的端口通配（`http://127.0.0.1:*`）会放行任意 loopback 端口的 Origin，若需严格来源应钉死精确 origin；Origin 缺失放行属 SDK/规范行为。
4. **认证只是占位（高，生产前必须替换）**：静态共享密钥 `hmac.compare_digest` 不含 token 哈希存储、grants、限流、审计、AgentIdentity 注入；401 是唯一拒绝形态（尚无 403 权限拒绝路径）。中间件为纯 ASGI 且位于 SDK 路由最外层（先 401 后 SDK 的 403/421），M3 需保持该顺序并固化错误体约定。
5. **Mount 子应用陷阱（低）**：Starlette `Mount` 子应用不会自动跑其 lifespan；spike 采用「复用 `mcp_app.routes` + 父 lifespan 显式进入 `mcp_app.router.lifespan_context(mcp_app)`」并实测可用，但若 M3 改成 Mount 方式需重新验证（否则会报 session manager task group 未初始化）。
6. **SDK 依赖面较大（低-中）**：`mcp==2.3.0` 带来 starlette、uvicorn、httpx2/httpcore2、sse-starlette、pyjwt+cryptography、jsonschema、opentelemetry-api、python-multipart、pywin32 等；与 ADR-020 声明一致但需在 pyproject/requirements 中显式锁定（uvicorn/starlette 虽为传递依赖，建议显式声明，避免上游改依赖时被动）。
7. **stdio 方案选择（低）**：旧零依赖 bridge 只回显 offer 版本（实测对 SDK 2.3.0 offer 回 2025-11-25，源码按 2024-11-05 写）——兼容 legacy 客户端可用但不要宣称 modern 支持；SDK stdio 薄代理需要客户端环境有 mcp 依赖且启动更慢（~679 ms vs ~121 ms）。M3 需在 README 标注两者定位，避免用户混用。
8. **未验证项（低）**：SSE 响应流（`json_response=False` / `sse_app`）、SDK OAuth auth 路径、并发/长时间空闲会话、非 loopback 绑定与真实 `Host` 头、真实 `ExternalApiService`、Windows 服务化/信号处理下的优雅退出（verify 用 terminate 杀进程）。
9. **验证脚本控制台噪声（低）**：Windows PowerShell 5.1 下 stdio 子进程的 stderr 日志会以 NativeCommandError 文本显示，但不影响 verify 退出码（最终实测 EXIT=0）。

## M3 实施建议清单

### A. SDK 用法（实测可用的最小骨架）

- 服务端：`from mcp.server.mcpserver import MCPServer`；`server = MCPServer(name="livingmemory", version=..., instructions=...)`；`@server.tool()` 注册异步工具；返回 pydantic model/dict（自动 content + structuredContent），工具异常转 MCP tool error（`isError`）。
- 参数：`server.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True, transport_security=TransportSecuritySettings(...), host="127.0.0.1", max_request_body_size=...)`；**不要**用默认 `stateless_http`（ADR-002）；统一 ASGI 时复用 `mcp_app.routes` 并以父 `lifespan` 进入 `mcp_app.router.lifespan_context(mcp_app)`（spike_app.py:180）。
- 运行方式：`uvicorn.run(app, host="127.0.0.1", port=7801, ...)`；不要把 uvicorn 的 `Server.serve()` 忘掉 `await`/改用 `uvicorn.run`（本次踩过）。
- 可选的 legacy 兼容：SDK 自动 dual-era；无需额外代码。若要限制 legacy 客户端，需在文档/配置层决定（SDK 默认接受 2024-11-05…2025-11-25 握手）。
- 可选 stdio 薄代理：单独入口模块用 `server.run(transport="stdio")`（默认），工具实现转发权威 HTTP（复用同一份工具定义/校验，避免 schema 漂移）；旧零依赖 bridge 定位过渡兜底。
- 客户端测试：`from mcp import Client`，用 `httpx2.AsyncClient(headers={"Authorization": "Bearer ..."})` + `streamable_http_client(url, http_client=hc)` 传给 `Client(transport, mode="auto")`；stdio 用 `Client(StdioServerParameters(command=..., args=[...], env=...))`。
- 检查 Content-Type 与头：POST 需 `application/json` + `Accept` 含 application/json 或 text/event-stream；modern 请求需 `MCP-Protocol-Version: 2026-07-28`、`Mcp-Method`、`Mcp-Name`（tools/call）与 `params._meta` 信封键 `io.modelcontextprotocol/protocolVersion` / `io.modelcontextprotocol/clientCapabilities`。

### B. 必须自补的安全件

1. **认证/身份中间件（纯 ASGI，位于 SDK 路由外层）**：Authorization: Bearer → token 哈希查表 → `AgentIdentityResolver.resolve()` → 注入 scope/contextvar → `AgentIdentity{agent_id, grants, limits}`；无/错凭据 401 + `WWW-Authenticate: Bearer`；不因 loopback 免认证；限流、审计、令牌撤销；错误体 generic；日志脱敏。spike 的 `BearerTokenMiddleware`（spike_app.py:108）可直接演进。
2. **显式 DNS-rebinding 配置**：始终传 `TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=[...], allowed_origins=[...])`；不要把 `host` 留给默认推断（`0.0.0.0` 默认关闭）；按部署钉死 allowed_hosts（host:port）与 allowed_origins（尽量不用端口通配，或明确记录「任意 loopback 端口都可信」的取舍）；保留 Origin 缺失放行语义并理解其适用范围。
3. **会话与状态**：`stateless_http=True`（ADR-002）；禁止启用有状态 `Mcp-Session-Id` 路径（如未来需要，另立 ADR）；不实现/不依赖 `event_store` 断线恢复。
4. **输入与资源限制**：请求体大小上限（SDK `max_request_body_size` 默认 4 MiB；REST 侧与之对齐并保留上游错误形状）；工具参数校验（Pydantic/函数签名）+ 业务限制（如 k∈1..20、文本长度）；工具执行超时与并发限制；输出大小上限。
5. **工具权限语义**：scope/space 参数只作目标空间意图，必须落在 `AgentIdentity.grants` 内（ADR-003）；MCP 工具层与 REST 层共用同一权限判定（唯一权威），不信任客户端传的身份字段。
6. **传输/部署**：只监听 `127.0.0.1` 或按需 TLS 反代；反代场景显式配置 allowed_hosts/allowed_origins 且不盲目信任 X-Forwarded-*；错误响应不泄露内部路径/堆栈。

### C. 依赖声明（实测安装环境：Python 3.14.2，2026-12-18，`pip install mcp==2.3.0 mcp-types==2.3.0` 经清华镜像成功）

直接声明（核心）：

- `mcp==2.3.0`
- `mcp-types==2.3.0`
- `pydantic>=2.12.0`（实测装到 2.14.4；ADR-020 下限）
- `anyio>=4.10.0`（Python≥3.14；实测 4.16.0）
- `httpx2>=2.10.0`（实测 2.18.1；mcp 客户端 HTTP 传输，注意不是 httpx）
- `pyjwt[crypto]>=2.10.1`（实测 pyjwt 2.15.1 + cryptography 51.0.1）
- `jsonschema>=4.20.0`（实测 4.26.0）
- `opentelemetry-api>=1.28.0`（实测 1.46.2）
- **建议显式声明**（目前是 mcp 的传递依赖，但我们要直接 import uvicorn/starlette）：`uvicorn>=0.31.1`（实测 0.58.0）、`starlette>=...`（实测 1.10.0）

其余由 pip 解析出的传递依赖（实测版本，供锁文件对照）：`httpcore2 2.18.1`、`sse-starlette 4.0.1`、`python-multipart 0.0.36`、`pydantic-core 2.50.5`、`annotated-types 0.8.0`、`typing-inspection 0.4.5`、`typing-extensions 4.16.0`、`attrs 26.1.0`、`referencing 0.37.0`、`rpds-py 2026.9.1`、`jsonschema-specifications 2025.9.1`、`h11 0.16.0`、`idna 3.22`、`click 8.5.1`、`cffi 2.1.1`、`pycparser 3.12`、`pywin32 312`、`truststore 0.10.5`。

安装提示：本机默认代理 `127.0.0.1:3067` 可能未监听，pip 前先清 `HTTP_PROXY/HTTPS_PROXY/NO_PROXY`；必要时用镜像 `https://pypi.tuna.tsinghua.edu.cn/simple`（本次成功）或 `https://pypi.org/simple`。
