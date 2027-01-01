# Proposal: close-production-gaps（补齐 P1–P3 生产缺口）

## Why
底座交付评估（docs/EVALUATION.md）确认代码规范合格、单机生产就绪，但存在明确缺口：U1 会话单机 JSONL 不可多副本、U2 静态 Bearer 无多用户/RBAC、U3 指标无直方图桶、U4 内置笔记进程内存、E1 无分布式追踪、E2 无向量记忆/RAG、E3 无压测基线、E4 无 TLS 落地、E5 审批无外发通知。用户要求按 spec-driven-flow-pro 全流程补齐 P1–P3，并完成单测、端到端（后端/前后端）、真实场景、Docker 构建冒烟验证与证据留档，最后同步文档推送 GitHub。

## What
1. **U1 多副本存储**：新增 `storage.py` 的 `RedisSessionStore`（同接口 `append/read_events/list_sessions`，Redis 列表按 seq 有序、追加带分布式锁互斥）；`AGENT_REDIS_URL` 配置后 server 自动启用。JSONL 实现保留为默认，向后兼容。
2. **U2 多用户鉴权**：新增 `auth.py`——API Key 哈希存储（SHA-256 + 常量时间比较）、Principal/Role（admin/user/auditor）、`AGENT_API_KEYS_FILE/JSON` 配置、用户级配额限流（内存滑动窗口，可选 Redis 计数）、会话归属隔离（非 admin 只能访问自身会话）、`/v1/me`、`auth_mode` 健康披露。静态 Token 模式保持兼容（legacy 主体为 admin）。
3. **U3 直方图**：`Metrics` 增加 Prometheus 直方图桶（累积计数 + count/sum），快照含 buckets。
4. **U4 笔记持久化**：`NoteStore` 抽象 + 内存/文件（JSON+fsync 原子写）实现，`AGENT_NOTES_PATH` 启用文件存储。
5. **E1 追踪**：可选 OpenTelemetry（`AGENT_OTEL_ENABLED` + OTLP endpoint），Turn 级 span，sdk 缺失时自动降级 no-op。
6. **E2 向量记忆**：`retrieval.py` 哈希嵌入向量索引（内存/文件持久化）+ RAG 插件工具（index/search），不改 Loop/Pipeline。
7. **E3 压测基线**：`scripts/load_test.py` 阶梯并发压测，产出 `docs/evidence/load-test.json`。
8. **E4 TLS**：server 支持 `AGENT_TLS_CERT_FILE/KEY_FILE` 原生 HTTPS；附 Nginx TLS 终止配置 `deploy/nginx/`；K8s Ingress 增 TLS 段。
9. **E5 审批外发**：审批事件 Webhook 通知（HMAC-SHA256 签名、重试），`AGENT_APPROVAL_WEBHOOK_URL/SECRET` 配置。

## Non-goals
- 不更换默认单机 JSONL 存储与静态 Token 兼容路径（新能力均为可选启用）。
- 不接真实 SSO/OIDC 厂商（仅提供可替换的 `AuthProvider` 协议与 API Key/RBAC 实现）。
- 不做向量数据库集群集成（仅进程内/文件索引接口，外部向量库按协议接入）。

## Impact
新增 `auth.py`、`storage.py`、`retrieval.py`；扩展 `config/observability/builtin_tools/runtime/server/session`；pyproject 增加可选依赖组 `redis`、`otel`，dev 增加 `fakeredis`。既有 37 项测试须全绿，新能力以可选开关默认关闭，不破坏既有部署。

## Acceptance（公开入口验收）
- 单测：`pytest tests -q` 全绿（含新增 gaps 测试：Redis 存储（fakeredis）、双用户隔离、配额 429、直方图桶、笔记文件重启恢复、OTel span、RAG 检索、Webhook 签名）。
- 后端 E2E：`scripts/e2e_http.py` 与真实 HTTP 链路通过（鉴权/RBAC/归属/指标直方图）。
- 前后端 E2E：fetch `/` 与 SSE/审批弹窗链路脚本验证通过，证据落盘。
- 真实场景：`scripts/verify_real_llm.py`（真实 LLM 9 项）+ `scripts/verify_redis_llm.py`（Redis 跨进程重启记忆召回）通过。
- TLS：`scripts/verify_tls.py` 原生 HTTPS 握手 + /health 通过。
- Docker：`scripts/verify_docker.py` 构建镜像、容器运行、/health 与根路径冒烟通过（证据含镜像 ID）。
