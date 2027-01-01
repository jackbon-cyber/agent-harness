# Design: close-production-gaps

## 上下文
底座已具备七层 + 可观测/安全/审批基线（ADR-002）。缺口共同特征：单机/单用户/进程内。设计原则：**同接口替换 + 可选开关**，默认路径行为不变，新增能力可逐项启用。

## 1. 存储抽象（U1）
- `session.py` 定义 `SessionStoreProtocol`（`append/read_events/list_sessions` 三方法），`SessionStore`（JSONL）与 `storage.RedisSessionStore` 均实现之；`runtime.HarnessFacade`/`AgentRuntime` 类型标注改协议。
- Redis 结构：`{prefix}:session:{sid}:events`（List，元素为含 `seq` 的事件 JSON）、`{prefix}:session:{sid}:seq`（INCR 分配序号）、追加经 `{prefix}:session:{sid}:lock`（SET NX PX + 轮询，TTL 自动过期）保证并发追加序号单调。`list_sessions` 用 SCAN 匹配 events 键。
- redis 客户端懒导入（`redis.asyncio`），未安装/未配置时不影响默认路径；fakeredis 可注入做单测。

## 2. 鉴权与配额（U2）
- `auth.py`：`Principal{user_id, roles, quota_per_minute}`；`ApiKeyRecord{key_hash, user_id, roles, quota}`（只存哈希）；`hash_api_key=sha256`。
- `StaticTokenProvider`（legacy）：token 命中 → admin 主体（兼容既有)。
- `EnvApiKeyProvider`：从 `AGENT_API_KEYS_JSON` 或 `AGENT_API_KEYS_FILE` 加载；命中任一 key（常量时间比较哈希）→ 对应主体；同时保留 legacy token 通道。
- `require_auth` 返回 Principal 并挂 `request.state.principal`；无鉴权配置时返回匿名为 admin 等价主体（本地开发兼容）。
- 角色门禁：`/v1/audit`、`/v1/metrics`、`/metrics` 需 admin|auditor；审批 decide 需 admin|approver（auditor 只读拒绝）；越权 403。
- 会话归属：server 维护 `session_owners` 注册表（prompt 首次访问登记主体）；非 admin 访问他人会话（prompt/cancel/events）→ 403，列表过滤。
- 配额：`SlidingWindowLimiter` 按主体 key 计数（优先于 IP），超限 429；启用 Redis 时计数走 Redis（INCR+EXPIRE 分钟窗口）实现多副本共享。

## 3. 直方图（U3）
- `Metrics(histogram_buckets_ms)` 默认桶 `[10,25,50,100,250,500,1000,2500,5000,10000,30000]`；`observe_ms` 累积各桶计数与 sum；`snapshot` 增 `buckets{le:count}`；Prometheus 输出 `# TYPE <name> histogram` + `<name>_bucket{le="..."}` 累积值 + `_count/_sum`，保留既有 summary 行（avg/p95 改发为独立行避免 TYPE 冲突）。

## 4. 笔记持久化（U4）
- `NoteStore` 协议（create/delete/exists/clear）；`InMemoryNoteStore`（默认，兼容）、`FileNoteStore(path)`（整文件 JSON、临时文件+`os.replace`+fsync、线程锁）。`builtin_plugin(note_store=...)` 工具闭包绑定存储；`reset_notes/note_exists` 仍作用于默认内存存储（测试兼容）。

## 5. 追踪（E1）
- `observability.start_span(name)` 上下文管理器：OTel 可用且已初始化 provider 时创建真实 span，否则 no-op。`setup_tracing(endpoint)` 在 server 构建时按配置装配 OTLP HTTP 导出（可选依赖 `otel` 组）。`runtime.run_turn` 以 Turn span 包裹，属性含 session_id/rounds/tool_calls_made/error。

## 6. 向量/RAG（E2）
- `retrieval.py`：`HashingEmbedder(dim=128)`（词哈希符号投影，确定性、无外部模型）；`VectorIndex` 协议；`InMemoryVectorIndex` 与 `FileVectorIndex(path)`（chunks JSON 持久化）；余弦相似度 top-k。`rag_plugin(index)` 暴露 `index_document/search_documents` 两个工具，走既有治理 Pipeline。server 在 `AGENT_RAG_DATA_PATH` 配置时注册（有值走文件索引，否则注册内存索引由测试/接入方按需开启——默认注册内存索引仅当 `AGENT_RAG_ENABLED=true`）。

## 7. TLS（E4）
- `Settings.tls_cert_file/tls_key_file`（`AGENT_TLS_CERT_FILE/KEY_FILE`）；`server.main()` 在两者齐备时以 `uvicorn(ssl_certfile=..., ssl_keyfile=...)` 启动；附 `deploy/nginx/agent-harness.conf`（443 终止、SSE 关缓冲、体积限制）与 Ingress `tls:` 配置说明。

## 8. Webhook（E5）
- `approvals.WebhookNotifier(url, secret, max_retries)`：POST JSON 事件，`X-Harness-Signature: sha256=HMAC` 头，指数退避重试，最终失败仅记日志（不阻塞审批 fail-closed 语义）。

## 安全说明
API Key 明文仅存在于环境/文件配置与请求头，存储侧只留哈希；签名密钥仅环境变量；TLS 私钥文件权限由部署方控制（文档提示 600）。

## 兼容与回滚
全部新增能力由环境变量开关，默认关闭 → 回滚 = 取消新环境变量；新增模块不改既有公开签名（仅放宽类型标注为协议）。
