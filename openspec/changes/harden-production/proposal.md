# Proposal: harden-production（Demo → 生产级）

## Why
首版已实现七层骨架并通过 23 项测试与真实 HTTP 冒烟，但对照文章与生产标准仍有明确缺口：无结构化日志/指标（不可观测）、Bearer 明文比较且无分支鉴权细节（安全）、审批仅有接口无 HTTP 闭环、上下文压缩结果不落盘（重启后摘要丢失）、模型调用无重试与 Token 计量、MCP 无真实传输、事件落盘无 fsync。用户要求：与文章对比、必须具备交付能力（非 Demo）、可观测/安全/记忆会话落盘齐备、真实模型端到端验证留证。

## What
1. 可观测：`observability.py` JSON 结构化日志（trace_id 贯穿 Turn）、`Metrics` 计数/耗时/Token 统计、`/metrics`（Prometheus 文本）与 `/v1/metrics`、审计记录可查 `/v1/audit`。
2. 安全：`secrets.compare_digest` 常量时间比较、请求体大小上限、IP 限流、真实模型密钥仅环境变量、前端 SSE 令牌通道。
3. 审批闭环：`ApprovalManagerGate`（pending 索引、SSE 通知、超时 fail-closed 拒绝）+ HTTP `GET /v1/approvals`、`POST /v1/approvals/{call_id}/decide`，决策先落盘审计再放行；内置 `delete_note` 需审批工具验证。
4. 记忆落盘：SessionStore 追加写 `flush+fsync`；压缩结果以 `compaction` 快照事件落盘，恢复时以最新快照为基线、快照后事件增量续接，重启不丢摘要。
5. 模型层：瞬时错误（超时/429/5xx）指数退避重试、每次响应的 usage 回填 Metrics 并校准估算。
6. MCP：`StdioMcpClient` 真实子进程 JSON-RPC（initialize/tools/list/tools/call）+ 示例 Echo Server 端到端测试。
7. 参数校验补边界：字符串 maxLength、数值 min/max、数组 maxItems。

## Non-goals
- 多副本部署（JSONL 单机存储接口不变；多副本须换 DB/Redis 实现，见 README 已知限制）。
- SSO/OAuth 多用户体系（静态 Bearer 保留，鉴权点已集中在 `require_auth` 可替换）。

## Impact
新增模块 `observability.py`、`approvals.py`，扩展 `runtime/server/tools/context/session/model/mcp/builtin_tools`；向后兼容既有 RPC 与测试（23 项须全绿）。
