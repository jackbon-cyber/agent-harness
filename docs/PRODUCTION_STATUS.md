# 生产就绪状态（harden-production 后）

## 已验证（有证据）
- 单元与端到端：`pytest tests -q` → 37 passed（含 MCP stdio 真子进程、审批 HTTP 往返、压缩落盘恢复重启、限流/鉴权负例、指标端点）。
- 真实 LLM（`qwen-flash-2025-07-28`，MaaS 端点）：`scripts/verify_real_llm.py` → `REAL E2E PASS`，9 项检查全 true，证据 `docs/evidence/real-llm-e2e.json`（工具回合文本含真实时间、记忆召回「小明」、Token>0、审计非空、JSONL 事件齐全、SSE 首帧）。密钥仅经环境变量，未落盘（已检索证据文件无 `sk-`）。
- 模型选型真实探针：三候选最低延时/Token 选定 `qwen-flash-2025-07-28`（见 `scripts/probe_models.py`）。
- deepagents 0.7.58 创建探针：`CompiledStateGraph`（含 ainvoke/astream）。

## 已具备的生产能力
- 可观测：JSON 结构化日志 + trace_id 贯穿、Metrics（计数/耗时/Token）、`/metrics`（Prometheus）、`/v1/metrics`、`/v1/audit`。
- 安全：`secrets.compare_digest`、Bearer（SSE `?token=` 通道）、IP 限流 429、请求体 413、消息长度上限、前端确认审批。
- 记忆落盘：JSONL 事件 `flush+fsync`；压缩快照 `compaction` 事件落盘，重启以快照为基线恢复。
- 审批：需审批工具（如 `delete_note`）未批不执行、超时 fail-closed、决策先落盘后放行、`GET /v1/approvals` + `POST /v1/approvals/{id}/decide`。
- 模型层：超时/429/5xx 指数退避重试、usage 全量计量、`cost_ms` 回报。
- MCP：`StdioMcpClient` 真实子进程 JSON-RPC（initialize/tools/list/tools/call）。

## 仍单机/需替换（不掩盖）
- U1 SessionStore 为单机 JSONL：多副本部署需替换 DB/Redis 同接口实现（_uvicorn workers=1 边界不变_）。
- U2 静态 Bearer：多用户生产需接 SSO/OAuth 替换 `require_auth`。
- U3 自研 Metrics 无直方图桶：仅 avg/p95/max 与计数（样本上限 1000），生产监控可外置 Prometheus 聚合。
- U4 笔记工具为进程内存演示存储；真实业务须接数据库。
