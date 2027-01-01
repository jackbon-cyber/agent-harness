# Tasks: harden-production

- [x] G1 差距审计：七层逐项对照 + 低价模型真实探针选型（qwen-flash-2025-07-28）
- [x] G2 可观测：JsonFormatter/trace_id/Metrics + /metrics /v1/metrics /v1/audit
- [x] G3 安全：compare_digest、限流、请求体积上限、SSE 令牌通道
- [x] G4 审批闭环：ApprovalManagerGate + HTTP 决策接口 + delete_note 需审批工具 + fail-closed
- [x] G5 压缩落盘：CompactionOutcome + compaction 快照事件 + 恢复以快照为基线
- [x] G6 模型重试与 Token 计量；参数边界校验；SessionStore fsync
- [x] G7 MCP StdioMcpClient 真实传输 + Echo Server 端到端
- [x] G8 测试扩充全绿 + 真实 LLM HTTP 端到端证据（docs/evidence/）
- [x] G9 双线审查、README/PRODUCTION_STATUS 更新、提交
