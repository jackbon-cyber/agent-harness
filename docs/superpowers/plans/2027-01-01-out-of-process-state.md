# Plan: out-of-process-state（文件级施工单）

基线：main @ 0ea7f43 (v0.3.0)。每卡先写失败测试（TDD），再最小实现，完成后审查并回写 tasks.md。

## 卡 O2 `distributed_state.py`（新文件）
- `RedisAuditStore(client, prefix, max_records=1000)`：`append(record)` RPUSH+LTRIM；`read_recent(limit)->list[dict]` LRANGE -limit -1，坏行跳过。
- `RedisEventBus(client, prefix)`：`publish(session_id, payload)` PUBLISH json；`subscribe(session_id)` async gen，pubsub.listen() yield dict（坏 JSON 跳过）。
- `RedisCancelSignal(client, prefix, ttl_seconds=300)`：`request_cancel(session_id, run_id)` SET ex=ttl + PUBLISH；`is_cancelled(session_id, run_id)->bool` GET 比对 run_id；`clear(session_id, run_id)` 仅本 run 才删（GET==值才 DEL）；`watch(session_id, run_id, on_cancel)` async：轮询 0.1s + 独立 pubsub 订阅同频道，命中调 on_cancel 后返回（供 runtime watcher 任务）。

## 卡 O3 接线
- `config.Settings.audit_max_records: int = 1000` + env `AGENT_AUDIT_MAX_RECORDS`。
- `tools.AuditStep(redis_store=None)`：构造存 store；`run()` 构建 record 后 `_record()`：有 store 则 `await store.append`（失败记日志不吞业务异常、仍维护本地 records），无 store 直接 append；本地 records 超 1000 截尾保兼容。`ToolRegistry(..., audit_store=None)` 透传；`server.build_registry(settings, approval_gate, redis_client=None, redis_prefix=...)` 在分布式时构造 RedisAuditStore 传入。
- `runtime.AgentRuntime.cancel_signal: Any = None`；`cancel_async(session_id)`：本地事件命中或信号请求成功→True；`_run_turn_inner` 注册事件后启动 `_watch_cancel` 任务（信号非空时），finally 取消任务并 `clear`。
- `server`：分布式构造 event_bus/cancel_signal 注入 runtime；`_sink` 本地队列+发布 Redis；SSE gen 分布式走 `asyncio.wait_for(agen.__anext__())` 消费 bus 订阅（注意 aclose 清理），否则旧队列；`/v1/audit` 分布式读 store；rpc cancel 走 `cancel_async`；`/health` 增三后端字段；FastAPI version→0.4.0。

## 卡 O4 测试 `tests/test_out_of_process.py`
1. 双 fake 客户端共享 Server：AuditStep 经 registry 在 A 写、B store.read_recent 可见且封顶（max=3 写 5 条剩 3）。
2. EventBus：B subscribe(t)，A publish → B 收到；坏 JSON 不崩。
3. CancelSignal+Runtime：慢模型（complete 中 await 等事件）双 runtime，B.cancel_async 中止 A 的 run_turn，result.cancelled=True；无运行 Turn 时 cancel_async False 且随后 Turn 不被误杀。
4. 双 app ASGI：A prompt 含工具调用，B 的 /v1/audit 可见记录；B 订阅 SSE 收 A 事件（httpx stream 读帧超时断言）；B rpc cancel 中止 A 的慢 prompt（慢模型脚本）。
5. 未配置 Redis 的 app：/health 三后端=memory，prompt/audit/SSE 本地路径行为不变。

## 卡 O5 真实验证
扩展 verify_distributed_real.py：双 uvicorn 已有基础上——alice 在 A prompt（FakeModel 空回合无工具则审计为空，故需工具审计：在 A 用脚本模型不可得（子进程 FakeModel 空脚本）→ 改以原生原语验证审计：双客户端 RedisAuditStore 写读；SSE：B 订阅帧收到 subscribed 后在 A prompt，B 流应收到 turn 相关帧？A 的 _sink 在分布式发布 Redis，B 订阅 Redis 频道可收 → 用 urllib 流式读 B 的 events 端点（线程读首帧后 A 发 prompt，断言读到非 subscribed 帧）；cancel：双客户端 CancelSignal 原语 + runtime 慢模型进程级脚本（子进程脚本构造双 runtime）。证据写入 distributed-real.json 新 checks。e2e_http.py 复跑。

## 卡 O6/O7
版本 0.4.0 四处（pyproject/__init__/server/K8s deployment+kustomization/docker 脚本）；docs 更新；git commit + push；远端核验（git ls-remote / GitHub API 比对 HEAD）。
