# P2 体验面报告（2027-01-01，追加式）

> 基线：`57ee9d3`（484 passed，P0+P1 完成）。三批逐项落地、逐批
> 全量测试后推送。不改上游文件、不改端口签名、不改记忆算法参数；
> SQL 只在 `livingmemory/storage/**`、faiss 只在
> `livingmemory/vector/**`。示例数据全部虚构。

## 1. 独立版 Web UI 可编辑

- Dashboard 从只读升级为可编辑（`livingmemory/dashboard.py`）：
  记忆增删改、搜索、图谱视图。轻量实现取舍：纯 stdlib 服务端渲染
  HTML 表单 + 内联 SVG 图谱，**不引前端框架、无 JS bundle**；
  代价是整页刷新而非 SPA 交互，换来零构建、零新增依赖、CSP
  `default-src 'none'` 不变。
- 简易/极客双模式（与 setup/settings 同词汇，默认跟随
  `lm-config.json` 的 mode，`?mode=` 可切换）：简易只露搜索、新增、
  编辑文本、归档/删除、图谱概要；极客另有 Health/统计表、
  route/k 召回诊断、importance/topics/status 编辑、批量归档/删除、
  图谱节点/边表、跨域审计入口。模式是展示偏好不是权限边界：
  服务端按模式校验字段（简易模式提交极客字段直接 400），危险操作
  两模式同等确认。
- 危险操作二次确认 + 服务端校验：删除/归档（单条与批量）必须带
  `confirm=DELETE:<id,...>` / `ARCHIVE:<id,...>` 精确口令，批量另需
  `confirm_count`；HTML 流程先渲染确认页（列出将受影响的记忆），
  第二次提交才执行；status 改动同理需 `STATUS:<id>`。文本长度、
  importance 范围、topics 条数/长度、批量上限 50、body 上限均
  服务端校验，确认缺失/错误时什么都不改。
- 权限按 grant/namespace 隔离：HTTP 挂载时 Dashboard 拿到
  AuthMiddleware 解析出的真实 identity，读需 `can_read`、写需
  `can_write`（按请求 namespace），引擎内再按记忆自身 space 复核；
  伪造「可写 namespace + 他人 id」回 404 且不改数据，批量含跨域
  id 时整批不执行。无 identity 时走 `authorize`/`authorize_write`
  钩子，无写钩子默认拒绝写入（不从读权限推导写权限）。
  AuthMiddleware 对 dashboard/settings 请求补了限流（POST 按写、
  其余按读），此前只有 MCP tools/call 被限流。
- 图谱视图：`storage/graph_store.graph_snapshot`（SQL 在 storage
  层）按源文档 `space_id` 收口返回节点/边，`/api/graph` JSON +
  页面 SVG（环形布局、确定性、无 JS）；极客模式另有节点/边表。
- API：`POST /api/memories`（201）、`/api/memories/update`、
  `/api/memories/delete`、`/api/memories/archive`，表单版
  `POST /memories*`（303 回列表）；`GET /api/memory` 详情
  （极客模式透出白名单 metadata 子集）。
- 测试：`tests_new/mcp/test_dashboard_edit.py` 新增 9 项（CRUD、
  写权限隔离、模式字段门控、status/删除/归档确认、批量确认与
  跨域整批拒绝、服务端校验、图谱 namespace 收口、页面双模式冒烟
  + 表单两步删除、钩子授权 + ASGI POST）；旧只读测试同步更新
  （默认简易模式、写默认拒绝、示例改虚构）。

未达/限制：

- 浏览器直接打开仍需能带 Bearer token 的通道（扩展/反代注入）；
  本模块不做 cookie 登录（与既有鉴权模型一致，未在本批引入会话）。
- 图谱 SVG 为静态环形布局，无拖拽/缩放/力导向；节点上限页面 30、
  API 200。
- 编辑不提供 metadata 原始 JSON 编辑（极客也只给白名单字段），
  避免绕过域/敏感级标签；改标签仍走 MCP/admin 路径。
