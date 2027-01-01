# agent_harness/subagents.py
"""第七层·协作执行层：SubAgent 委派（文章 §十一）。

原则：
- SubAgent 拥有独立 Session/System/工具集，不继承主 Agent 历史；
- 委派必须传递完整任务输入并约定结构化输出（子 Agent 不天然知道背景）；
- 主 Agent 只接收子结果摘要，不被子过程的全部上下文污染。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from agent_harness.runtime import AgentRuntime
from agent_harness.session import new_id
from agent_harness.tools import ToolRegistry

logger = logging.getLogger("agent_harness.subagents")


@dataclass
class SubAgentSpec:
    """子 Agent 定义：独立人格（System Prompt）+ 独立工具集（最小权限）。"""

    name: str
    description: str
    system_prompt: str
    registry: ToolRegistry
    max_rounds: int | None = None


@dataclass
class SubAgent:
    spec: SubAgentSpec
    runtime_factory: Any  # Callable[[ToolRegistry], AgentRuntime]，由装配层注入避免循环依赖
    _session_id: str = field(default_factory=lambda: new_id("sub_"))

    @property
    def session_id(self) -> str:
        return self._session_id

    async def delegate(self, task: str, background: str = "", expected_output: str = "给出结论与依据") -> str:
        """委派一个独立子任务，返回子 Agent 的最终文本。

        为什么强制 background/expected_output：文章 §十三.4 —— 子 Agent 不会
        天然拥有主 Agent 历史，缺背景的委派必然产出无据结论。
        """
        if not task.strip():
            raise ValueError("委派任务不能为空")
        full_prompt = (
            f"背景：{background or '（无额外背景）'}\n任务：{task}\n期望输出：{expected_output}"
        )
        runtime: AgentRuntime = self.runtime_factory(self.spec.registry)
        # 子 Agent 轮次上限独立配置，避免主流程预算被子任务吃掉
        if self.spec.max_rounds is not None:
            runtime.settings = _with_max_rounds(runtime.settings, self.spec.max_rounds)
        result = await runtime.run_turn(self._session_id, full_prompt, system_prompt=self.spec.system_prompt)
        logger.info("subagent %s done session=%s rounds=%s", self.spec.name, self._session_id, result.rounds)
        return result.text


def _with_max_rounds(settings: Any, max_rounds: int) -> Any:
    import dataclasses

    return dataclasses.replace(settings, max_rounds=max_rounds)


class SubAgentToolFactory:
    """把 SubAgent 包装成主 Agent 可调用的工具（文章 §11.1：子 Agent 即特殊工具）。"""

    def __init__(self, subagent: SubAgent):
        self._subagent = subagent

    def tool_spec(self):
        from agent_harness.tools import ToolSpec

        async def _delegate(task: str = "", background: str = "", expected_output: str = "") -> str:
            return await self._subagent.delegate(
                task=task, background=background, expected_output=expected_output or "给出结论与依据"
            )

        return ToolSpec(
            name=f"delegate_{self._subagent.spec.name}",
            description=self._subagent.spec.description,
            parameters={
                "type": "object",
                "properties": {
                    "task": {"type": "string", "description": "要委派的子任务（完整、自包含）"},
                    "background": {"type": "string", "description": "子任务所需背景信息"},
                    "expected_output": {"type": "string", "description": "期望输出形式"},
                },
                "required": ["task"],
            },
            func=_delegate,
        )
