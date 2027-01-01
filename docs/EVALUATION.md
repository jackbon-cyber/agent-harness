# 代码规范与生产能力评估报告（v0.4.0，进程外三件套闭环后）

> 评估时间：2027-01-01（分层实测）。方法：`ruff check` 全量 + `pytest` 62 项 + 后端 HTTP E2E + 前后端脚本 + 真实 LLM E2E（9/9）+ 真实 Redis 跨进程 + 真实 Redis 多副本双进程（审批/配额/归属/审计/SSE/取消 9 项）+ 原生 TLS 握手 + 压测基线 + Docker 0.4.0 构建冒烟实测。证据见 `docs/evidence/`。

## 结论

**代码规范：合格（Ruff 全仓 0 错误）。生产能力：P1–P3 缺口全部补齐并实测；v0.3.0 消除跨副本审批与全局限流边界，v0.4.0 进一步外置工具审计/SSE/取消三项进程内状态（真实 Redis 双进程 9 项全绿），单机零配置、开 Redis 即多副本可上生产且无需粘性路由。**

## 1. 代码规范评估（逐项）
| 维度 | 结论 | 证据 |
|---|---|---|
| Lint（Ruff 全规则） | ✅ 0 错误 | `ruff check agent_harness tests scripts` → All checks passed |
| 命名 | ✅ 英文全称、无拼音、Boolean 无 `is` 前缀 | 全仓扫描无反例 |
| 魔法值 | ✅ 常量集中 `config.py`，新增加载项全部环境变量化 | 无硬编码密钥 |
| 安全存储 | ✅ API Key 只存 SHA-256 哈希；Webhook HMAC 签名 | `auth.py`/`approvals.py` 单测验证 |
| 单元测试 | ✅ 62 项通过 | `pytest tests -q` → 62 passed（52 基线 + v0.3.0 新增 4 项多副本专项 + v0.4.0 新增 6 项进程外专项） |
| 规格流程 | ✅ OpenSpec `close-production-gaps` validate strict 通过，tasks 全勾 | `openspec/changes/close-production-gaps/` |

## 2. 生产能力评估（已实测具备）
| 能力 | 状态 | 证据 |
|---|---|---|
| 对话/工具执行（真实 LLM） | ✅ | `real-llm-e2e.json` 9/9（2027-01-01 13:22 本轮复验：真实时间文本、记忆「小明」） |
| 会话持久化 JSONL + Redis | ✅ | JSONL fsync；真实 Redis 跨进程恢复 `redis-real.json` |
| 多用户鉴权/RBAC/配额/归属 | ✅ | 双用户 HTTP 403/429 + 角色门禁单测（`test_gaps.py`） |
| 指标直方图 | ✅ | Prometheus bucket 累积+count/sum，JSON buckets |
| 笔记持久化 | ✅ | FileNoteStore 重启恢复单测 |
| OTel 追踪 | ✅ | Turn span（InMemory 导出器单测），未启用自动降级 |
| RAG 向量检索 | ✅ | 检索排名命中单测（内存+文件索引） |
| TLS（原生+Nginx） | ✅ | 自签握手 `/health` 200（`tls.json`）+ `deploy/nginx/agent-harness.conf` |
| 压测基线 | ✅ | 5/20/50 并发零错误，50 并发 220 QPS p95 278ms（`load-test.json`，FakeModel 本地基线） |
| Docker 构建冒烟 | ✅ 实测 | 镜像 `agent-harness:0.4.0` 构建+运行+/health+前端+/metrics+extras 导入（`docker-smoke.json`） |
| 真实 Redis 多副本 | ✅ 实测 | 双 uvicorn 进程共享同一 redis:7：审批跨副本唤醒、配额 200/200/429、归属 403、审计跨副本可见、SSE 跨副本收帧、取消跨副本中止且不误杀（9 项，`distributed-real.json`，DISTRIBUTED REAL PASS） |
| 后端/前后端 E2E | ✅ | `e2e_http.py` HEALTH/RPC/SESSIONS/FRONTEND PASS |
| K8s 清单 | ✅ 渲染 | `kubectl kustomize deploy/k8s/` exit=0（单副本约束注记；开 Redis 后可扩副本，见部署手册） |

## 3. 缺口处置总览
| # | 原缺口 | 处置 | 状态 |
|---|---|---|---|
| U1 | JSONL 单机不可多副本 | RedisSessionStore 同接口 | ✅ 已补（真实 Redis 验证） |
| U2 | 静态 Bearer 无多用户 | API Key 哈希+RBAC+配额+归属隔离 | ✅ 已补（legacy 兼容） |
| U3 | 指标无直方图 | histogram 桶累积导出 | ✅ 已补 |
| U4 | 笔记进程内存 | NoteStore+FileNoteStore | ✅ 已补 |
| E1 | 无分布式追踪 | 可选 OTel Turn span | ✅ 已补 |
| E2 | 无向量/RAG | 哈希嵌入索引+RAG 插件 | ✅ 已补（语义库可替换） |
| E3 | 无压测基线 | load_test 阶梯压测 | ✅ 已补 |
| E4 | 无 TLS 落地 | 原生 HTTPS+Nginx 配置 | ✅ 已补（真实域名待部署） |
| E5 | 审批无外发 | Webhook HMAC 外发 | ✅ 已补 |

## 4. 剩余边界（诚实披露）
- v0.3.0 已补：多副本审批 pending（Redis Hash+决策键+Pub/Sub+轮询兜底）、全局 IP 限流与用户配额（Redis ZSET 真滑窗）、会话归属（Redis SET NX）。
- v0.4.0 已补：工具审计（Redis List 封顶）、SSE 事件（Redis Pub/Sub）、Turn 取消（取消键+广播+时间戳防误杀）——真实 Redis 双进程 9 项验证通过。仍进程内者仅指标计数（Prometheus 按副本抓取，属正常模型）。
- 真实 LLM 压测受上游限流，本地基线为 FakeModel 数据（已在证据内注明）。

## 5. 是否可作底座直接开发多 Agent 项目
**可以（不变）。** 见 `docs/INTEGRATION_GUIDE.md`：方式 A/B/C + 新增 Redis 存储/AuthProvider/VectorIndex 替换点说明。新项目只写业务插件、业务存储与提示词。
