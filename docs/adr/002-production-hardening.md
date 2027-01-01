# ADR-002 生产硬化：可观测 / 安全 / 审批 / 压缩落盘 / 真实 MCP

- 状态：已采纳
- 背景：首版通过功能测试但达不到交付标准（无指标、明文鉴权、无审批闭环、压缩不落盘、MCP 无真传输、无重试计量）。
- 决策：见 openspec/changes/harden-production/design.md 决策表。模型选型经真实探针：`qwen-flash-2025-07-28`（简单对话 666ms、工具调用 560ms、231 prompt tokens，三候选中最低）。
- 代价：新增 observability/approvals 两模块与若干端点，JSONL 仍为单机存储（接口已隔离，可换 DB/Redis）。
