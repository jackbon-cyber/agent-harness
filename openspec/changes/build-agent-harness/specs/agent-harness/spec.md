# agent-harness Specification

## ADDED Requirements

### Requirement: Agent Loop 收敛与强制收尾
系统必须在模型不再请求工具时结束 Turn；达到 `max_rounds` 时必须强制收尾并在结果中给出原因，禁止无限循环。

#### Scenario: 工具调用后收敛
- **WHEN** 模型先请求工具、工具返回结果后模型直接输出文本
- **THEN** Turn 结束且 `tool_calls_made >= 1`，文本为模型最终回答

#### Scenario: 超过最大轮次
- **WHEN** 模型每轮都请求工具且超过 `max_rounds`
- **THEN** 返回强制收尾文本且 `error` 非空

### Requirement: 工具治理与错误分级
所有工具执行必须经统一 Pipeline：审计→名称查找→参数校验→审批→超时执行。可恢复错误反馈模型；权限拒绝不可恢复、终止本轮并留审计。

#### Scenario: 参数错误可自纠
- **WHEN** 模型调用缺少必填参数
- **THEN** 模型收到工具错误反馈并可修正后收尾

#### Scenario: 审批拒绝
- **WHEN** 需审批工具未获放行
- **THEN** 不执行任何工具函数，Turn 以拒绝原因结束，审计记录 recoverable=False

### Requirement: 会话恢复与未完成 Turn
会话事件以 JSONL 追加持久化。恢复时未配对的工具调用所属残缺部分必须被截断，禁止把不完整上下文喂给模型。

#### Scenario: 进程中断恢复
- **WHEN** 会话文件存在已请求未返回的工具调用且无收尾事件
- **THEN** 恢复结果不含未配对调用且报告 incomplete

### Requirement: 上下文压缩不破坏配对
压缩边界必须对齐完整工具配对组；摘要必须保留目标/已完成/决策/未完成事项。

#### Scenario: 超阈值压缩
- **WHEN** 历史 Token 估算超过触发阈值
- **THEN** 保留 System 与最近完整组，旧史由摘要替代，压缩后配对校验通过

### Requirement: 服务化协议与诚实降级
对外只暴露 `{id, method, params}` 协议与 SSE 事件流。未配置真实模型密钥且未注入模型时必须明确报错；健康检查必须披露后端可用性，禁止静默伪装。
