# agent_harness/deepagents_adapter.py
"""deepagents（可选增强层）接入适配。

定位（ADR-002）：底座自研七层是主干，deepagents 只在「复杂任务规划/子 Agent 编排」
场景作为可选执行后端，避免被单一框架版本锁定。未安装 deepagents 时
导入本模块会明确报错，底座其余功能不受影响（可选依赖隔离）。

真实 API 以安装版本为准（`pip install agent-harness[deepagents]` 后用
`inspect.signature(create_deep_agent)` 核对）；本适配层只做参数透传与
工具列表接线，不声称未经验证的签名细节。
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("agent_harness.deepagents_adapter")

DEEPAGENTS_INSTALL_HINT = "pip install 'agent-harness[deepagents]==0.7.58'"


class DeepAgentsUnavailableError(RuntimeError):
    pass


def deepagents_available() -> bool:
    import importlib.util

    return importlib.util.find_spec("deepagents") is not None


def create_deep_agent_adapter(
    *,
    model: Any = None,
    tools: list[Any] | None = None,
    system_prompt: str = "",
    subagents: list[Any] | None = None,
    **kwargs: Any,
) -> Any:
    """创建 deepagents 执行体（仅当已安装 deepagents 时可用）。

    参数透传给 `deepagents.create_deep_agent`：接入方以文档版本为准传参，
    本层不做未经验证的参数改名/默认值猜测。
    """
    if not deepagents_available():
        raise DeepAgentsUnavailableError(
            f"deepagents 未安装。请先安装可选依赖：{DEEPAGENTS_INSTALL_HINT}"
        )
    from deepagents import create_deep_agent

    call_kwargs: dict[str, Any] = dict(kwargs)
    if model is not None:
        call_kwargs["model"] = model
    if tools:
        call_kwargs["tools"] = tools
    if system_prompt:
        call_kwargs["system_prompt"] = system_prompt
    if subagents:
        call_kwargs["subagents"] = subagents
    return create_deep_agent(**call_kwargs)


def available_backends() -> dict[str, bool]:
    """报告各执行后端可用性，供健康检查与前端展示诚实披露。"""
    return {"builtin_loop": True, "deepagents": deepagents_available()}
