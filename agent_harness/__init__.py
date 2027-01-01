# agent_harness/__init__.py
"""Agent Harness 通用底座：让 AI Agent 真正能执行任务、持续进化。

七层（见 README 架构图）：模型交互 / 执行控制 / 上下文 / 状态 /
工具治理 / 扩展接入 / 协作执行。接入方最小用法见 HarnessFacade.prompt()。
"""
from agent_harness.auth import Principal
from agent_harness.config import Settings
from agent_harness.errors import HarnessError
from agent_harness.runtime import AgentRuntime, HarnessFacade, TurnResult
from agent_harness.storage import RedisSessionStore, SessionStoreProtocol
from agent_harness.tools import Plugin, PluginContainer, ToolRegistry, ToolSpec

__version__ = "0.4.0"

__all__ = [
    "AgentRuntime",
    "HarnessError",
    "HarnessFacade",
    "Plugin",
    "PluginContainer",
    "Principal",
    "RedisSessionStore",
    "SessionStoreProtocol",
    "Settings",
    "ToolRegistry",
    "ToolSpec",
    "TurnResult",
    "__version__",
]
