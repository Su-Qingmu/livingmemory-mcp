# P1 涨分项报告（2027-01-01，追加式）

> 基线：`6f78109`（446 passed）。本批五项全部在移植层编排/呈现，
> 不改上游文件、不改端口签名、不改记忆算法参数（RRF k、TTL、衰减公式
> 均未动）。`productization-report-2026-12-25.md` 中「M4 冲突取代与
> 衰减调度未做」一条由本报告第 5 项取代，旧文保留不改。

## 1. 到期主动浮现（due_day）

- 写入时确定性抽取约定+日期（`engine/due.py`）：相对日（明天/后天/
  N 天后/周X/下周X）、绝对日（ISO、M月D日、English month）、月底；
  锚点优先 `observed_at`，其次文本内嵌 ISO 时间戳（含时区），再次
  写入时刻。结果存 `metadata.lm_due`，`lm_due_scanned` 标记已扫。
- 误报门控：同句必须有承诺线索词（提醒/记得/截止/预约/要交…）；
  假设（如果/假如）、取消、已完成、疑问句跳过；带说话人标记时只扫
  用户段，助手建议不算约定。
- recall/search 时按 now 注入：到期日为今天/明天（按约定自身时区
  判断）主动浮现，置顶、最多 2 条、占现有 k；逾期/未来 7 天内仅当
  查询带到期意图（今天/待办/提醒…）才浮现——普通日（no_due_control）
  不注入。`time_range` 历史查询不注入。标注 `lm_due_surface`，
  diagnostics `due_surfaced`。
- 时区配置：`config["timezone_offset_minutes"]`（如 480）；未配用
  服务器本地时区。LLM 抽取未接（确定性优先，无调用成本）。
- 存量记忆由生命周期 tick 回填（见第 5 项），每 tick 200 条。

## 2. 材料压缩/证据优先排序

- `engine/evidence.py`：长材料（>360 字）句级裁剪，保留首句锚点 +
  含查询词/数字日期/否定更正线索的证据句，最多 6 句/720 字，
  最佳证据句置前，其余保序；跨 hit 逐字重复句只呈现一次。
- 不加 k、不改排序、不改存储原文（detail 读仍是全文）。
- token 影响：每条标注 `lm_evidence`（前后字符数与估算 token，
  估算口径 len/4 与既有预算一致），diagnostics
  `evidence_compression` 汇总前后估算 token。短材料零变化。

## 3. aggregate 多跳召回

- `engine/aggregate.py`：意图检测（哪几个/一共/全部/历次/前后/
  how many…）；首跳实体（topics/key_facts/引号/跨 hit 复现三字词）
  种子二跳 BM25，最多 3 个实体查询、二跳 hit 必须逐字含实体、
  新增上限 k，合并后仍截断到 k（k 不膨胀）。
- aggregate 意图时召回纳入 superseded 版本（历史类问题需要旧版本），
  普通召回仍只看 active。
- diagnostics `aggregate_expansion`（实体、新增数）。

## 4. premise 前提核对标注

- `engine/premise.py`：提问数值与材料同单位不同值、或材料间同单位
  数值冲突时，给 hit 标注 `lm_premise`（含双方数值与「以材料为准
  核对」提示），MCP 呈现层透出 `annotations`。
- 防过度质疑：同单位 + 共享上下文词（材料间需共享三字词）、只看
  前 5 条、最多 3 个标记；日期/时刻/turn 标记不算数值；中文数字
  解析（四十六=46）。只标注，不改排序不改文本。

## 5. M4 冲突取代与衰减调度补完

- 冲突取代（`engine/conflict.py` + writer）：新记忆带显式变更标记
  （改成/换成/更正/不再/搬到…）且与同 space 旧记忆共享实体并存在
  数值冲突/改名/否定翻转时，旧记忆 superseded_by 新记忆，
  `WriteResult.superseded_ids` 回报，新记忆标注 `lm_supersedes`。
  候选扫描限同 space 最新 200 条 active（`conflict_scan_limit`）。
  摄入（ingestion）经 writer 写入，自动覆盖。
- 衰减调度（`engine/lifecycle.py`）：service 启动后每小时 tick
  （首 tick 在一个间隔后，不阻塞启动），每 tick 有界：原子过期
  （active→expired）/长期未访问（→dormant）、valid_to 过宽限期
  （默认 30 天）文档归档、due 存量回填 200 条。SQL 全在
  `storage/**`。`service.run_lifecycle_tick(now)` 可手动触发，
  health 透出 `lifecycle` 最近报告。

## 配置开关（config 字典，默认全开）

`due_extraction` / `due_surfacing` / `evidence_compression` /
`aggregate_expansion` / `premise_annotation` /
`conflict_supersession` / `lifecycle_scheduler` 设 False 关闭对应项；
`timezone_offset_minutes`、`conflict_scan_limit`、
`lifecycle_interval_seconds`、`valid_grace_days` 可调。

## 未达 / 限制

- due 抽取为确定性规则，隐晦约定（无线索词、无明确日期）抽不到；
  LLM 抽取留作可选增强，未接。
- 冲突候选只扫最新 200 条，古早冲突靠 premise 标注兜底。
- 衰减调度只做状态迁移，不删行、不清 FTS（与上游生命周期语义一致）。

## 召回口径对比（301 题样本，BM25+graph，无 embedding key）

同采样/同摄入/同 k，P1 版额外传 `now=cutoff 逻辑时间`（生产中即
墙钟）。基线为 2026-12-26 记录值。

| 口径 | 基线 | P1 |
| --- | --- | --- |
| ALL any@5 | 0.409 | 0.432 |
| ALL any@10 | 0.455 | 0.475 |
| ALL all@10 | 0.223 | 0.229 |
| evidence Recall@10 | 0.335 | 0.348 |
| due_day any@5 (n=19) | 0.000 | 0.526 |
| implicit any@5 (n=134) | 0.321 | 0.321 |
| aggregate any@5 (n=16) | 0.500 | 0.500 |
| premise_twin any@5 (n=29) | 0.931 | 0.862 |
| no_due_control any@5 (n=17) | 0.000 | 0.000 |

注：premise_twin 召回口径下降 2 题（标注本身不改排序，下降来自
浮现/取代的占位）；答题口径收益（前提标注防 parrot）未测，未跑
全卷。材料字符量约 1618 字/题（压缩后呈现口径）。
