# agent-harness Specification（out-of-process-state delta）

## ADDED Requirements

### Requirement: 工具审计进程外共享
系统在配置 Redis 后必须将工具审计记录写入共享存储（上限封顶），任一副本的审计端点必须能读到其他副本执行工具的审计记录，且顺序为写入顺序；未配置 Redis 时必须保持进程内缓冲行为不变。
#### Scenario: 跨副本审计可见
- **WHEN** 副本 A 执行工具调用后，副本 B 请求 `GET /v1/audit`
- **THEN** 返回记录包含该次调用且字段（tool/call_id/status）完整
#### Scenario: 审计上限封顶
- **WHEN** 写入记录数超过 `audit_max_records`
- **THEN** 存储内记录数不超过上限，最旧记录被淘汰

### Requirement: SSE 事件跨副本转发
系统在配置 Redis 后必须经共享频道转发会话事件，订阅了 SSE 的副本必须能收到在其他副本执行的 Turn 事件（turn_started/assistant/tool_call/tool_result）；未配置 Redis 时保持进程内订阅行为。
#### Scenario: 跨副本 SSE 收到事件
- **WHEN** 副本 B 通过 `GET /v1/sessions/{id}/events` 订阅，副本 A 执行该会话的 Turn
- **THEN** B 的 SSE 流在超时内收到至少一条 Turn 事件帧

### Requirement: Turn 取消跨副本信号
系统在配置 Redis 后必须支持任一副本发出取消信号中止其他副本运行中的 Turn（写入取消键并广播，运行副本经轮询/订阅感知）；取消只中止当前 Turn 不销毁会话历史；无运行中 Turn 时取消返回未命中且不残留误杀后续 Turn 的信号。
#### Scenario: 跨副本取消运行中 Turn
- **WHEN** 副本 A 有一个长时间运行的 Turn，副本 B 调用 `POST /v1/rpc {method: cancel}`
- **THEN** A 的 Turn 以 `cancelled=true` 收尾，B 的响应 `cancelled=true`
#### Scenario: 无运行 Turn 时取消
- **WHEN** 对无运行中 Turn 的会话调用 cancel
- **THEN** 响应未命中，之后新 Turn 不被陈旧信号误取消

### Requirement: 后端模式可观测
`/health` 必须披露 `audit_backend`、`sse_backend`、`cancel_backend` 三项后端类型（`redis`/`memory`），使部署侧可核验进程外状态已启用。
#### Scenario: 健康端点披露
- **WHEN** 配置 Redis 启动后请求 `/health`
- **THEN** 三项后端均为 `redis`；未配置 Redis 时均为 `memory`
