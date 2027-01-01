# Proposal: build-agent-harness

## Why
文章《Agent Harness：底层机制、核心架构与工程实现》指出 Agent = LLM + Agent Loop + Tools + Context + State，真正的工程价值在 Harness 七层。现有业务项目（图书检索）已用 LangGraph 手写了 Supervisor/Worker、记忆与工具，但不可跨项目复用。需要一个独立、通用、生产级的 Python 底座，后续项目通过插件接入即可复用。

## What
新建独立工程 `agent-harness`（Python ≥3.11），实现文章七层并服务化：
1. 模型交互层：OpenAI 兼容客户端、SSE 流式缓冲拼接、可取消、超时治理；`FakeModel` 仅供测试。
2. 执行控制层：Agent Loop（无工具即收敛、`max_rounds` 强制收尾、同轮并行、工具错误分级反馈）。
3. 上下文管理层：Messages 统一模型、Tool Call/Result 配对校验、Compaction（不拆配对组）。
4. 状态管理层：JSONL 事件日志 Session 持久化、未完成 Turn 恢复截断、取消不销毁会话。
5. 工具治理层：Registry/Plugin Container（拓扑排序、查重、环检测）、Pipeline（审计→查找→校验→审批→超时执行）。
6. 扩展接入层：对外 JSON-RPC 协议、MCP 配置加载与工具适配；`deepagents` 为可选增强后端（适配层隔离，未安装明确报错）。
7. 协作执行层：SubAgent 独立会话委派 + 以工具形态暴露给主 Agent。

图书检索系统通过 `examples/book_adapter.py` 以适配插件方式接入，不复制其代码。

## Non-goals
- 不在底座内实现具体业务（图书、天气等仅为示例/测试工具）。
- 不做多副本横向扩展（SessionStore 为单机 JSONL，多副本需替换存储实现，接口已隔离）。
- 不用 FakeModel 声称真实模型验证通过；真实 LLM 需注入 `LLM_API_KEY`。

## Impact
全新工程，不修改 bookshop-eval 任何文件；向后兼容问题不存在。
