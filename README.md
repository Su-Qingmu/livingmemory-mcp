> **本仓库是修改版，不是原项目。**
> LivingMemory MCP 是 [astrbot_plugin_livingmemory](https://github.com/lxfight-s-Astrbot-Plugins/astrbot_plugin_livingmemory)（作者 lxfight，基于 v2.18.1）的修改版，由 Su-Qingmu 移植为独立的通用 MCP 记忆服务，移植工作在 `standalone/mcp-service` 分支，设计与进度见 `docs/standalone/`。
> 本项目以 [AGPL-3.0](LICENSE) 发布，版权归属见 [NOTICE](NOTICE)。下方为上游插件的原始 README，链接指向原项目文档与发布；原项目的名称、logo 与封面图归原作者所有。


## 独立 MCP 记忆服务（standalone/mcp-service）

<p><img src="docs/standalone/assets/livingmemory-mcp-logo.svg" width="72" alt="LivingMemory MCP 自有占位 logo"></p>

> 上图为本修改版自绘的占位 logo（`docs/standalone/assets/`，AGPL-3.0）；独立版 UI（Dashboard/设置页）同样只用此标记。原项目的名称、logo 与封面图归原作者 lxfight 所有，下方上游 README 中的封面图仅作原项目展示、不代表本修改版品牌。

本分支把 LivingMemory 移植为通用 MCP 记忆服务，不依赖 AstrBot。

### 新手快速开始（简易模式，三步）

```bash
pip install -r requirements.txt -r requirements-mcp.txt
python -m livingmemory.mcp_server setup   # 首次向导：选简易模式，一路回车用推荐值
python -m livingmemory.mcp_server --db /path/to/memory.db
```

首次运行会自动进入安装向导：**简易模式**（推荐新手，只配数据库路径、传输方式、向量/总结开关）或**极客模式**（全部配置项）。模式后续可改：`config mode geek|simple`、`config show`（标明每项来源）、`config set <项> <值>`，或 Dashboard 的 `/setup`、`/settings` 页。标有重要参数提醒的项（数据库路径、embedding 模型/维度、限流等）改动需二次确认，改错有中文提示，旧配置自动备份 `.bak`。

安装与启动（Python 3.12）：

```bash
pip install -r requirements.txt -r requirements-mcp.txt
python -m livingmemory.mcp_server --db /path/to/memory.db
# HTTP（streamable HTTP + Bearer token + 只读 Dashboard /dashboard）：
python -m livingmemory.mcp_server admin create-agent --db /path/to/memory.db --agent-id my-agent
python -m livingmemory.mcp_server admin grant --db /path/to/memory.db --agent-id my-agent --space default --read --write
python -m livingmemory.mcp_server admin create-token --db /path/to/memory.db --agent-id my-agent
python -m livingmemory.mcp_server --db /path/to/memory.db --transport http --host 127.0.0.1 --port 8000
```

环境变量：`LM_DB_PATH` 数据库路径；`LM_TRANSPORT/LM_HOST/LM_PORT` HTTP 入口；`LM_EMBEDDING_*` 可选 embedding provider（不设则 BM25 + 图谱，health 报 vector=disabled）；`LM_SUMMARY_BASE_URL/API_KEY/MODEL` 可选总结模型（不设则摄入排队禁用）；`LM_SUMMARY_DAILY_LIMIT` 每日总结调用上限。部署与 Docker 见 `docs/standalone/deployment.md`。

工具（均带 `namespace` 参数，namespace 间隔离）：

| 工具 | 作用 |
|---|---|
| remember | 存一条记忆 |
| recall | 按查询召回相关记忆 |
| search | 检索（routes: hybrid/bm25/vector/graph） |
| forget | 按 id 遗忘 |
| list | 列最近记忆 |
| stats | 计数与健康状态 |
| ingest_conversation | 投喂对话排队抽取（M4） |
| process_ingestion | 处理摄入队列（总结模型走 LM_SUMMARY_*） |

遗留 AstrBot 图谱数据以别名 namespace `legacy:&lt;umo&gt;` 寻址（ADR-030），与新 namespace 隔离。

多 Agent 记忆互联（beta）：`LM_MULTI_AGENT=1` 开启域（code/chat/shared）+ 敏感级（public/internal/secret）边界，跨域只给摘要投影、secret 不出域，`admin create-agent --role code|chat|admin --template code-pair-chat-isolated` 建号发策略。ZeroTier 三机拓扑与边界说明见 `docs/standalone/multi-agent-beta.md`。

许可证 AGPL-3.0；通过网络提供本服务时须提供源码，源码地址：https://github.com/Su-Qingmu/livingmemory-mcp

---

<p align="center">
  <strong>中文</strong> · <a href="README_en.md">English</a> · <a href="README_ru.md">Русский</a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/public/images/cover-zh-dark.webp">
  <img src="docs/public/images/cover-zh.webp" width="100%" alt="LivingMemory · AstrBot 长期记忆插件">
</picture>

<p align="center">
  <a href="https://lxfight-s-astrbot-plugins.github.io/astrbot_plugin_livingmemory/"><strong>使用文档</strong></a> ·
  <a href="https://lxfight-s-astrbot-plugins.github.io/astrbot_plugin_livingmemory/webui"><strong>管理界面</strong></a> ·
  <a href="https://github.com/lxfight-s-Astrbot-Plugins/astrbot_plugin_livingmemory/releases"><strong>版本下载</strong></a> ·
  <a href="https://github.com/lxfight-s-Astrbot-Plugins/astrbot_plugin_livingmemory/issues"><strong>问题反馈</strong></a>
</p>

LivingMemory 让 AstrBot 记住你的口味、约定和项目进度。聊到相关话题时，它会找回之前的记忆，帮机器人接着聊下去。

> **你**　周六上午十点，我们在星野书店见。<br>
> **过了几天，你问**　周六我们几点碰头？<br>
> **机器人可能回答**　上午十点，在星野书店见。

## 第一次使用

1. 在 AstrBot 插件市场搜索 `astrbot_plugin_livingmemory` 并安装。需要固定版本时，下载[稳定版 2.18.1](https://github.com/lxfight-s-Astrbot-Plugins/astrbot_plugin_livingmemory/releases/tag/2.18.1)。
2. 在 AstrBot 中添加并测试一个**嵌入模型提供商**。例如 `BAAI/bge-m3`（1024 维）。[查看配置步骤](https://lxfight-s-astrbot-plugins.github.io/astrbot_plugin_livingmemory/guide/embedding-model)
3. 打开 LivingMemory 插件配置，在 `provider_settings.embedding_provider_id` 中选择刚才的嵌入模型（AstrBot 4.30.4 起支持，旧版填写 **Provider ID**）。总结模型留空即可使用默认聊天模型。保存并重载插件。

## 确认它记住了

用 AstrBot 管理员账号，在同一会话里聊几轮，提到上面的书店约定。逐条发送以下命令，等总结完成再搜索。

| 命令 | 看什么 |
| --- | --- |
| `/lmem status` | 插件是否正常运行 |
| `/lmem summarize` | 把尚未总结的对话保存为长期记忆 |
| `/lmem search 星野书店` | 结果里有没有书店和见面时间 |

日常使用时，达到设定轮次就会自动总结。想试试换个说法能否找到这段记忆，可以在「召回测试」中输入“周六我们几点碰头？”。

## 管理记忆

进入 **插件 → LivingMemory → 视图 → dashboard**。旧版 AstrBot 的入口叫 `Pages`。

![LivingMemory 常用设置，当前选中均衡预设](docs/public/images/pink-settings-zh.png)

「粉色猫咪」是 2.18.1 的默认主题。升级时会保留浏览器中已选的主题。

| 我想做什么 | 去哪里 |
| --- | --- |
| 少做几次总结，减少模型调用 | 设置 → 常用设置 → 记忆频率，选「精简」 |
| 让不同聊天各自保留记忆 | 设置 → 共享范围，选择按会话隔离 |
| 更正记错的内容 | 记忆管理，搜索关键词后打开详情编辑 |
| 看人物和事件之间的联系 | 知识图谱，切换 2D/3D 视图 |
| 允许其他插件读取记忆 | 在诊断页[按需授权](https://lxfight-s-astrbot-plugins.github.io/astrbot_plugin_livingmemory/plugin-service) |

## 常见问题

**已经能聊天，为什么还要配置嵌入模型？** 聊天模型负责总结，嵌入模型用来找回意思相近的内容。请填写 AstrBot 中的提供商 ID，模型名 `BAAI/bge-m3` 是另一项设置。

**刚聊过却搜不到？** 先确认当前会话已经完成总结，再检查共享范围和人格隔离。已保存但回复没有用到时，打开「诊断 → 召回追踪」查看本次匹配结果。

**准备升级？** 先备份插件数据和配置，再按[升级指南](https://lxfight-s-astrbot-plugins.github.io/astrbot_plugin_livingmemory/releases)操作。

[快速开始](https://lxfight-s-astrbot-plugins.github.io/astrbot_plugin_livingmemory/guide/getting-started) · [命令速查](https://lxfight-s-astrbot-plugins.github.io/astrbot_plugin_livingmemory/commands) · [配置参考](https://lxfight-s-astrbot-plugins.github.io/astrbot_plugin_livingmemory/configuration) · [更新记录](CHANGELOG.md)

从 v1.4.0–v1.4.2 升级时，请先查看[备份与迁移说明](https://lxfight-s-astrbot-plugins.github.io/astrbot_plugin_livingmemory/configuration#备份迁移与清理)。

---

社区支持：QQ 二群 `1129994749`（新群） · [QQ 一群 953245617](https://qm.qq.com/cgi-bin/qm/qr?k=WdyqoP-AOEXqGAN08lOFfVSguF2EmBeO&jump_from=webapi&authKey=tPyfv90TVYSGVhbAhsAZCcSBotJuTTLf03wnn7/lQZPUkWfoQ/J8e9nkAipkOzwh)（已满） · 口令：`lxfight`<br>
开源许可证：[AGPL-3.0](LICENSE)
