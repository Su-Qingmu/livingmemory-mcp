# 产品化批次报告（2026-12-25，追加式）

范围：HTTP 传输、身份权限 M2、部署、自动摄入 M4 骨架、Dashboard 只读版。

- HTTP：MCP streamable HTTP（/mcp）与 stdio 并存，--transport/--host/--port + LM_TRANSPORT/LM_HOST/LM_PORT；Bearer token 强制（loopback 不例外），401/403/429，审计 JSONL 无明文内容。
- 身份权限：lm_agents/lm_spaces/lm_tokens/lm_grants 四表，token 只存 SHA-256 hash、明文仅创建时显示，吊销即失效，多 token 并行；admin CLI create-agent/disable-agent/grant/create-token/revoke/list；每 token 限流默认读 60/min 写 20/min；伪造 agent/space 字段剥离。
- 摄入 M4：lm_ingestion_tasks 任务表，幂等键去重，抽取先落库再写、崩溃恢复不重复产出，LM_SUMMARY_* OpenAI 兼容总结模型（无配置禁用排队），LM_SUMMARY_DAILY_LIMIT 成本闸门。MCP 工具 ingest_conversation/process_ingestion。
- Dashboard：/dashboard 只读页（列表/统计/召回诊断），挂 AuthMiddleware 内侧，authorize 按 token grants 校验 namespace 读权限。
- 写串行化：MemoryTools 写锁，避免并发 remember 撞 TransactionBoundaryError（压测发现 raw 并发 49/50 失败）。
- 部署：Dockerfile（python:3.12-slim，非 root，/data 卷；本机无容器运行时，镜像未 build 验证）、deployment.md、scripts/bench_standalone.py。
- 压测（云电脑，BM25-only，count=100 concurrency=8）：remember 450 ops/s p50 16.5ms p95 24.9ms；recall 599 ops/s p50 12.8ms p95 16.2ms。
- 测试：tests_new 393 passed / 2 skipped / 3 deselected，覆盖率 83%，门禁 M1 27/27、M1.5 61/61、W2 66/66。

未达：Docker build 未验证；stats 计数仍全局（工具层查 grant）；auth/ingestion SQL 在 livingmemory/auth.py、ingestion.py（硬约束 3 张力已登记，迁 storage 层待后续）；限流进程内；session space 未做 session_ref 派生；真实总结/embedding 模型未实测；M4 冲突取代与衰减调度未做。
