# LivingMemory MCP 修复路线图（2027-01-02 审计轮）

问题定义见 `01-findings.md`（LM-001…LM-020），语义背景见
`02-semantic-parity.md`。原则：先堵权限面，再补一致性修复路径，
最后对齐语义；每批独立可合并、带回归测试；不碰上游文件。

## 批次 0：权限止血（P0，先行）

| 项 | 内容 | 验收 |
|---|---|---|
| LM-002 | /settings 要求 admin 角色；/setup 免鉴权限 loopback+一次性令牌 | 只读 token POST /settings 403；远程未鉴权 /setup 401 |
| LM-001 | visibility/投影下沉引擎统一呈现，Dashboard 共用；graph/stats 按域过滤 | chat 身份 Dashboard 各面不见 secret 原文/标签 |
| LM-003 | 空/未知角色 fail-closed + health 告警 | 空 role 读不到跨域/secret |

依赖：LM-001 的呈现下沉是 LM-005 标签可信化的前提接口，
但三项可同批并行改、分别提交。

## 批次 1：跨入口与标签可信（P1）

| 项 | 内容 | 验收 |
|---|---|---|
| LM-004 | process_pending 按可写 namespace 集过滤，返回值收口 | A 不触 B 任务、不耗 B 额度 |
| LM-005 | domain 按角色限制、kind 白名单、摄入强制盖 lm_* 章、writer 剥保留键（连 LM-017） | chat 写 code 域被拒/改写；摄入冒充 source_agent 被覆盖 |
| LM-008 | 角色随 resolve 现查，删 _role_cache | 降级下一请求生效 |

## 批次 2：一致性修复路径（P1）

| 项 | 内容 | 验收 |
|---|---|---|
| LM-006 | forget 删文档向量；purge 入口（硬删行+向量+摄入原文）或墓碑化 | forget 后索引无 id；purge 后无原文字串 |
| LM-007 | 启动 reconcile + health 报缺失/孤儿 + lifecycle 限速补嵌；graph_degraded 条目重抽入口 | 注入缺失/孤儿重启后自愈 |
| LM-016 | 索引文件缺失时 journal 重建或明确报错，不静默清 | 删索引留 journal 可恢复 |

## 批次 3：语义对齐（P1，产品决策项）

先决策再动手，二选一并登记 ADR：
- LM-009 默认路线含图谱 + dual 权重融合（对齐上游）
  或明示 hybrid-only 为产品定位（改 README/工具描述/测评口径）。
- LM-010 实现 0.92 去重（依赖向量路，批次 2 后）
  或契约降级为 dedup 不承诺。
- decay_rate 有效值 0.005 vs 0.01、min_similarity 默认 0.45
  是否跟随上游配置口径（02 文档 §1）。
- LM-018 persona_id 进 MCP/Dashboard 入口（写入+读取）。

## 批次 4：边界与历史（P2）

| 项 | 内容 |
|---|---|
| LM-011 | legacy 别名防碰撞；图谱空 scope 返回空 |
| LM-012 | statuses=() 定义收口；搜索水合复核 space/status/persona |
| LM-013 | 迁移同路径拒绝、resume 内容哈希、WAL 校验和 |
| LM-014 | update 重建 atoms；superseded 呈现标注 |
| LM-015 | 幂等指纹补全 + forget 后重放语义定义 |
| LM-019 | SearchSpec valid_at/tx_at as-of 查询下推各路 |

## 批次 5：杂项（P3）

LM-020 四小项：create_agent 恢复 disabled 提示、schema 迁移
双进程竞态与 v1 备份、FAISS add 抛错语义、未知工具默认拒绝。
顺带：存量库 FTS 新词元回填的自动检测（C5 升级路径），
误取代探针集进回归（02 文档 §4）。

## 不做 / 暂缓

- 不改上游 `core/`、`storage/`、上游测试（硬约束）。
- atom 检索路、rerank provider、文档级重要性衰减调度：
  上游有、新版无，列为功能缺口登记，不在本轮修复批内；
  若批次 3 选"对齐上游"，再单独排期。
- 双时态 as-of 若批次 4 排期困难，可先只做 valid_at
  （事实有效期）一维，tx_at 后补。
