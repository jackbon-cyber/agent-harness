# ADR-001 自研 Loop 为主干，deepagents 为可选增强

- 状态：已采纳（2026-12-28 底座初版）
- 背景：文章要求从零理解 Agent Loop 与七层机制；deepagents 0.7.58 已验证可创建（`create_deep_agent(model, tools, system_prompt, ...)`，返回 `CompiledStateGraph`，含 `ainvoke`/`astream`）。
- 决策：底座自研七层可独立运行与测试；deepagents 经 `deepagents_adapter` 透传接入，缺失时明确报错，其余功能不受影响。
- 理由：避免框架版本锁定、便于单测后离线验证核心机制、接入方按场景选择后端。
- 代价：维护两套执行路径的接口认知；用适配层与 `/health` 后端披露控制风险。
