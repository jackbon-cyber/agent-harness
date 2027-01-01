# agent_harness/builtin_tools.py
"""内置示例工具插件（时间/延时/笔记）：验证治理链路的最小可用工具集。

delete_note 标记 APPROVAL_REQUIRED：验证审批闭环（拒绝则不执行、批准才删）。
笔记存储为进程内存字典，仅作底座演示工具；真实业务笔记应接数据库。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from agent_harness.tools import APPROVAL_REQUIRED, Plugin, ToolSpec

TIME_TOOL = "get_current_time"
SLEEP_TOOL = "sleep_seconds"
CREATE_NOTE_TOOL = "create_note"
DELETE_NOTE_TOOL = "delete_note"

_notes: dict[str, str] = {}


async def get_current_time() -> str:
    """返回当前 UTC ISO 时间（只读、无副作用，auto 审批）。"""
    return datetime.now(timezone.utc).isoformat()


async def sleep_seconds(seconds: float = 0.1) -> str:
    """延时后返回确认（用于演示超时治理：睡眠超过工具超时应被 TimeoutExecuteStep 拦截）。"""
    await asyncio.sleep(seconds)
    return f"slept {seconds}s"


async def create_note(note_id: str, content: str) -> str:
    _notes[note_id] = content
    return f"created note {note_id} ({len(content)} chars)"


async def delete_note(note_id: str) -> str:
    """删除笔记：高危写操作，必须经 ApprovalStep 批准后才到这里。"""
    if note_id not in _notes:
        return f"note {note_id}不存在（无需删除）"
    del _notes[note_id]
    return f"deleted note {note_id}"


def note_exists(note_id: str) -> bool:
    return note_id in _notes


def reset_notes() -> None:
    _notes.clear()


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
                    "properties": {"seconds": {"type": "number", "description": "暂停秒数", "minimum": 0, "maximum": 60}},
                    "required": ["seconds"],
                },
                func=sleep_seconds,
            ),
            ToolSpec(
                name=CREATE_NOTE_TOOL,
                description="创建一条笔记",
                parameters={
                    "type": "object",
                    "properties": {
                        "note_id": {"type": "string", "maxLength": 64},
                        "content": {"type": "string", "maxLength": 2000},
                    },
                    "required": ["note_id", "content"],
                },
                func=create_note,
            ),
            ToolSpec(
                name=DELETE_NOTE_TOOL,
                description="删除指定笔记（需人工审批，拒绝则不会执行）",
                parameters={
                    "type": "object",
                    "properties": {"note_id": {"type": "string", "maxLength": 64}},
                    "required": ["note_id"],
                },
                func=delete_note,
                approval=APPROVAL_REQUIRED,
            ),
        ],
    )
