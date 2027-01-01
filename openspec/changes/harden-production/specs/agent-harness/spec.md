# agent-harness Specification（harden-production delta）

## ADDED Requirements

### Requirement: 可观测
每次 Turn 必须有 trace_id 贯穿日志；系统必须暴露计数/耗时/Token 指标（JSON 与 Prometheus 文本）；工具执行审计记录必须可查询。

#### Scenario: 指标可查
- **WHEN** 完成一次含工具调用的 Turn 后请求 /v1/metrics
- **THEN** 返回的 counters 含 turn/tool 计数、tokens 大于 0、durations 含模型与工具耗时

### Requirement: 安全基线
鉴权比较必须使用常量时间算法；超限请求体积与超频请求必须被拒绝；未携带有效令牌的 /v1 请求必须返回 401。

#### Scenario: 无令牌访问
- **WHEN** 服务配置了 API Token 且请求未携带正确 Bearer
- **THEN** 返回 401 且不执行任何工具

### Requirement: 审批闭环 fail-closed
标记需审批的工具未获明确批准前禁止执行；审批超时必须拒绝；批准/拒绝都必须先落盘审计事件。

#### Scenario: 拒绝删除
- **WHEN** 模型请求 delete_note 且审批人拒绝
- **THEN** 工具函数不执行，Turn 以拒绝原因结束，审计含 recoverable=false 记录

#### Scenario: 批准删除
- **WHEN** 审批人批准
- **THEN** 工具执行一次且事件日志含 approval_decided(approved=true) 先于 tool_result

### Requirement: 压缩快照落盘恢复
上下文压缩后，摘要与保留消息必须以 compaction 快照事件落盘；重启恢复必须以最新快照为基线且不重放已摘要历史。

#### Scenario: 压缩后重启恢复
- **WHEN** 会话发生压缩并新建 SessionStore 读取同一文件
- **THEN** 恢复消息首条为历史摘要且配对校验通过

### Requirement: 记忆落盘可靠性
事件追加必须 flush+fsync 后才返回；会话文件必须可独立读取全部事件。

#### Scenario: 落盘可读
- **WHEN** Turn 完成后直接读取 JSONL 文件
- **THEN** 含 turn_started/user/assistant/tool_result/turn_completed 事件
