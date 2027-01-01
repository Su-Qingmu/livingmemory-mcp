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

## 本地模拟验证（2027-01-01 追加，P2）

`scripts/verify_multi_agent_boundary.py` 在单机模拟三机共用一个
服务（两 code + 一 chat，独立 token/工具实例，身份经 token 解析），
23 项边界检查：双机原文互通、聊天隔离、secret 跨域不可见、
投影脱敏与字段白名单、namespace 直探不绕过、跨域写/删拒绝、
跨域审计不含内容、token 吊销/伪造。运行：
`python scripts/verify_multi_agent_boundary.py`（`--json` 出机器
可读结果，任一失败 exit 1）。测试见
`tests_new/mcp/test_multi_agent_simulation.py`（含真实 HTTP 三
token 路径）。

**未真机**：以上只验证服务端边界逻辑，不验证 ZeroTier 网络
本身。下面清单未执行前，不要声称三机真机已通。

## 真机验证清单（待执行）

前置：三台主机加入同一 ZeroTier 私有网络并逐台授权成员；
服务端放常开的那台，数据库只在服务端一份。

1. 服务端启动：`LM_MULTI_AGENT=1 python -m livingmemory.mcp_server
   --db /data/memory.db --transport http --host <ZeroTier网段IP>
   --port 8000`（只绑 ZeroTier IP，不绑 0.0.0.0、不做公网映射）。
2. 服务端建三 Agent 并发 token（命令见上文「启用与建 Agent」），
   token 只经安全渠道分发到对应主机，不进聊天/邮件明文。
3. 服务端先跑 `python scripts/verify_multi_agent_boundary.py`
   确认边界逻辑 23/23。
4. 每台客户端配 MCP HTTP + 各自 Bearer token（配置示例见上文），
   分别验证：`GET /health` 带 token 200、无 token 401。
5. code 机 A 写一条 progress（带 title/summary），code 机 B
   recall 应见原文；chat 机 recall 应只见投影、无原文尾巴。
6. chat 机写一条 person + 一条闲聊 note；code 机 recall 应见
   人物投影、看不到闲聊流水。
7. 任一机写一条 secret，另两机 recall 应完全不可见（含
   shared 域 secret）。
8. chat 机尝试 remember 到 code namespace 应被拒（403）；
   Dashboard 用 chat token 写 code 应 403、写 chat 应成功。
9. 服务端查 Dashboard `/dashboard/api/cross-audit`（极客模式
   入口）：应有跨域投影记录且不含记忆内容。
10. 吊销一个 token 后该机请求应立即 401；重新发 token 恢复。
11. 断网/重启一台客户端后重连 recall 正常；服务端重启后三机
    均可恢复（数据库单份在服务端）。
12. 全部通过后把日期、ZeroTier 网络 ID（可打码）、三机框架
    版本与结果回填本节，并同步 `p2-report.md` §2。
