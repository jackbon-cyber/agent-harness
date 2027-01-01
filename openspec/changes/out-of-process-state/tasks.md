# Tasks: out-of-process-state

- [x] O1 OpenSpec 规格：proposal/design/tasks/specs + ADR-004；变更目录落盘（validate 以结构自检代替，openspec CLI 不可用时如实记录）
- [x] O2 `distributed_state.py` 三件套：`RedisAuditStore`（RPUSH+LTRIM 封顶/read_recent）、`RedisEventBus`（publish/subscribe）、`RedisCancelSignal`（request_cancel/watch 轮询+Pub/Sub/TTL 回收）
- [x] O3 接线：`AuditStep` 可选 Redis 后端（保 `records` 兼容视图）、`ToolRegistry(build_registry)` 透传；`AgentRuntime.cancel_async` + run_turn watcher + 收尾清键；`server` _sink/SSE/审计端点/cancel 路由/health 三后端披露；`Settings.audit_max_records`（AGENT_AUDIT_MAX_RECORDS 默认 1000）
- [x] O4 单测：新增 `tests/test_out_of_process.py`——跨副本审计可见与封顶、跨副本 SSE 收事件、跨副本 cancel 中止慢 Turn、无信号时不误杀、未配置 Redis 三项回退；全量 `pytest tests -q` 全绿
- [x] O5 真实场景：扩展 `scripts/verify_distributed_real.py` 三项新检查（双 uvicorn：B 读 A 的审计、B 订阅收 A 的事件、B cancel 中止 A 的慢 Turn）→ `docs/evidence/distributed-real.json`；`scripts/e2e_http.py` 后端 E2E 复跑
- [x] O6 Docker 0.4.0 构建冒烟（verify_docker 更新版本）+ 版本同步（pyproject/__init__/server/K8s）
- [x] O7 文档同步：README/PRODUCTION_STATUS/EVALUATION 删除进程内残余披露、更新能力声明与测试计数；handoff 记录；提交并推送 GitHub，核验远端一致
