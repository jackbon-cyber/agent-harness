# Agent Harness 架构设计文档

> 依据：《Agent Harness：底层机制、核心架构与工程实现》七层架构图 + `deepagents 0.7.58` 探针实测。
> 原则：模型决定「思考到什么程度」，Harness 决定「能做什么、如何做、能否可靠完成」。

## 1. 七层架构与代码映射

| 层 | 文件 | 职责 | 关键纪律 |
|---|---|---|---|
| 1 模型交互 | `agent_harness/model.py` | OpenAI 兼容调用、SSE 流式缓冲拼接、取消、超时、指数退避重试、usage 计量 | 网络分片可在 SSE 事件中途断开，必须缓冲到完整行再解析；429/5xx 才重试，4xx 直接失败；重试耗尽抛 `ModelError` 带原异常链 |
| 2 执行控制 | `agent_harness/runtime.py` | Agent Loop：多轮收敛、`max_rounds` 强制收尾、同轮并行、错误分级 | 无工具调用即收敛；同轮工具 `asyncio.gather` 并行后按 `call_id` 配对回填；可恢复错误反馈模型，权限错误终止本轮；`cancel` 只取消当前 Turn 不销毁会话 |
| 3 上下文管理 | `agent_harness/context.py`、`messages.py` | 统一 Messages DTO、`tool_call_id` 配对校验、Compaction | 压缩按消息组对齐，永不拆开 assistant/tool 配对组；保留 System Prompt + 摘要 + 最近配对消息 |
| 4 状态管理 | `agent_harness/session.py` | JSONL 事件日志（唯一事实源）、恢复截断、快照基线 | 每行 `flush + os.fsync`；未完成 Turn 截断（不把半轮次喂给模型）；从最新 `compaction` 快照事件恢复基线 |
| 5 工具治理 | `agent_harness/tools.py`、`approvals.py`、`builtin_tools.py` | Registry / PluginContainer / Pipeline / Approval / Audit | 拓扑排序 + 环检测；5 步 Pipeline：审计→查找→校验（类型/枚举/长度/数值界）→审批→超时执行；未知工具、校验失败为可恢复错误；审批 fail-closed |
| 6 扩展接入 | `agent_harness/protocol.py`、`mcp.py`、`deepagents_adapter.py` | JSON-RPC 信封、MCP 协议、deepagents 可选后端 | 统一 `{id, method, params}`；MCP 支持内存客户端与真实 stdio 子进程；deepagents 仅透传已验证参数 |
| 7 协作执行 | `agent_harness/subagents.py` | SubAgent 独立会话委派 | 子 Agent 以「可调用工具」形态暴露给主 Agent，独立 session、无共享可变状态 |

横切：`observability.py`（JSON 结构化日志 + `trace_id` + Metrics/Prometheus）、`errors.py`（分级异常）、`config.py`（全环境变量、无硬编码密钥）、`server.py`（鉴权/限流/体积上限/SSE）。

## 2. 请求时序（一次 prompt）

```text
Client ──POST /v1/rpc {method:prompt}──▶ server.require_auth ──▶ guardrail(限流/体积)
  ──▶ runtime.run_turn(session_id, text)
        ├─ session.read_events → events_to_messages（快照基线 + 截断未配对尾巴）
        ├─ context.compact_if_needed（超触发阈值才摘要，落盘 compaction 事件）
        ├─ loop:
        │    model.complete(messages, tools=registry.schemas())
        │    ├─ 无 tool_calls → 收敛，append turn_completed，返回 TurnResult
        │    └─ 有 tool_calls → gather 并行 registry.execute(call)
        │         └─ Pipeline: Audit → Lookup → Validate → Approval → TimeoutExecute
        │              └─ 工具函数（只读 auto / 写操作 approval_required）
        │         结果按 call_id 配对 append 为 tool 消息，继续下一轮
        └─ SSE sink 实时推送 turn_start/tool_call/tool_result/approval 事件
```

## 3. 状态与恢复语义

- **事件即事实**：`user_message / assistant_message / tool_result / compaction / turn_started / turn_completed / turn_cancelled` 全部落 JSONL，一行一事件。
- **中断恢复**：进程重启后，`read_events` 把最后一个无 `turn_completed` 的半轮次截断丢弃，避免把「模型已说要调工具但结果未回填」的悬空配对喂回模型（API 会直接报错）。
- **压缩快照**：触发压缩时先落 `compaction` 事件（摘要 + 保留起点），重启以该事件为基线重建消息，后续事件增量回放。
- **取消语义**：`cancel(session_id)` 只置位当前 Turn 的 `cancel_event`（模型调用与流式读取均检查），会话历史保留，可继续下一轮。

## 4. 工具治理与安全边界

| 治理点 | 实现 | 失败行为 |
|---|---|---|
| 参数校验 | JSON Schema 子集校验（type/enum/maxLength/minimum/maximum/maxItems） | 可恢复：错误回填模型修正 |
| 未知工具 | Lookup 步未命中 | 可恢复：回填「工具不存在」 |
| 高危写操作 | `approval=APPROVAL_REQUIRED` + `ApprovalManagerGate` | 未批/超时 → `PermissionDeniedError` 终止本轮、审计留痕、fail-closed |
| 超时 | 每工具 `asyncio.wait_for` | 可恢复错误回填 |
| 审计 | 每次执行前后写审计记录，`GET /v1/audit` 可查 | 审批决策先落审计再放行 |
| 鉴权 | Bearer 常量时间比较（`secrets.compare_digest`），SSE 走 `?token=` | 401，不泄露时序差异 |
| 限流/体积 | IP 令牌桶（默认 60/min）、请求体上限、消息字符上限 | 429 / 413 / 400 |

## 5. 扩展点（底座复用方式）

1. **加业务工具**：写 `async def` 函数 + JSON Schema → `ToolSpec` → `Plugin` → `PluginContainer.load_all()`；治理链自动生效，无需改 Loop。
2. **加 Pipeline 步**：实现 `PipelineStep`，`registry.add_step(step, position)` 插入审计/校验/限流等横切逻辑。
3. **换存储**：实现与 `SessionStore` 同接口（`append/read_events/list_sessions`）的类（DB/Redis），注入 `HarnessFacade`，上层无感。
4. **换模型**：实现 `ModelClient` 协议（`complete/stream`），或只换环境变量（任意 OpenAI 兼容端点）。
5. **接 MCP**：`StdioMcpClient` 起子进程做真实 JSON-RPC（`initialize/tools/list/tools/call`）；HTTP 传输按 `McpClient` 协议自实现。
6. **多 Agent**：`SubAgent` 以工具形态委派；或经 `deepagents_adapter` 使用 `create_deep_agent`（已验证 0.7.58 返回 `CompiledStateGraph`）。
7. **换鉴权**：替换 `server.require_auth` 为 SSO/OAuth 校验，接口与前端契约不变。

## 6. 部署拓扑与约束（诚实边界）

当前为**单机单实例**模型（详见 `docs/PRODUCTION_STATUS.md` U1–U4、`docs/K8S_DEPLOYMENT.md`）：

- 默认 JSONL 为单机路径（每会话进程内锁）；`AGENT_REDIS_URL` 非空时会话（`RedisSessionStore`）、审批 pending（Redis Hash+决策键+Pub/Sub）、限流/配额（Redis ZSET 真滑窗）、会话归属（Redis SET NX）、工具审计（`RedisAuditStore` List 封顶）、SSE 事件（`RedisEventBus` Pub/Sub）、Turn 取消（`RedisCancelSignal` 取消键+广播+轮询兜底）七类状态跨副本共享，已由真实 Redis 双进程 9 项验证（`scripts/verify_distributed_real.py`）；`/health` 以三后端字段披露审计/SSE/取消后端。
- 仍为进程内：仅指标计数（按副本抓取，Prometheus 正常模型）。审计/SSE/取消已于 v0.4.0 外置，多副本无需粘性路由；SSE 为瞬时转发，断线恢复走会话事件日志回放；
- K8s 默认 `replicas: 1` 是未预置 Redis 的保守默认；ConfigMap 注入 `AGENT_REDIS_URL` 后可调大 replicas。

## 7. 架构决策记录（ADR）

- `docs/adr/001-builtin-loop-deepagents-optional.md`：自研 Loop 为默认底座，deepagents 为可选增强后端（避免版本耦合绑架底座）。
- `docs/adr/002-production-hardening.md`：生产硬化取舍（可观测/安全/审批/落盘/MCP 真实传输）。
