# 部署（standalone MCP 服务）

本文件覆盖独立版 LivingMemory MCP 的两种跑法、环境变量、Docker、
反向代理与 token 提示、备份。许可证 AGPL-3.0；通过网络提供本服务时
须向使用者提供源码，源码地址：
<https://github.com/Su-Qingmu/livingmemory-mcp>（见仓库 `LICENSE` / `NOTICE`）。

> 现状说明（2026-12-25）：`livingmemory/mcp_server.py` 提供 stdio 与
> Streamable HTTP 两种传输（`--transport`）。Dashboard 是可挂载的
> ASGI app（`livingmemory/dashboard.py`），尚未挂进 HTTP app，
> 整合方式与鉴权注意事项见下文「Dashboard 挂载」。

## 前置

- Python 3.12（兼容下限；见 ADR-013/021）。
- 安装依赖：

```bash
pip install -r requirements.txt -r requirements-mcp.txt
```

- 数据文件：SQLite 数据库（`--db` / `LM_DB_PATH`）+ 同目录下的
  `vector/` 向量索引目录（启用 embedding 时）。两者一起备份、一起迁移。

## 跑法一：stdio（默认）

```bash
python -m livingmemory.mcp_server --db /path/to/memory.db
# 或
LM_DB_PATH=/path/to/memory.db python -m livingmemory.mcp_server
```

MCP 客户端配置示例（command/args 形式，各客户端字段名略有差异）：

```json
{
  "mcpServers": {
    "livingmemory": {
      "command": "python",
      "args": ["-m", "livingmemory.mcp_server", "--db", "/path/to/memory.db"],
      "env": { "LM_EMBEDDING_PROVIDER": "" }
    }
  }
}
```

注意（ADR-001）：stdio 是本地单操作者可信通道、无 token，每个客户端
进程都会打开同一数据库；多客户端并发写同一库不是设计目标。常驻
多客户端场景用下面的单实例 HTTP 服务。

工具均带 `namespace` 参数且 namespace 间隔离；遗留 AstrBot 图谱数据
以 `legacy:<umo>` 别名寻址。工具清单：remember / recall / search /
forget / list / stats。

## 跑法二：HTTP（Streamable HTTP + Bearer token）

先用 admin CLI 建 agent、授权 namespace、发 token（明文只打印一次，
库里只存 SHA-256 哈希）：

```bash
python -m livingmemory.mcp_server --db /path/to/memory.db \
  admin create-agent --agent-id agent-a
python -m livingmemory.mcp_server --db /path/to/memory.db \
  admin grant --agent-id agent-a --space shared --read --write
python -m livingmemory.mcp_server --db /path/to/memory.db \
  admin create-token --agent-id agent-a
# 撤销 / 查看：
python -m livingmemory.mcp_server --db /path/to/memory.db \
  admin revoke --token-id <token-id>
python -m livingmemory.mcp_server --db /path/to/memory.db admin list
```

启动（默认绑 `127.0.0.1:8000`，MCP 端点 `/mcp`，stateless + JSON
响应；每个请求须带 `Authorization: Bearer <token>`，namespace 必须在
token 的 grants 内、读写分别校验，另有 per-token 限流与 JSONL 审计
日志；`GET /health` 同样需要鉴权）：

```bash
python -m livingmemory.mcp_server --db /path/to/memory.db \
  --transport http --host 127.0.0.1 --port 8000
# 或全走环境变量：
LM_DB_PATH=/path/to/memory.db LM_TRANSPORT=http LM_PORT=8000 \
  python -m livingmemory.mcp_server
```

### Dashboard 挂载

`livingmemory/dashboard.py` 是纯 stdlib 渲染的只读页，无写端点
（非 GET/HEAD 一律 405），请求上下文只授予 `can_read`。挂载方式：

```python
from livingmemory.dashboard import create_dashboard_app

dashboard = create_dashboard_app(
    service,
    mount_path="/dashboard",
    # 多 token 场景必须传：按当前 token 的 grants 校验 namespace，
    # 否则任一有效 token 都能读任意 namespace（见下）。
    authorize=lambda namespace: namespace in readable_namespaces(),
)
# Starlette / FastAPI：
app.mount("/dashboard", dashboard)
# 裸 ASGI 路由：await dashboard(scope, receive, send)
# 非 ASGI 宿主：resp = await dashboard.handle("GET", "/dashboard",
#                                              "namespace=ns-a")
```

整合位置：挂在 `AuthMiddleware` 内侧（与 `/mcp` 同层路由分发），
这样 Bearer 校验与审计日志都覆盖它；但中间件的 grants 校验只针对
MCP `tools/call`，Dashboard 请求不会被它按 namespace 拦截，所以
必须用上面的 `authorize` 回调（读当前 identity 的 grants）补上，
或只允许运维 token 访问。`authorize` 返回 False 时 Dashboard 回 403。

路由（相对挂载点）：

| 路径 | 内容 |
| --- | --- |
| `/` | HTML 页：health、统计、按 namespace 的记忆列表、召回诊断表单 |
| `/health` | health JSON（不健康时 503） |
| `/api/stats?namespace=` | 计数 JSON（注意：stats 是全库计数，不按 namespace 过滤，响应带 `scope: "global"`）+ health |
| `/api/memories?namespace=&limit=&cursor=` | 记忆列表 JSON（limit 1–100） |
| `/api/recall?namespace=&q=&k=&route=` | 召回诊断 JSON：hits + 每条 route + route_stats（k 1–20，route ∈ hybrid/bm25/vector/graph） |

召回诊断走 `search` 且 `track_access=False`，看页面不会写库。
Dashboard 本身不做鉴权：它能看到记忆全文，必须与 HTTP 面其余部分
共用同一道 token / 反代门禁，禁止未鉴权绑公网。

## 环境变量

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `LM_DB_PATH` | 否 | SQLite 路径，默认 `livingmemory.db`（Docker 内默认 `/data/livingmemory.db`）；`--db` 优先 |
| `LM_TRANSPORT` | 否 | `stdio`（默认）或 `http`；`--transport` 优先 |
| `LM_HOST` | 否 | HTTP 绑定地址，默认 `127.0.0.1`；`--host` 优先 |
| `LM_PORT` | 否 | HTTP 端口，默认 `8000`；`--port` 优先 |
| `LM_AUDIT_LOG` | 否 | HTTP 审计日志 JSONL 路径，默认 `<db>.audit.jsonl` |
| `LM_EMBEDDING_PROVIDER` | 否 | `openai-compatible` 或 `hashing`；不设且无其他 embedding 变量 = BM25 + 图谱关键词路，health 报 `vector=disabled` |
| `LM_EMBEDDING_BASE_URL` | 用 OpenAI 兼容 provider 时必填 | embedding 服务 base URL；设了它且未设 PROVIDER 时默认按 `openai-compatible` 处理 |
| `LM_EMBEDDING_API_KEY` | 同上必填 | provider 密钥；只经环境注入，不要写进仓库或镜像 |
| `LM_EMBEDDING_MODEL` | 同上必填 | 模型名 |
| `LM_EMBEDDING_DIM` | 同上必填 | 向量维度（正整数）；`hashing` 时可选，默认 64 |
| `LM_EMBEDDING_TIMEOUT` | 否 | 请求超时秒数，默认 30 |
| `LM_EMBEDDING_QUERY_PREFIX` | 否 | 查询侧前缀（如部分模型的 instruction 前缀） |

半配置（缺任一必填项）启动即报错且报错不回显密钥值，这是预期行为
（ADR-016），不要靠删变量「降级」掩盖配置错误——要 BM25-only 就把
`LM_EMBEDDING_*` 全部不设。

换 embedding 模型 / 维度后旧向量索引与新模型不匹配，需要重建索引；
不要把不同维度的索引目录混用。

## Docker

仓库根目录 `Dockerfile`（`python:3.12-slim`，装
`requirements.txt` + `requirements-mcp.txt`，非 root 运行，
数据卷 `/data`，入口 `python -m livingmemory.mcp_server`）。
镜像只含 `livingmemory/` 包 + `LICENSE` / `NOTICE`，不含上游插件代码。

```bash
docker build -t livingmemory-mcp .
# stdio（默认）需要 -i 保持 stdin 打开：
docker run --rm -i -v livingmemory-data:/data livingmemory-mcp
# HTTP：容器内绑 0.0.0.0，宿主侧只发布到 127.0.0.1 再走反代；
# 先用 admin 子命令在卷里建 agent/token（见上文）：
docker run --rm -v livingmemory-data:/data \
  -p 127.0.0.1:8000:8000 \
  livingmemory-mcp --db /data/livingmemory.db \
  --transport http --host 0.0.0.0 --port 8000
# 带 embedding（密钥经 env 注入，不进镜像）：
docker run --rm -i -v livingmemory-data:/data \
  -e LM_EMBEDDING_BASE_URL=https://example.invalid/v1 \
  -e LM_EMBEDDING_API_KEY -e LM_EMBEDDING_MODEL=<model> \
  -e LM_EMBEDDING_DIM=<dim> \
  livingmemory-mcp
```

`-e LM_EMBEDDING_API_KEY`（不带值）从宿主环境透传，避免密钥出现在
命令行历史里。镜像声明 `EXPOSE 8000`（HTTP 模式端口）；默认命令
仍是 stdio，HTTP 靠上面的参数覆盖，不要把 `-p 8000:8000`（绑宿主
所有网卡）当默认发布方式。

## 反向代理与 token

- 服务本体只绑 `127.0.0.1`（或容器内网，宿主侧 `-p 127.0.0.1:...`
  发布），公网入口只走反向代理（nginx / Caddy 等）并在代理层终止
  TLS；不要把明文 HTTP 端口直接暴露到公网。
- 所有 HTTP 路由（`/mcp`、`/health`，以及挂载后的 Dashboard）共用
  `AuthMiddleware` 的 Bearer token 校验；token 由 admin CLI 生成、
  明文只显示一次、库里只存哈希，拿到后存进密钥管理，不要写进
  仓库、镜像或反代配置的明文版本库副本。轮换时先发新 token、
  客户端切换后再 `admin revoke` 旧的，避免中断。每个 agent 只
  grant 它需要的 namespace 与读写权限，不要图省事全开。
- Dashboard 是只读的，但能读记忆全文——「只读」不等于「可公开」，
  不要因为无写端点就免鉴权挂它。
- 反代透传 `Host` 并限制请求体大小；MCP Streamable HTTP 需要
  关闭响应缓冲（SSE 流式响应），具体指令按所用代理文档设置。
- 日志里不要记录 `Authorization` 头与记忆全文。

## 备份

备份对象：数据库文件 + 同目录 `vector/` 索引目录（若存在）。
SQLite 处于 WAL 模式时，直接 `cp` 主文件可能丢未 checkpoint 的数据，
用 SQLite 在线备份：

```bash
# 在线一致备份（服务运行中可执行）：
sqlite3 /path/to/memory.db ".backup /path/to/backup-$(date +%F).db"
# 或停服后整目录拷贝（含 -wal / -shm 与 vector/）：
cp -a /path/to/data-dir /path/to/backup-$(date +%F)
```

Docker 部署时备份卷内容即可：

```bash
docker run --rm -v livingmemory-data:/data -v "$PWD":/backup \
  python:3.12-slim sh -c \
  "cp -a /data/. /backup/livingmemory-backup-$(date +%F)/"
```

恢复 = 停服 → 把备份的 db 与 `vector/` 放回原位置 → 启动后先查
stats / health（`integrity` 应为 ok、计数与备份时一致）再接流量。
定期做恢复演练；只备份不验证等于没备份。

## 压测

```bash
python scripts/bench_standalone.py --count 500 --concurrency 16
python scripts/bench_standalone.py --count 100 --recall-count 200 --json
```

脚本走真实工具层（remember/recall 并发），默认用临时库、跑完删除；
`--db` 指定时写入该库（注意会污染其中的 `bench` namespace）。
未设 `LM_EMBEDDING_*` 时测的是 BM25-only 路径，输出会标明
`vector=disabled`。注意：store 只允许一个活跃写事务且不排队，
并发 remember 会抛 `TransactionBoundaryError`，所以脚本默认把写
串行化（延迟含锁排队），`--raw-writes` 可测原始并发失败率；
HTTP 层并发写同样会撞这个限制，整合时需要写队列或重试。

## Docker 镜像验证（2027-01-01 追加，P0）

`scripts/verify_standalone_docker.py`：有 docker CLI 的机器上真
`docker build` 并冒烟运行镜像入口；没有 docker 的机器上做等价验证
并明确标注「image NOT built」——解析 Dockerfile（COPY 源存在、入口
模块存在、上游插件树 core/storage/pages/main.py/logo.png 不进镜像），
按 COPY 清单组装镜像 `/app` 文件集，从组装目录以镜像入口启动：
admin CLI 建 agent/grant/token → HTTP 传输启动 → 带 token 的
`GET /health` 返回 ok。等价验证覆盖不了镜像内
`pip install -r requirements.txt -r requirements-mcp.txt`
（python:3.12-slim）这一步；该步由 CI Standalone workflow 在
3.12/3.14 上装同一组 requirements 覆盖。2027-01-01 本机无 docker
CLI（docker/podman/buildah/nerdctl 均不可用），等价验证通过，
**镜像未真 build**，待有 docker 的机器跑
`python scripts/verify_standalone_docker.py --require-docker` 补验。

## 独立版品牌标记（2027-01-01 追加，P0）

独立版使用自绘占位 logo：`docs/standalone/assets/livingmemory-mcp-logo.svg`
与 `livingmemory/brand.py`（Dashboard/设置页内联同一标记，AGPL-3.0）。
原项目名称、logo 与封面图归原作者 lxfight 所有，独立版 UI 不使用；
它们只出现在 README 下方复现的上游 README 段落中并已标注来源。
上游文件本身（`logo.png`、`docs/public/images/cover-*` 等）未改动。

## Embedding / 总结模型配置路径验证（2027-01-01 追加，P0）

无真实 key 时用本地 mock OpenAI 兼容服务走完整产品配置路径实测
（`tests_new/integration/test_mock_provider_config_e2e.py`）：
`lm-config.json` → `config.resolve`（来源标注）→ `apply_to_env` →
`LM_EMBEDDING_*`/`LM_SUMMARY_*` → `MemoryService.from_env` 向量路
remember/vector recall/stats，以及 `IngestionWorker(env=...)`
摄入抽取落记忆；mock 服务端核对了 `/embeddings` 与
`/chat/completions` 的模型名与 Authorization 头。半配置
（缺 key/model/dim）启动即报错、不静默降级；完全不配则 BM25-only。

**真实模型未实测项**（需真实 key 才能验，本次未做）：真实 provider
的模型质量与维度、限流/计费、厂商特有 payload 差异、长文本截断与
超时重试的真实表现。配置路径本身已由 mock 端到端覆盖。

## Dashboard 可编辑版（2027-01-01 追加，P2）

上文「Dashboard 只读」口径已被 P2 取代：Dashboard 现可编辑
（增删改/搜索/图谱，简易/极客双模式），挂在 HTTP app 的
AuthMiddleware 内侧，写权限按 token 的 namespace grant
（`can_write`）校验，删除/归档/批量需二次确认口令。
细节与限制见 `p2-report.md` §1。Dashboard 本身仍不做鉴权，
必须与 HTTP 面其余部分共用 token/反代门，不要裸绑公网。
