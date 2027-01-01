# Agent Harness 用户操作手册

面向：使用底座 Web 控制台与 API 的业务用户 / 运维值班人员。开发接入见 `docs/INTEGRATION_GUIDE.md`。

## 1. 启动与登录

```powershell
# 方式一：本地直跑
$env:LLM_API_KEY="sk-..."
$env:LLM_BASE_URL="https://llm-xcr64b2x1zj64tsg.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
$env:LLM_MODEL="qwen-flash-2025-07-28"
$env:AGENT_HARNESS_API_TOKEN="你的令牌"
python -m agent_harness.server
# 浏览器打开 http://127.0.0.1:8090/

# 方式二：Docker Compose（见 README / docs/DEPLOYMENT.md）
docker compose up -d --build
```

- 未设置 `AGENT_HARNESS_API_TOKEN` 时本地开发免鉴权；生产环境必须设置（见 §7）。
- 未设置 `LLM_API_KEY` 时使用本地伪模型仅回显，`/health` 的 `llm_enabled=false` 会明确披露，**不得**当作真实推理结果使用。

## 2. 发起对话（Web 控制台）

1. 在输入框输入任务，例如「现在几点？必须调用工具获取时间，不要臆造。」
2. 点击发送；界面经 SSE 实时显示 `turn_start / tool_call / tool_result / approval` 事件与最终回答。
3. 回答区显示轮次、工具调用次数、Token 用量与耗时（`cost_ms`）。

## 3. 会话管理

| 操作 | 方式 | 说明 |
|---|---|---|
| 新会话 | 在控制台新建，或 API 传新 `sessionId` | 会话即一段独立对话历史 + 落盘 JSONL |
| 继续会话 | 使用相同 `sessionId` 再发 prompt | 历史自动恢复（含压缩快照基线），可跨进程重启续聊 |
| 查看会话列表 | `GET /v1/sessions` | 返回全部会话 ID |
| 订阅实时事件 | `GET /v1/sessions/{id}/events`（SSE） | 首帧 `subscribed`，之后为本会话事件流；令牌经 `?token=` 传入 |
| 取消当前轮 | `POST /v1/rpc`，`method=cancel` | 只取消当前 Turn，不删除会话历史 |

## 4. 审批操作（高危工具）

删除笔记等写操作被标记为需审批。触发时：

1. SSE 推送 `approval` 事件，控制台弹出确认框（工具名、参数、call_id）。
2. 点击「批准」或「拒绝」，或调用
   `POST /v1/approvals/{call_id}/decide`，body：`{"approved": true/false, "reason": "..."}`。
3. 查看待审批：`GET /v1/approvals`。
4. 规则：**未批准不执行**；超时（默认 120s，`AGENT_APPROVAL_TIMEOUT_SECONDS`）默认拒绝（fail-closed）；决策先写审计再放行。
5. 拒绝后本轮终止并回显「工具调用被拒绝」，会话不受影响，可换方式重试。

## 5. 查看审计与指标

| 接口 | 内容 |
|---|---|
| `GET /v1/audit?limit=100` | 最近工具审计记录（工具名、参数、结果、耗时、审批结论） |
| `GET /v1/metrics` | JSON 指标快照（Turn/模型/工具计数、时延、Token） |
| `GET /metrics` | Prometheus 文本指标（供 Prometheus 抓取，需令牌） |
| `GET /health` | 服务状态、模型名、工具列表、后端可用性、待审批数、鉴权是否开启 |

## 6. API 调用速查

统一入口 `POST /v1/rpc`，信封 `{id, method, params}`：

```json
{"id": "1", "method": "prompt", "params": {"sessionId": "s-1", "message": "你好"}}
{"id": "2", "method": "cancel", "params": {"sessionId": "s-1"}}
{"id": "3", "method": "health", "params": {}}
```

响应：成功回 `result`（含 `text/rounds/tool_calls_made/prompt_tokens/completion_tokens/cost_ms`）；失败回 `error{code,message}`（`-32601` 未知方法、`-32000` 底座错误、`-32603` 内部错误以 500 返回）。

## 7. 常见问题

| 现象 | 排查 |
|---|---|
| 回答像复读、没调工具 | `/health` 看 `llm_enabled`；为 `false` 说明没配 `LLM_API_KEY`，当前是伪模型回显 |
| 401 | 请求未带 `Authorization: Bearer <token>`，或令牌与 `AGENT_HARNESS_API_TOKEN` 不一致 |
| 429 | 超过 IP 限流（默认 60/min），等待后重试 |
| 413 | 请求体超过上限，减小消息/附件 |
| 400 消息过长 | 超过 `AGENT_MAX_MESSAGE_CHARS`（默认 20000 字符） |
| 审批弹窗不出现 | 先查 `GET /v1/approvals` 与 SSE 是否订阅成功（首帧应为 `subscribed`） |
| 服务重启后会话还在吗 | 在。历史为 JSONL 落盘（fsync），以快照基线 + 事件回放恢复；未完成半轮次会被截断 |
| 达到最大轮次被收尾 | `AGENT_MAX_ROUNDS`（默认 8）内未收敛会强制结束；调大或拆分任务 |
