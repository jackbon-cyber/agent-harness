# Design: build-agent-harness

## 决策表

| 决策点 | 选项 | 选定 | 理由 | 不选其他选项的原因 |
|---|---|---|---|---|
| 执行内核 | 自研 Loop / 直接依赖 deepagents | 自研七层 + deepagents 可选适配 | 文章要求理解“如何决策/执行/反馈”；底座须可独立测试与复用 | 全绑 deepagents 会被单一框架版本与签名锁定，且其文件系统工具面过大 |
| 工具治理 | if 堆砌在 execute / Pipeline 策略链 | Pipeline 五步链 | 新增限流/重试/审计只加 Step，主流程不变（架构守则 A3） | if 堆砌使权限、超时、审计纠缠不可测 |
| 状态存储 | 内存 Messages / JSONL 事件日志 | JSONL 事件追加 | 单一事实源、可恢复、可审计、可识别未完成 Turn | 内存重启即丢；双写 Messages 易不一致 |
| 模型接入 | 厂商 SDK / OpenAI 兼容 HTTP | httpx OpenAI 兼容 | 千问/DeepSeek/vLLM 通用，避免 SDK 绑定 | 厂商 SDK 锁定端点 |
| 扩展方式 | 每项目 fork 底座 / Plugin+ToolSpec | 接口+插件注册 | 接入方只写业务工具函数，治理链自动生效 | fork 造成治理逻辑复制漂移 |

## 分层依赖（单向）
`server(FastAPI Adapter) → runtime → model/tools/context/session → messages/config/errors`
`examples (book_adapter) → tools.Plugin`，底座不反向依赖业务。

## 关键机制
- 配对校验 `messages.validate_pairing` 是恢复/压缩/中断的共同关口。
- 错误分级：可恢复 ToolError 反馈模型自纠；PermissionDeniedError 终止本轮并审计。
- 取消语义：`cancel_event` 只取消当前 Turn，事件日志记 `turn_cancelled`，历史审计保留但不喂模型。
- 压缩边界按完整配对组切分，摘要保留目标/已完成/决策/未完成（见 `context.SUMMARY_INSTRUCTION`）。

## 已知限制（诚实披露）
- SessionStore 单机文件存储：多副本部署须替换为 DB/Redis 同接口实现。
- `api_token` 仅 Bearer 静态令牌：生产多用户须接 SSO/OAuth 替换 `require_auth`。
- deepagents 适配只做参数透传；真实签名以安装版本 `inspect.signature` 为准，探针已在 0.7.58 验证创建成功。
