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

# 真实模型（千问示例，兼容 OpenAI 接口可换任意端点）：
$env:LLM_API_KEY="sk-..."
$env:LLM_MODEL="qwen-plus"
$env:LLM_BASE_URL="https://dashscope.aliyuncs.com/compatible-mode/v1"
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
| `GET /health` | 状态、模型、工具列表、后端可用性（诚实披露） |
| `POST /v1/rpc` | `{id, method, params}`；`method=prompt/cancel/health` |
| `GET /v1/sessions/{id}/events` | SSE 实时事件流（turn/tool_call/tool_result） |
| `GET /v1/sessions` | 会话列表 |
| `GET /` | 前端单页控制台 |

鉴权：`AGENT_HARNESS_API_TOKEN` 非空时 `/v1/*` 要求 `Authorization: Bearer <token>`。

## 图书系统复用

`examples/book_adapter.py` 是适配层（不复制 bookshop 代码）：把图书检索的纯 async 能力包成 `ToolSpec` 插件，注入真实 DB/向量库实现即可；Supervisor/Worker 分工映射为 SubAgent 委派，memory 映射为 SessionStore 事件恢复，security 映射为 Bearer 门禁。

## 测试与验证状态（已实测）

```bash
python -m pytest tests -q
python scripts/probe_deepagents.py
```

- 单元 + TestClient 端到端：23 项通过（Loop 收敛/强制收尾、治理校验/审批/超时、会话恢复、压缩配对、SubAgent、MCP 适配、RPC/前端）。
- deepagents 探针：`create_deep_agent`（0.7.58）真实创建成功，返回 `CompiledStateGraph`（含 `ainvoke`/`astream`）。
- 真实 HTTP：uvicorn 启动后 `/health` 与 `/v1/rpc` 已验证（见提交记录）。
- 真实 LLM：需注入 `LLM_API_KEY` 后验证千问等端点；无密钥时明确报错/本地 Fake，不声称真实推理通过。

## 已知限制（诚实披露）

- `SessionStore` 为单机 JSONL 文件存储：多副本部署须替换为 DB/Redis 同接口实现。
- `api_token` 为静态 Bearer：多用户生产须接 SSO/OAuth 替换 `server.require_auth`。
- MCP 传输层（stdio/HTTP 客户端）由接入方实现 `McpClient` 协议；底座负责发现→适配→注册与治理。
- deepagents 适配只透传已验证参数（`model/tools/system_prompt/subagents`），其余参数以安装版本文档为准。

## 规格驱动

`openspec/changes/build-agent-harness/`（proposal/design/tasks/specs）+ `GLOSSARY.md` + `docs/adr/`。后续变更按 spec-driven-flow-pro 模式 A 推进。
