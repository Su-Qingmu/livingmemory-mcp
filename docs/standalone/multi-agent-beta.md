# 多 Agent 记忆互联（beta）

场景：ZeroTier 虚拟局域网三台主机、三个 Agent（两个 OpenClaw 做代码、一个 AstrBot 群聊闲聊），共用同一个 MCP 记忆服务，按需调取，互通但有边界。

## 边界设计

每条记忆带三个标签（写入时自动盖章，可显式指定）：

- **域 domain**：`code` / `chat` / `shared`。默认按 Agent 角色（code→code，chat→chat），写 shared 需 shared space 写权限。
- **敏感级 sensitivity**：`public` / `internal`（默认）/ `secret`。
- **来源 source_agent** + 类别 kind（如 `person` 人物、`progress` 进度、`note` 普通）+ 标题/一句话摘要/状态。

跨域调取规则（服务端强制，工具层过滤+投影，不是靠 Agent 自觉）：

| 读取方 | code 域 | chat 域 | shared 域 |
|---|---|---|---|
| code Agent | 原文 | 仅 person/background/profile/preference 类的**摘要投影** | 原文（secret 除外） |
| chat Agent | 仅 progress/milestone/status/release 类的**摘要投影** | 原文 | 原文（secret 除外） |
| admin / 本地 stdio | 原文 | 原文 | 原文 |

- **secret 跨域完全不可见**，连存在性都不提示；shared 域的 secret 对他人同样不可见。
- 跨域投影是确定性字段白名单：标题 + 一句话摘要 + 标签 + 状态 + 时间，**原文不出域**，不依赖 LLM。
- 闲聊流水（kind=note 的 chat 记忆）code 侧看不到，不污染代码上下文；代码实现细节 chat 侧看不到，只能看到进度标题/摘要/状态。
- 跨域调取全审计：谁、何时、调了哪条、投影还是原文，Dashboard `/dashboard/api/cross-audit` 可查（不记内容）。

默认模板 `code-pair-chat-isolated`（代码双机互通+聊天隔离）；另有 `strict-isolation`（只共享 shared）、`open-shared`（全互通但仍守投影与 secret）。

## 启用与建 Agent

向导简易模式打开「多 Agent 记忆互联(beta)」并选模板，或环境变量 `LM_MULTI_AGENT=1`。极客模式可逐项改 grants 与审计开关。

```bash
# 服务端（放常开的那台，见下）
LM_MULTI_AGENT=1 python -m livingmemory.mcp_server --db /data/memory.db \
  --transport http --host <ZeroTier网段IP> --port 8000

# 建三个 Agent（token 只显示一次）
python -m livingmemory.mcp_server --db /data/memory.db admin create-agent \
  --agent-id claw-code-1 --role code --template code-pair-chat-isolated
python -m livingmemory.mcp_server --db /data/memory.db admin create-agent \
  --agent-id claw-code-2 --role code --template code-pair-chat-isolated
python -m livingmemory.mcp_server --db /data/memory.db admin create-agent \
  --agent-id astrbot-chat --role chat --template code-pair-chat-isolated
python -m livingmemory.mcp_server --db /data/memory.db admin create-token --agent-id claw-code-1
# 其余两个同理
```

写入时建议显式带类别，跨域才调得到：

- 代码进度：`remember(text, namespace="code", kind="progress", title="...", summary="一句话进度", status="进行中")`
- 群友背景：`remember(text, namespace="chat", kind="person", title="小明", summary="群里的画师")`
- 机密：`sensitivity="secret"`（建议干脆不要进共享记忆，见局限）
- 三方都要看的：`domain="shared", namespace="shared"`

读取不带 namespace 时自动跨已授权 space 调取并按边界投影；带 namespace 也一样受边界约束，直接指定对方 namespace 拿不到原文。

## ZeroTier 部署

拓扑：三台主机加入同一 ZeroTier 网络（建议私有网络+成员授权）。MCP 服务端放**常开、在线最稳**的那台（代码机或小服务器），数据库只在服务端一份，另外两台只做 MCP 客户端。

网络暴露警告：

- `--host` 只绑 ZeroTier 网段 IP（如 `10.147.x.x`），**不要绑 0.0.0.0**，更不要端口映射到公网。HTTP 是明文，安全性靠 ZeroTier 加密隧道+token 两层，出了隧道就是裸奔。
- 每个 Agent 独立 token，泄露只吊销那一个：`admin revoke --token-id <id>`。
- ZeroTier 网络设为 private，新成员需手动授权；离职/退群主机及时移除成员并吊销 token。

客户端配置示例（HTTP MCP + Bearer token，各框架字段名以其文档为准）：

OpenClaw（`~/.openclaw/openclaw.json` 的 mcpServers 段示意）：

```json
{
  "mcpServers": {
    "livingmemory": {
      "url": "http://10.147.0.10:8000/mcp",
      "headers": { "Authorization": "Bearer <claw-code-1的token>" }
    }
  }
}
```

AstrBot（MCP 配置页填 URL 与请求头示意）：

```json
{
  "name": "livingmemory",
  "transport": "streamable_http",
  "url": "http://10.147.0.10:8000/mcp",
  "headers": { "Authorization": "Bearer <astrbot-chat的token>" }
}
```

## 已知局限（beta，如实登记）

- **摘要投影不是语义脱敏**：标题/摘要写了什么，跨域就能看到什么。自动派生的摘要取正文第一句——进度类记忆第一句别写机密，显式传 summary 更可控。
- 群聊侧仍可从进度摘要推断项目状态（这正是需求要的），但推断不出实现细节，前提是 summary 不写细节。
- secret 建议**永不进共享记忆**：本边界防的是跨域调取，防不了服务端主机被攻陷、数据库文件泄露、admin token 泄露。
- 旧记忆无标签时按所在 space 猜域、敏感级按 internal；kind 缺省 note，跨域默认不可见（保守）。
- 角色靠 admin CLI 建号时指定，Agent 不能自改；grants 模板只影响建号时发放，之后改策略用 admin grant 逐项调整。
- 跨域召回先取回再过滤，候选池放大 4 倍（上限 20），极端情况下跨域命中可能被同域结果挤出 top-k。
