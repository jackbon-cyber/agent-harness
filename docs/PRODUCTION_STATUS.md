# 生产就绪状态（v0.3.0，多副本分布式闭环）

## 已验证（有证据，docs/evidence/）
- 单元与端到端：`pytest tests -q` → 56 passed（含 fakeredis 跨实例、双 app 跨副本审批/配额/归属、双用户隔离/配额/角色、直方图、笔记重启、OTel span、RAG、Webhook 签名、MCP stdio、审批 HTTP 往返）。
- 真实 LLM（`qwen-flash-2025-07-28`，MaaS）：`scripts/verify_real_llm.py` → `REAL E2E PASS` 9/9（证据 `real-llm-e2e.json`）。
- 真实 Redis 跨进程（Docker redis:7）：`scripts/verify_redis_real.py` → 跨进程 failover 恢复会话（`redis-real.json`）。
- 真实 Redis 多副本（Docker redis:7 + 双 uvicorn 进程，v0.3.0 新增）：`scripts/verify_distributed_real.py` → `DISTRIBUTED REAL PASS`，审批跨副本（B 见 pending 并裁定、A 的 approve 返回 True）、carol 配额跨副本共享（200/200/429）、alice 会话在 B 对 bob 403 且可见性过滤正确（`distributed-real.json`）。
- 原生 TLS：`scripts/verify_tls.py` → 自签 HTTPS 握手+/health+401 负例通过（`tls.json`）。
- 压测基线：`scripts/load_test.py` → 5/20/50 并发零错误（50 并发 220 QPS、p95 278ms，FakeModel 本地基线，`load-test.json`）。
- Docker 构建冒烟：镜像 `agent-harness:0.3.0`（redis/otel extras）`/health`+前端+`/metrics`+容器内依赖导入实测（`docker-smoke.json`）。
- 后端 HTTP E2E：`scripts/e2e_http.py` → HEALTH/RPC/SESSIONS/FRONTEND PASS。

## 已具备的生产能力（P1–P3 + v0.3.0 分布式闭环）
- 多副本存储（U1）：`RedisSessionStore`（seq 有序+分布式锁，与 JSONL 同接口），`AGENT_REDIS_URL` 启用；真实 Redis 跨进程验证通过。
- 分布式审批（v0.3.0，补 v0.2.0 剩余边界）：`ApprovalManagerGate(redis_client=...)` 将 pending 元数据落 Redis Hash（`{prefix}:approval:{call_id}`，TTL=超时+宽限）、决策先审计通知再写决策键（`1/0`）并向 `{prefix}:approval-events` 发布 Pub/Sub，持有 Future 的副本即时唤醒并以 50ms 轮询决策键兜底（订阅未启动/消息丢失不丢决策）；并发重复决策以 DEL pending 键单胜者认领，仅一次生效；审批超时仍 fail-closed。
- 分布式限流（v0.3.0）：`RedisSlidingWindowLimiter` 以 Redis Sorted Set 按时间戳成员实现真滑窗（pipeline 一次往返：删过期→加成员→计数→设 TTL；超限回滚刚加成员不污染计数），IP 全局限流与用户配额同源共享；真实 Redis 双进程验证（200/200/429）通过。
- 分布式会话归属（v0.3.0）：`RedisSessionOwners` 以 SET NX 首登记胜出，跨副本一致的 403 隔离与可见性过滤，真实 Redis 验证通过。
- 多用户鉴权（U2）：API Key 哈希+角色（admin/user/auditor/approver）+用户配额+会话归属隔离+`/v1/me`；legacy 静态 Token 兼容（admin）。
- 直方图（U3）：Prometheus histogram 桶（累积 bucket/count/sum）+ JSON buckets。
- 笔记持久化（U4）：`NoteStore` 抽象，`AGENT_NOTES_PATH` 文件存储原子写重启恢复。
- 追踪（E1）：可选 OTel（`AGENT_OTEL_ENABLED`），Turn 级 span，sdk 缺失降级 no-op。
- RAG（E2）：哈希嵌入向量索引（内存/文件）+ `index_document/search_documents` 插件工具。
- TLS（E4）：原生 HTTPS + `deploy/nginx/` 终止配置 + K8s Ingress TLS。
- 审批外发（E5）：Webhook HMAC-SHA256 签名 POST+重试，失败不阻塞 fail-closed。
- 部署：Dockerfile（0.3.0、redis/otel extras、非 root）。K8s 清单默认 `replicas: 1` 仅因未在 ConfigMap 预置 Redis 地址；注入 `AGENT_REDIS_URL` 后会话/审批/限流/归属四类共享状态就绪，可将 replicas>1（审计/SSE 见下）。

## 与文章七层对照（企业级审计，2027-01-01）
| 层（文章） | 实现 | 状态 |
|---|---|---|
| 1 模型交互 | `model.py` OpenAI 兼容/SSE 缓冲拼接/重试/取消/超时/usage | ✅ 已具备（真实 LLM 9/9） |
| 2 执行控制 | `runtime.py` Loop 收敛/max_rounds/同轮并行/错误分级/OTel span | ✅ 已具备（单测+E2E） |
| 3 上下文管理 | `context.py`/`messages.py` 配对校验/Compaction 不拆组/快照落盘 | ✅ 已具备（重启恢复单测） |
| 4 状态管理 | `session.py` JSONL + `storage.py` Redis（同接口） | ✅ 单机+多副本双路径（真实 Redis 进程级验证） |
| 5 工具治理 | `tools.py` Pipeline/校验/审批/超时/审计 + 分布式审批门禁 | ✅ 含跨副本裁定（真实 Redis 验证通过） |
| 6 扩展接入 | `protocol.py`/`mcp.py` 真实 stdio MCP + deepagents 可选后端 + `retrieval.py` RAG | ✅ 已具备（HTTP MCP 由接入方按协议实现） |
| 7 协作执行 | `subagents.py` SubAgent 独立会话工具委派 | ✅ 已具备（单测） |
| 横切：安全 | 鉴权哈希/RBAC/配额/归属/TLS/HMAC Webhook/体积与长度上限 | ✅ 已具备；SSO/OIDC 按 `AuthProvider` 协议自接 |
| 横切：可观测 | 结构化 JSON 日志+trace_id/直方图指标/OTel Turn span/审计端点 | ✅ 已具备；指标为进程内计数（Prometheus 按副本抓取为正常模型） |

## 剩余边界（不掩盖；均非代码缺陷，而是部署/接入方职责或可接受模型）
- 工具审计缓冲（`AuditStep.records`）、SSE 订阅表、运行中 Turn 的 `cancel_event` 仍为进程内：多副本下 `/v1/audit` 按副本各查其一、SSE 订阅须与 Turn 落在同一副本（或网关粘性路由）；跨副本审计中枢/事件总线如需由接入方在 `Notifier`/事件汇聚点外接。
- 真实域名/证书链、生产压测（真实 LLM 上游限流）、SSO/OIDC 厂商对接为部署方职责（底座提供协议点）。

## 结论
v0.3.0 已消除此前声明的全部进程内共享状态缺口中影响横向扩容的三项（会话、审批 pending、全局限流/配额，加会话归属）：配置 `AGENT_REDIS_URL` 的多副本部署可直接上生产；审计/SSE 两项进程内残余已如实披露并给出部署对策。
