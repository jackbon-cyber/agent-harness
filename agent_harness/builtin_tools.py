# agent_harness/builtin_tools.py
"""内置示例工具插件（时间/延时）：验证治理链路的最小可用工具集。

接入方真实业务工具应放在各自项目中通过 PluginContainer 注册，
本文件只示范 ToolSpec 的标准写法。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from agent_harness.tools import Plugin, ToolSpec

TIME_TOOL = "get_current_time"
SLEEP_TOOL = "sleep_seconds"


async def get_current_time() -> str:
    """返回当前 UTC ISO 时间（只读、无副作用，auto 审批）。"""
    return datetime.now(timezone.utc).isoformat()


async def sleep_seconds(seconds: float = 0.1) -> str:
    """延时后返回确认（用于演示超时治理：睡眠超过工具超时应被 TimeoutExecuteStep 拦截）。"""
    await asyncio.sleep(seconds)
    return f"slept {seconds}s"


def builtin_plugin() -> Plugin:
    return Plugin(
        name="builtin",
        tools=[
            ToolSpec(
                name=TIME_TOOL,
                description="获取当前时间（ISO 8601 UTC）",
                parameters={"type": "object", "properties": {}, "required": []},
                func=get_current_time,
            ),
            ToolSpec(
                name=SLEEP_TOOL,
                description="暂停指定秒数（演示超时治理）",
                parameters={
                    "type": "object",
                    "properties": {"seconds": {"type": "number", "description": "暂停秒数"}},
                    "required": ["seconds"],
                },
                func=sleep_seconds,
            ),
        ],
    )
