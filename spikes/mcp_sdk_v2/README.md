# MCP SDK v2 Spike (M1, 独立技术预研)

**目的**：用最小可运行代码验证 `mcp==2.3.0` / `mcp-types==2.3.0` 在 LivingMemory 独立服务中的 6 个技术点：SDK API 形态与协议版本（2026-07-28 是否原生支持）、Streamable HTTP 挂载、与现有 HTTP API 共存（同端口 unified / 独立端口 split）、stdio bridge 共存、Origin/Host DNS-rebinding 校验、Bearer token 认证 + 工具发现调用。

**非目标**：这不是正式 MCP Server；工具全部是 stub（`degraded=true` / `vector=disabled`），没有接 `livingmemory/ports`、没有存储、没有身份/grants。不要在本目录之外引用它。

对应报告：`docs/standalone/spikes/MCP-SDK-v2-Spike.md`

## 环境

- 独立 venv：`D:\SQM\desktop\gowork\LM-MCP\.venvs\lm-mcp-spike`
- Python: 3.14.2（`D:\SQM\desktop\gowork\LM-MCP\.venvs\lm-mcp-spike\Scripts\python.exe`）
- 依赖：`mcp==2.3.0`、`mcp-types==2.3.0`（本机安装通过清华 PyPI 镜像，已装入上述 venv）

重建 venv（PowerShell）：

```powershell
$env:HTTP_PROXY=''; $env:HTTPS_PROXY=''; $env:NO_PROXY='*'
& 'C:\Users\Su-Qi\AppData\Local\Programs\Python\Python314\python.exe' -m venv 'D:\SQM\desktop\gowork\LM-MCP\.venvs\lm-mcp-spike'
& 'D:\SQM\desktop\gowork\LM-MCP\.venvs\lm-mcp-spike\Scripts\python.exe' -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple 'mcp==2.3.0' 'mcp-types==2.3.0'
```

## 文件

| 文件 | 作用 |
| --- | --- |
| `spike_app.py` | 核心：`MCPServer`（2 个工具 `search_memory`、`health_check`）、`TransportSecuritySettings`、纯 ASGI `BearerTokenMiddleware`、`build_mcp_only_app()`、`build_unified_app()` |
| `run_server.py` | 启动器：`--mode mcp|unified|split`，可选 `--stateful`（SDK 默认有状态）/ `--sse`（SSE 响应流）；`split` 模式内置 stdlib `ThreadingHTTPServer` REST stub |
| `stdio_wrapper.py` | SDK stdio 薄代理（`MCPServer.run(transport="stdio")`），工具转发到权威 REST（`LM_SPIKE_REST_BASE` / `LM_SPIKE_TOKEN`） |
| `verify.py` | 一键可复现验证脚本（51 个检查，[PASS]/[FAIL] + 证据；失败退出码 1） |
| `verify_last_run.txt` | 最近一次 `verify.py` 的完整输出（51/51 PASS 留档） |

## 运行验证（推荐）

```powershell
$env:HTTP_PROXY=''; $env:HTTPS_PROXY=''; $env:NO_PROXY='*'
$env:PYTHONIOENCODING='utf-8'
Set-Location -LiteralPath 'D:\SQM\desktop\gowork\LM-MCP\wt-mcp-spike\spikes\mcp_sdk_v2'
& 'D:\SQM\desktop\gowork\LM-MCP\.venvs\lm-mcp-spike\Scripts\python.exe' verify.py
```

预期最后一行：`total=51 passed=51 failed=0`，退出码 0。

脚本会在本目录生成 `_server_<mode>.{out,err}.log`（子进程 stdout/stderr 调试日志，可忽略/清理）；端口用随机空闲端口，不会占用 7801/7802。`verify.py` 会只读运行 worktree 里的 `scripts/memory_mcp_server.py`（上游零依赖 stdio bridge）以对比方案。

## 手动运行 server

```powershell
$env:HTTP_PROXY=''; $env:HTTPS_PROXY=''; $env:NO_PROXY='*'
$py = 'D:\SQM\desktop\gowork\LM-MCP\.venvs\lm-mcp-spike\Scripts\python.exe'
Set-Location -LiteralPath 'D:\SQM\desktop\gowork\LM-MCP\wt-mcp-spike\spikes\mcp_sdk_v2'

# 1) 仅 MCP（Streamable HTTP，stateless + JSON 响应）
& $py run_server.py --mode mcp --port 7801 --token spike-secret-token

# 2) 统一入口：同一 ASGI 进程/端口同时提供 REST stub (/page/external/*) 与 MCP (/mcp)
& $py run_server.py --mode unified --port 7801 --token spike-secret-token

# 3) 双端口：stdlib ThreadingHTTPServer REST (7801) + uvicorn MCP (7802)
& $py run_server.py --mode split --rest-port 7801 --mcp-port 7802 --token spike-secret-token

# 4) SDK 默认（有状态，会发 Mcp-Session-Id）的对比实验
& $py run_server.py --mode mcp --port 7801 --stateful --token spike-secret-token
```

### 手工请求示例（PowerShell + python 一行）

```powershell
& $py -c "import http.client,json; c=http.client.HTTPConnection('127.0.0.1',7801,timeout=10); body=json.dumps({'jsonrpc':'2.0','id':1,'method':'tools/list','params':{}}); c.request('POST','/mcp',body=body,headers={'Authorization':'Bearer spike-secret-token','Content-Type':'application/json','Accept':'application/json, text/event-stream','MCP-Protocol-Version':'2025-11-25'}); r=c.getresponse(); print(r.status, r.read().decode('utf-8')[:600])"
```

不带 `Authorization` 应得到 `401`；带 `Origin: http://evil.example` 应得到 `403 Invalid Origin header`；`Host: evil.example` 应得到 `421 Invalid Host header`。

2026-07-28（modern，无 initialize、无会话）请求需要在 body 的 `params._meta` 带 `io.modelcontextprotocol/protocolVersion` 与 `io.modelcontextprotocol/clientCapabilities`，并带 `MCP-Protocol-Version: 2026-07-28` + `Mcp-Method: <method>` 头（`tools/call` 还要 `Mcp-Name: <tool>`）；细节见 `verify.py` 的 `modern_headers()` / `modern_meta()`。

## 关键设计说明（与报告的对应）

- **stateless 而非 stateful**：ADR-002 要求无服务端会话状态，所以 `streamable_http_app(..., stateless_http=True, json_response=True)`。SDK 默认 `stateless_http=False`（会发 `Mcp-Session-Id`），spike 的 `--stateful` 探测已实测该差异。
- **Origin/Host 校验**：SDK 内置（`TransportSecuritySettings` + `TransportSecurityMiddleware`），由 `streamable_http_app(transport_security=...)` 传入；spike 显式开启（不依赖 host 自动推断），`allowed_origins` 用 `http://127.0.0.1:*` 形式（会匹配任意 loopback 端口，报告里列为 M3 收紧项）。
- **Bearer 认证**：SDK 内置 auth 是 OAuth resource-server 形态（`AuthSettings` 需要 `issuer_url`/`resource_server_url`），不适合静态 API token，故 `BearerTokenMiddleware` 为纯 ASGI 中间件，unified 模式下同时保护 `/mcp` 与 `/page/external`。仅常量时间比较，不是身份系统。
- **unified 同端口**：复用 `mcp_app.routes` 到父 Starlette 应用，并在父 `lifespan` 里显式进入 `mcp_app.router.lifespan_context(mcp_app)`（Starlette 子应用被 Mount 时不自动执行子应用 lifespan；spike 未采用 Mount 方式）。
- **split 双端口**：`ThreadingHTTPServer` 在后台线程（`daemon=True`）提供 REST stub，主线程 `uvicorn.run` 提供 MCP。
- **stdio**：`stdio_wrapper.py` 用 `MCPServer.run(transport="stdio")`（默认），工具转发权威 HTTP REST；上游零依赖 bridge 也可被 SDK 2.3.0 Client 以 legacy 回退方式连接（见 verify 输出 §4 option 1）。
