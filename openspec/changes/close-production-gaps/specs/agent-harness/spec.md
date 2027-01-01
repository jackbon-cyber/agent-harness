# agent-harness Specification（close-production-gaps delta）

## ADDED Requirements

### Requirement: 多副本会话存储
This capability MUST be implemented as described below.
系统必须支持以 Redis 作为 SessionStore 后端（同接口），事件按序追加且跨进程可恢复；未配置 Redis 时必须保持 JSONL 默认行为。

#### Scenario: Redis 跨进程恢复
- **WHEN** 以 Redis 后端完成一轮对话后重启进程并读取同一会话
- **THEN** 历史消息（含工具配对）完整恢复且不依赖本地文件

#### Scenario: 默认路径兼容
- **WHEN** 未配置 AGENT_REDIS_URL
- **THEN** 仍使用 JSONL 存储且既有行为不变

### Requirement: 多用户鉴权与隔离
This capability MUST be implemented as described below.
系统必须支持多 API Key 主体（哈希存储、常量时间比较）、角色门禁（admin/user/auditor/approver）、用户级配额与会话归属隔离；静态 Token 模式必须向后兼容。

#### Scenario: 越权访问会话
- **WHEN** 用户 B 尝试读取/订阅用户 A 的会话
- **THEN** 返回 403 且不泄露会话内容

#### Scenario: 配额超限
- **WHEN** 同一用户超过配额窗口上限
- **THEN** 返回 429，其他用户不受影响

#### Scenario: 角色门禁
- **WHEN** auditor 调用审批 decide
- **THEN** 返回 403；admin/auditor 可读审计与指标

### Requirement: 指标直方图
This capability MUST be implemented as described below.
耗时指标必须以 Prometheus 直方图桶形式导出（含累积 bucket、count、sum），JSON 快照必须含 buckets。

#### Scenario: 直方图可查
- **WHEN** 完成若干 Turn 后抓取 /metrics
- **THEN** 存在 `<name>_bucket{le=...}` 且单调不减，`_count` 与样本数一致

### Requirement: 笔记持久化
This capability MUST be implemented as described below.
内置笔记在配置 AGENT_NOTES_PATH 后必须落盘且重启可恢复（原子写）。

#### Scenario: 重启恢复笔记
- **WHEN** 创建笔记后重建 FileNoteStore 读取同一路径
- **THEN** 笔记存在且可删除

### Requirement: 分布式追踪
This capability MUST be implemented as described below.
启用 OTel 后每个 Turn 必须产生一个 span 并携带 session/rounds/tool 属性；未启用时必须无副作用降级。

#### Scenario: span 记录
- **WHEN** 启用 InMemory 导出器并完成一次 Turn
- **THEN** 导出器中存在名为 turn 的 span 且属性含 session_id

### Requirement: 向量检索插件
This capability MUST be implemented as described below.
系统必须提供可开关的向量索引与 RAG 工具（index_document/search_documents），且文件模式下重启可恢复。

#### Scenario: 检索命中
- **WHEN** 索引两篇文档后按关键词检索
- **THEN** 相关文档排名第一

### Requirement: TLS 终止
This capability MUST be implemented as described below.
系统必须支持原生 HTTPS（证书/私钥环境变量）与 Nginx/Ingress 终止配置。

#### Scenario: HTTPS 握手
- **WHEN** 以自签证书启动服务并请求 /health
- **THEN** TLS 握手成功且返回 200

### Requirement: 审批外发通知
This capability MUST be implemented as described below.
配置 Webhook 后审批事件必须以 HMAC 签名 POST 外发，失败不阻塞审批语义（仍 fail-closed）。

#### Scenario: 签名校验
- **WHEN** 触发需审批工具
- **THEN** 接收方以共享密钥验签 HMAC-SHA256 通过且事件含 call_id/tool

### Requirement: 压测基线
This capability MUST be implemented as described below.
必须提供阶梯压测脚本并归档基线结果（QPS、p95/p99、错误率）。

#### Scenario: 基线产出
- **WHEN** 运行 load_test 脚本指向本地服务
- **THEN** 生成 docs/evidence/load-test.json 且各阶梯样本数与配置一致
