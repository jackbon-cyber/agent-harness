# Proposal: out-of-process-state（审计/SSE/取消三项进程内状态外置）

## Why
v0.3.0 已把会话、审批、限流、归属跨副本共享，但仍披露三项进程内边界（`docs/PRODUCTION_STATUS.md`「剩余边界」）：工具审计缓冲 `AuditStep.records`、SSE 订阅表 `subscribers`、运行中 Turn 的取消事件 `_cancel_events`。多副本下审计只能按副本各查其一、SSE 客户端须与执行 Turn 落在同一副本、cancel 打到另一副本无效果。这三项决定横向扩容与无粘性路由能否成立，用户要求按 spec-driven-flow-pro 补齐并验证后推送 GitHub。

## What
1. **审计外置**：`tools.py` 新增 `RedisAuditStore`（List 存储，`RPUSH`+`LTRIM` 上限封顶，JSON 编码），`AuditStep` 支持可选 Redis 后端且保留 `records` 同步兼容视图；`GET /v1/audit` 在分布式模式读 Redis 全量（按写入顺序），单机模式读本地 `records`。新增配置 `AGENT_AUDIT_MAX_RECORDS`（默认 1000）。
2. **SSE 外置**：`server.py` 事件汇 `_sink` 在分布式模式同时向 Redis 频道 `{prefix}:session-events:{session_id}` 发布事件 JSON；SSE 端点 `GET /v1/sessions/{id}/events` 在分布式模式订阅该频道转发（保留连接心跳与断开清理），本地队列路径不变。实现抽为可注入的 `RedisEventBus`（`publish`/`subscribe`），单测用 fakeredis 双客户端验证跨副本收事件。
3. **取消外置**：新增 `RedisCancelSignal`——取消键 `{prefix}:cancel:{session_id}`（SET 带 TTL）+ Pub/Sub 频道 `{prefix}:cancel-events`；`AgentRuntime.cancel()` 改为 async `cancel_async()`（先写键+发布，再设本地事件），`run_turn` 起 watcher 任务轮询键并订阅频道，任一副本的 cancel 都能中止另一副本运行中的 Turn；`POST /v1/rpc cancel` 走 async 路径。同步 `cancel()` 保留本地语义供嵌入式调用。
4. **健康披露**：`/health` 增加 `audit_backend`、`sse_backend`、`cancel_backend`（`redis`/`memory`），部署侧可核验三项均已外置。

## Non-goals
- 不更换默认单机路径：未配置 `AGENT_REDIS_URL` 时三项仍走进程内实现，行为与 v0.3.0 完全一致。
- 不引入 Kafka/MQ 等新中间件；仅用既有 Redis（List/Pub/Sub/键轮询），与审批分布式同一机制。
- 指标计数仍按副本进程内（Prometheus 按副本抓取为正常模型，不在本次范围）；审计是事件型数据故外置。
- SSE 不做断线重放（Pub/Sub 无历史）；会话事件日志已在 `RedisSessionStore`/`SessionStore` 落盘，断线重连可从事件日志恢复，此为既有语义。

## Impact
修改 `agent_harness/tools.py`（AuditStep/ToolRegistry）、`agent_harness/runtime.py`（取消信号）、`agent_harness/server.py`（汇聚点/SSE/审计端点/cancel 路由/health）、`agent_harness/config.py`（`audit_max_records`）；新增 `agent_harness/distributed_state.py`（审计存储/事件总线/取消信号三件套）；版本 0.3.0→0.4.0（pyproject/`__init__`/`server` 版本串/K8s 清单/Docker 脚本）。既有 56 项测试须全绿，新增跨副本三项专项测试。

## Acceptance（公开入口验收）
- 单测：`pytest tests -q` 全绿（含新增：双客户端跨副本审计可见且顺序正确、上限封顶；B 副本订阅收到 A 副本发布的 SSE 事件；B 副本 cancel 中止 A 副本运行中 Turn 且 `cancelled=True`；无 Redis 时三项回退本地且行为不变）。
- 后端 E2E：`scripts/e2e_http.py` 通过（单机路径兼容）。
- 前后端联调：双 app（ASGI 传输）SSE 跨副本收事件 + 前端首页可达脚本验证。
- 真实场景：`scripts/verify_distributed_real.py` 扩展三项新检查（真实 Redis + 双 uvicorn 进程：A 执行工具后 B 的 `/v1/audit` 可见记录；B 订阅 SSE 收到 A 的 Turn 事件；B 的 cancel 中止 A 的慢速 Turn）→ `docs/evidence/distributed-real.json` 全绿。
- Docker：`scripts/verify_docker.py` 构建 0.4.0 镜像冒烟通过（证据含镜像 ID）。
- 文档：README/PRODUCTION_STATUS/EVALUATION/部署手册删除「进程内残余」披露，改为 v0.4.0 已外置声明；推送 GitHub 并核验远端一致。
