# Design: out-of-process-state

## 上下文
v0.3.0 分布式基线：配置 `AGENT_REDIS_URL` 后会话（List+INCR+锁）、审批（Hash+决策键+Pub/Sub+50ms 轮询）、限流（ZSET 真滑窗）、归属（SET NX）已跨副本。剩余三项进程内状态同根同源：事件型/信号型状态未落 Redis。设计原则：**复用同一 Redis 客户端与既有三机制（List 存储、Pub/Sub 低延迟、键轮询兜底），同接口替换，默认路径不变**。

## 1. 审计存储（`distributed_state.RedisAuditStore`）
- 键：`{prefix}:audit:records`（List，元素为审计记录 JSON）。
- 写：`RPUSH` 后 `LTRIM 0 max-1` 封顶（`max` 由 `Settings.audit_max_records`，默认 1000，与端点旧上限一致）。`AuditStep` 有 Redis 后端时写 Redis，并同步维护本地 `records` 视图（截断至上限）保兼容（既有单测直读 `registry.audit.records`）。
- 读：`read_recent(limit)` 用 `LRANGE -limit -1`，坏行跳过记 warning；顺序为写入顺序与旧 `records[-n:]` 一致。
- `AuditStep.run` 为同步路径调用异步存储需桥接：Pipeline 步本身已在事件循环内，`AuditStep` 提供 `async append(record)`，`run()` 直接 `await`（保持异常重抛语义；存储失败只记日志不吞业务异常——审计写失败不应改变工具执行结果，与 事件汇 `_emit` 同语义）。

## 2. 事件总线（`distributed_state.RedisEventBus`）
- 频道：`{prefix}:session-events:{session_id}`，载荷为事件 dict 的 JSON。
- 发布：`publish(session_id, payload)`；`server._sink` 分布式时先发本地队列（本副本 SSE 即时）再发布 Redis（跨副本）。重复投递风险：本副本 SSE 端点若同时订阅 Redis 会重复——故端点二选一：分布式用 Redis 订阅流，本地队列仅作未启用 Redis 时的路径；`_sink` 发布失败只记日志。
- 订阅：`subscribe(session_id)` 为 async generator，`pubsub.listen()` 逐条 yield 解析后 dict；心跳由端点层 15s 超时发 `: keep-alive` 承担（与旧生成器同行为）。

## 3. 取消信号（`distributed_state.RedisCancelSignal` + `runtime.AgentRuntime`）
- 键：`{prefix}:cancel:{session_id}`，值写 `1` 并设 TTL（默认 300s，覆盖最长 Turn；TTL 后自动回收，陈旧信号不误杀下一 Turn）；频道 `{prefix}:cancel-events` 发布 `{session_id, run_id?}` 低延迟唤醒。
- `AgentRuntime` 新增可选 `cancel_signal` 字段与 `cancel_async(session_id) -> bool`：命中本地事件或信号存在即 True；分布式时先 `signal.request_cancel()` 再设本地事件。
- `run_turn` 在有信号时启 watcher 任务：轮询信号键（100ms 间隔，与既有 50ms 审批轮询同量级）并订阅频道，任一命中即 `cancel_event.set()`；Turn 收尾在 `finally` 中取消 watcher 并删除信号键（仅删本轮信号，避免清掉并发新信号：删除前比对值中的 run_id）。
- 同步 `cancel()` 保留：无信号时旧语义；有信号时除设本地事件外尽力发布（无事件循环时只写键同步不可行，故文档声明分布式请用 `cancel_async`，server 已用之）。

## 4. server 装配
- `shared_redis is not None` 时：`build_registry(..., audit_store=RedisAuditStore(...))`，`facade.runtime.cancel_signal = RedisCancelSignal(...)`（在 HarnessFacade 构造后注入），`_sink` 与 SSE 端点走 `RedisEventBus`。
- `/v1/audit`：分布式读 `audit_store.read_recent(limit)`，否则本地 `records`。
- `rpc cancel`：`await facade.runtime.cancel_async(...)`。
- `/health`：增 `audit_backend/sse_backend/cancel_backend` ∈ {redis, memory}。

## 安全说明
三项均沿用既有 Redis 前缀隔离与鉴权门禁（审计端点 auditor 角色、SSE/cancel 会话归属校验不变）；频道载荷不含密钥；取消键 TTL 防陈旧信号误杀。

## 与现有模块关系
`distributed_state.py` 为新深模块（审计存储/事件总线/取消信号），`tools.py`/`runtime.py`/`server.py` 只依赖其窄接口；无 Redis 时三件套不构造，默认路径零变化。
