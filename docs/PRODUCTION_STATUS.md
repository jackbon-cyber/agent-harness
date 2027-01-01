# 生产就绪状态（close-production-gaps 后，v0.2.0）

## 已验证（有证据，docs/evidence/）
- 单元与端到端：`pytest tests -q` → 52 passed（含 fakeredis 跨实例、双用户隔离/配额/角色、直方图、笔记重启、OTel span、RAG、Webhook 签名、MCP stdio、审批 HTTP 往返）。
- 真实 LLM（`qwen-flash-2025-07-28`，MaaS）：`scripts/verify_real_llm.py` → `REAL E2E PASS` 9/9（证据 `real-llm-e2e.json`，2027-01-01 13:22 复验，工具时间文本+记忆召回「小明」）。
- 真实 Redis（Docker redis:7）：`scripts/verify_redis_real.py` → 跨进程 failover 恢复会话（`redis-real.json`）。
- 原生 TLS：`scripts/verify_tls.py` → 自签 HTTPS 握手+/health+401 负例通过（`tls.json`）。
- 压测基线：`scripts/load_test.py` → 5/20/50 并发零错误（50 并发 220 QPS、p95 278ms，FakeModel 本地基线，`load-test.json`）。
- Docker 构建冒烟：镜像 `agent-harness:0.2.0`（redis/otel extras）`/health`+前端+`/metrics`+容器内依赖导入实测通过（`docker-smoke.json`）。
- 后端 HTTP E2E：`scripts/e2e_http.py` → HEALTH/RPC/SESSIONS/FRONTEND PASS。

## 已具备的生产能力（P1–P3 补齐）
- 多副本存储（U1）：`RedisSessionStore`（seq 有序+分布式锁，与 JSONL 同接口），`AGENT_REDIS_URL` 启用；真实 Redis 跨进程验证通过。
- 多用户鉴权（U2）：API Key 哈希+角色（admin/user/auditor/approver）+用户配额+会话归属隔离+`/v1/me`；legacy 静态 Token 兼容（admin）；双用户 403/429 单测与真实 HTTP 通过。
- 直方图（U3）：Prometheus histogram 桶（累积 bucket/count/sum）+ JSON buckets。
- 笔记持久化（U4）：`NoteStore` 抽象，`AGENT_NOTES_PATH` 文件存储原子写重启恢复。
- 追踪（E1）：可选 OTel（`AGENT_OTEL_ENABLED`），Turn 级 span，sdk 缺失降级 no-op；InMemory 导出单测通过。
- RAG（E2）：哈希嵌入向量索引（内存/文件）+ `index_document/search_documents` 插件工具，检索命中单测通过。
- TLS（E4）：应用原生 HTTPS（证书环境变量，实测握手）+ `deploy/nginx/` 终止配置 + K8s Ingress TLS。
- 审批外发（E5）：Webhook HMAC-SHA256 签名 POST+重试，stub 服务器签名验证单测通过；失败不阻塞 fail-closed。
- 部署：Dockerfile（0.2.0、redis/otel extras、非 root）+ Compose + K8s 清单（单副本约束已注记，多副本需 Redis 已具备条件）。

## 剩余边界（不掩盖）
- 多副本仍需共享进程外状态：限流当前为进程内（Redis 计数可后续接入）；审批 pending 为进程内 Future（多副本需消息队列中转）。
- 真实域名/证书、生产压测（真实 LLM 上游限流）、SSO/OIDC 厂商对接为部署方职责（底座提供协议点）。
- RAG 为关键词哈希嵌入基线，语义向量库由接入方按 `VectorIndex` 协议替换。
