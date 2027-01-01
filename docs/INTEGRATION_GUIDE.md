# Agent Harness 接入手册（后续 Python 多 Agent 项目复用指南）

结论先行：**可以。从下一个 Python 多 Agent 项目起，直接基于本底座开发——加的只是业务插件、业务存储实现与业务提示词，七层（Loop/会话/上下文/工具治理/观测/安全）不再各自重写。**

## 1. 接入方式（三选一，按耦合度从低到高）

| 方式 | 做法 | 适用 |
|---|---|---|
| A. 作为独立服务调用 | 部署本服务，业务系统调 `POST /v1/rpc`、订阅 SSE、处理审批回调 | 业务方已有自有后端，只需要 Agent 能力 |
| B. 作为 Python 包内嵌 | `pip install -e .` 后在自己代码里构造 `HarnessFacade` / `AgentRuntime` | 新 Python 项目直接复用同一进程 |
| C. Fork 为新底座 | 复制仓库改包名，在七层内替换存储/鉴权/模型实现 | 需要改底座契约（如换会话存储）时 |

## 2. 最小接入示例（方式 B）

```python
# business_agent/main.py
import asyncio
from agent_harness import Settings, HarnessFacade, ToolRegistry, PluginContainer
from agent_harness.builtin_tools import builtin_plugin
from agent_harness.tools import Plugin, ToolSpec

async def search_books(keyword: str) -> str:
    """你的业务能力：查库/查向量库，返回文本。只写纯 async 函数。"""
    ...

def book_plugin() -> Plugin:
    return Plugin(name="books", tools=[
        ToolSpec(name="search_books", description="按关键词检索图书",
                 parameters={"type": "object",
                             "properties": {"keyword": {"type": "string", "maxLength": 64}},
                             "required": ["keyword"]},
                 func=search_books),
    ])

async def main() -> None:
    settings = Settings.from_env()
    registry = ToolRegistry(default_timeout_seconds=settings.tool_timeout_seconds)
    container = PluginContainer(registry)
    container.add(builtin_plugin())   # 内置工具（时间/笔记）
    container.add(book_plugin())      # 你的业务插件
    container.load_all()              # 拓扑排序 + 环检测，问题在启动期暴露
    facade = HarnessFacade(settings, registry)
    result = await facade.prompt("session-1", "帮我找《三体》的书，调用工具检索。")
    print(result.text, result.tool_calls_made, result.prompt_tokens)

asyncio.run(main())
```

要点：业务函数只管业务；校验、超时、审计、审批、落盘、重试、指标由底座自动提供。写操作工具加 `approval=APPROVAL_REQUIRED` 并注入真实 `ApprovalGate` 即可获得人审闭环。

## 3. 多 Agent 编排（复用点）

- **主从委派**：用 `subagents.SubAgent` 把每个子 Agent 包成一个工具暴露给主 Agent；子 Agent 独立会话、独立系统提示，互不污染上下文。图书系统的 Supervisor/Worker 即可如此映射。
- **独立运行时**：需要完全独立的工具集/模型时，构造多个 `AgentRuntime`（各自 model/registry/store），由业务编排层串联。
- **deepagents 后端**：`pip install -e ".[deepagents]"` 后经 `deepagents_adapter` 使用已验证的 `create_deep_agent(model/tools/system_prompt/subagents)`；注意只透传已验证参数，其余以该版本文档为准。
- **外部工具协议**：工具不在本仓库时，用 MCP 接入——`StdioMcpClient` 以子进程方式拉起 MCP Server 并把其工具桥接为 `ToolSpec`。

## 4. HTTP 接入（方式 A）

- 对话：`POST /v1/rpc`（`method=prompt/cancel/health`），见 `docs/USER_MANUAL.md` §6。
- 事件：`GET /v1/sessions/{id}/events` SSE 订阅本会话实时事件（含审批事件），集成方据此渲染进度与审批弹窗。
- 审批：`GET /v1/approvals` 查待办，`POST /v1/approvals/{call_id}/decide` 回决策。
- 可观测：`GET /v1/audit`、`GET /v1/metrics`、Prometheus `GET /metrics`、健康探针 `GET /health`。
- 鉴权：所有 `/v1/*` 与 `/metrics` 需 `Authorization: Bearer <AGENT_HARNESS_API_TOKEN>`；SSE 经 `?token=`。多用户场景下替换 `server.require_auth` 为 SSO/OAuth 校验，契约不变。

## 5. 替换存储与扩容（接入方最常需要的改造）

`SessionStore` 接口（`append / read_events / list_sessions`）保持不变时，上层无感替换：

1. PostgreSQL/Redis 实现该接口（事件表：`session_id, seq, type, data, created_at`，按 `seq` 回放，compaction 事件即快照）。
2. 限流计数换 Redis；待审批与审计换 DB 表。
3. 完成后即可多副本（`uvicorn workers>1` / K8s `replicas>1`）；在此之前维持单实例（见 `docs/K8S_DEPLOYMENT.md` 的 replicas=1 约束）。

## 6. 配置项速查（全环境变量，见 `agent_harness/config.py`）

| 变量 | 默认 | 说明 |
|---|---|---|
| `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` | DashScope 兼容端点 / 空 / `qwen-flash-2025-07-28` | 任意 OpenAI 兼容端点；无密钥时为伪模型回显 |
| `LLM_TIMEOUT_SECONDS` | 60 | 模型请求超时 |
| `AGENT_MAX_ROUNDS` | 8 | 单 Turn 最大循环轮次（防失控） |
| `AGENT_COMPACTION_TRIGGER_TOKENS` / `..._KEEP_TOKENS` | 8000 / 2000 | 上下文压缩触发/保留 |
| `AGENT_TOOL_TIMEOUT_SECONDS` | 30 | 单工具超时 |
| `AGENT_APPROVAL_TIMEOUT_SECONDS` | 120 | 审批等待超时（fail-closed） |
| `AGENT_MODEL_MAX_RETRIES` | 2 | 模型 429/5xx/超时重试次数（指数退避） |
| `AGENT_RATE_LIMIT_PER_MINUTE` | 60 | 单 IP 每分钟请求上限 |
| `AGENT_MAX_MESSAGE_CHARS` | 20000 | 单条消息字符上限 |
| `AGENT_HARNESS_API_TOKEN` | 空 | 生产必填 Bearer 令牌 |
| `AGENT_HARNESS_DATA_DIR` | `.agent-harness-data` | 会话 JSONL 落盘目录 |
| `AGENT_HARNESS_HOST` / `AGENT_HARNESS_PORT` | `0.0.0.0` / `8090` | 监听地址端口 |

## 7. 接入验收清单

- [ ] 业务工具写了单元测试（happy path + 失败路径），`pytest` 全绿。
- [ ] 写操作工具已标 `APPROVAL_REQUIRED` 并验证拒绝时不执行。
- [ ] 生产已设 `AGENT_HARNESS_API_TOKEN` 与真实 `LLM_*`，`/health` 的 `llm_enabled=true`。
- [ ] 已用真实模型跑通至少一个工具回合 + 一次多轮记忆（可复用 `scripts/verify_real_llm.py` 模式留证据）。
- [ ] 已确认单实例约束；如需多副本已按 §5 替换存储。
