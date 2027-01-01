# Agent Harness（通用底座）

生产级通用 Agent Harness 底座（Python ≥3.11）：模型决定「思考到什么程度」，Harness 决定「能做什么、如何做、能否可靠完成」。后续 Python 项目通过插件接入即可复用，无需各自手写 Loop、会话、工具治理。

来源：文章《Agent Harness：底层机制、核心架构与工程实现》七层架构 + `deepagents 0.7.58` 可选增强后端。

## 七层架构

| 层 | 模块 | 解决的问题 |
|---|---|---|
| 模型交互层 | `model.py` | OpenAI 兼容调用、SSE 流式缓冲拼接、可取消、超时 |
| 执行控制层 | `runtime.py` | Agent Loop：收敛、`max_rounds` 强制收尾、同轮并行、错误分级 |
| 上下文管理层 | `context.py` / `messages.py` | Messages、配对校验、Compaction 不拆配对组 |
| 状态管理层 | `session.py` | JSONL 事件日志、未完成 Turn 恢复截断、取消不销毁会话 |
| 工具治理层 | `tools.py` | Registry/Plugin/Pipeline：审计→查找→校验→审批→超时执行 |
| 扩展接入层 | `protocol.py` / `mcp.py` / `deepagents_adapter.py` | JSON-RPC 协议、MCP 适配、deepagents 可选后端 |
| 协作执行层 | `subagents.py` | SubAgent 独立会话委派，以工具形态暴露给主 Agent |

能力输出：完成任务、可观测（审计记录 + SSE 事件）、可治理（审批/超时/校验）、可进化（插件/Pipeline 扩展）。

## 快速开始

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
# 可选增强（deepagents）：
pip install -e ".[deepagents]"

# 本地启动（无 LLM_API_KEY 时使用 FakeModel 仅回显，不冒充真实推理）：
python -m agent_harness.server
# 浏览器打开 http://127.0.0.1:8090/

# 真实模型（默认 qwen-flash-2025-07-28：经真实探针为三候选最低延时/Token）：
$env:LLM_API_KEY="sk-..."
$env:LLM_MODEL="qwen-flash-2025-07-28"
$env:LLM_BASE_URL="https://llm-xcr64b2x1zj64tsg.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
$env:AGENT_HARNESS_API_TOKEN="change-me"   # 生产必填 Bearer
python -m agent_harness.server
```

Docker：

```bash
cp .env.example .env   # 填 LLM_API_KEY / AGENT_HARNESS_API_TOKEN
docker compose up -d --build
curl http://127.0.0.1:8090/health
```

## 代码接入（最小用法）

```python
import asyncio
from agent_harness import Settings, HarnessFacade, ToolRegistry, PluginContainer
from agent_harness.builtin_tools import builtin_plugin

async def main():
    settings = Settings.from_env()          # 无 LLM_API_KEY 且未注入 model 时明确报错
    registry = ToolRegistry(default_timeout_seconds=settings.tool_timeout_seconds)
    container = PluginContainer(registry)
    container.add(builtin_plugin())          # 你的业务插件同样在此注册
    container.load_all()
    facade = HarnessFacade(settings, registry)
    result = await facade.prompt("session-1", "现在几点？调用工具回答，不要臆造。")
    print(result.text, result.tool_calls_made)

asyncio.run(main())
```

业务工具只需提供 `async def` 函数 + JSON Schema，包装为 `ToolSpec` 注册；校验/超时/审批/审计自动生效。写操作工具设置 `approval=APPROVAL_REQUIRED` 并注入真实 `ApprovalGate`。

## API

| 入口 | 说明 |
|---|---|
| `GET /health` | 状态、模型、工具列表、后端可用性、待审批数（诚实披露） |
| `POST /v1/rpc` | `{id, method, params}`；`method=prompt/cancel/health` |
| `GET /v1/sessions/{id}/events` | SSE 实时事件流（turn/tool_call/tool_result/approval）；令牌走 `?token=` |
| `GET /v1/sessions` | 会话列表 |
| `GET /metrics` | Prometheus 文本指标（Turn/模型/工具/Token） |
| `GET /v1/metrics` | JSON 指标快照 |
| `GET /v1/audit` | 工具审计记录（最近 N 条） |
| `GET /v1/approvals` | 待审批列表 |
| `POST /v1/approvals/{call_id}/decide` | 审批决策（先落盘审计再放行，超时 fail-closed） |
| `GET /` | 前端单页控制台（SSE 审批确认弹窗） |

鉴权：`AGENT_HARNESS_API_TOKEN` 非空时 `/v1/*` 与 `/metrics` 要求 `Authorization: Bearer <token>`（常量时间比较）；IP 限流、请求体上限、消息长度上限均已启用。

## 图书系统复用

`examples/book_adapter.py` 是适配层（不复制 bookshop 代码）：把图书检索的纯 async 能力包成 `ToolSpec` 插件，注入真实 DB/向量库实现即可；Supervisor/Worker 分工映射为 SubAgent 委派，memory 映射为 SessionStore 事件恢复，security 映射为 Bearer 门禁。

## 测试与验证状态（已实测）

```bash
python -m pytest tests -q
python scripts/probe_deepagents.py
python scripts/verify_real_llm.py   # 需 LLM_API_KEY/LLM_BASE_URL 环境变量，密钥不落盘
```

- 单元 + 端到端：62 项通过（Loop、治理校验/审批拒绝/超时/fail-closed、会话恢复、压缩快照落盘重启恢复、SubAgent、MCP 真实 stdio 子进程、鉴权 401/限流 429/体积上限、指标与审计端点；gaps：Redis/多用户 RBAC/直方图/笔记持久化/OTel/RAG/Webhook；v0.3.0 新增：双 app/双客户端跨副本审批裁定、Redis 全局滑窗限流、Redis 会话归属隔离；v0.4.0 新增：跨副本工具审计（Redis List 封顶）、SSE 事件总线（Redis Pub/Sub）、跨副本 Turn 取消（取消键+广播+轮询兜底，时间戳防陈旧误杀）专项 6 项）。
- 真实 Redis 跨进程（Docker redis:7）、原生 TLS 握手、阶梯压测基线（50 并发 220 QPS 零错误）、Docker 0.4.0 构建冒烟、真实 Redis 多副本（双 uvicorn 进程共享同一 Redis：审批跨副本唤醒、carol 配额 200/200/429、alice 会话在 B 对 bob 403；v0.4.0 新增 B 读 A 审计记录、B 订阅 SSE 收到 A 的 turn_started 帧、B cancel 中止 A 的慢速 Turn 且不误杀下一轮，9 项检查全绿）均实测通过，证据见 `docs/evidence/`。
- 真实 LLM（`qwen-flash-2025-07-28`）：9 项检查全过 — 健康披露、鉴权 401、真实工具回合（时间文本）、多轮记忆召回（小明）、Token 计量、审计、会话落盘、SSE 首帧、JSONL 事件齐全。证据：`docs/evidence/real-llm-e2e.json`（无密钥）。详见 `docs/PRODUCTION_STATUS.md`。
- deepagents 探针：`create_deep_agent`（0.7.58）真实创建成功，返回 `CompiledStateGraph`（含 `ainvoke`/`astream`）。

## 已知限制（诚实披露，详见 docs/PRODUCTION_STATUS.md）

- 会话存储：JSONL 默认（flush+fsync），`AGENT_REDIS_URL` 启用 `RedisSessionStore` 多副本（同接口，已真实验证）；v0.3.0 起审批 pending（Redis Hash + 决策键 + Pub/Sub 唤醒 + 50ms 轮询兜底）、全局 IP 限流与用户配额（Redis Sorted Set 真滑窗）、会话归属（Redis SET NX）均跨副本共享，真实 Redis 双进程验证通过。v0.4.0 起工具审计（Redis List）、SSE 事件（Redis Pub/Sub 频道）、运行中 Turn 取消（Redis 取消键+广播）均已进程外共享：配置 `AGENT_REDIS_URL` 后多副本无需粘性路由；`/health` 以 `audit_backend/sse_backend/cancel_backend` 披露（redis/memory）。仍为进程内者仅指标计数（Prometheus 按副本抓取，属正常模型），详见 `docs/PRODUCTION_STATUS.md`。
- 鉴权：API Key 哈希 + RBAC（admin/user/auditor/approver）+ 配额 + 会话归属已内置（`AGENT_API_KEYS_JSON/FILE`），legacy 静态 Token 兼容为 admin；SSO/OIDC 按 `AuthProvider` 协议自接。
- 指标：已含 Prometheus 直方图桶（bucket/count/sum）与 avg/p95/max。
- MCP 已有真实 stdio 传输（`StdioMcpClient`）；HTTP 传输由接入方按 `McpClient` 协议实现。
- deepagents 适配只透传已验证参数（`model/tools/system_prompt/subagents`），其余参数以安装版本文档为准。
- 内置笔记：`AGENT_NOTES_PATH` 文件持久化（原子写）；真实业务可按 `NoteStore` 协议接 DB。RAG 为哈希嵌入基线，语义向量库按 `VectorIndex` 协议替换。

## 文档索引（底座交付套件）

| 文档 | 用途 |
|---|---|
| [用户操作手册](docs/USER_MANUAL.md) | Web 控制台与 API 的日常使用：对话、会话、审批、审计/指标、FAQ |
| [接入手册](docs/INTEGRATION_GUIDE.md) | 后续 Python 多 Agent 项目如何基于本底座开发：三种接入方式、业务插件写法、多 Agent 编排、存储替换与扩容 |
| [架构设计文档](docs/ARCHITECTURE.md) | 七层架构与代码映射、请求时序、恢复语义、工具治理与安全边界、扩展点 |
| [部署手册](docs/DEPLOYMENT.md) | 本地直跑 / Docker Compose / 纯 Docker / Kubernetes 四种部署方式，含 TLS、备份与生产检查清单 |
| [K8s 部署指南](docs/K8S_DEPLOYMENT.md) | `deploy/k8s/` 清单说明：单副本约束、密钥准备、升级回滚与故障排查 |
| [评估报告](docs/EVALUATION.md) | 代码规范与生产能力评估、缺口清单（U1–U4/E1–E5）及优先级 |
| [生产就绪状态](docs/PRODUCTION_STATUS.md) | 已验证能力与单机约束的诚实披露（与评估报告同源） |

## 规格驱动

`openspec/changes/build-agent-harness/` + `openspec/changes/harden-production/`（proposal/design/tasks/specs）+ `GLOSSARY.md` + `docs/adr/`。执行按 spec-driven-flow-pro 模式 A：01 澄清→03 规格→04 校验/拆卡→05/06 实现+TDD→08 双线审查→09 核验归档→10 交接。
