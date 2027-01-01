# agent_harness/session.py
"""第四层·状态管理层：Session / Event Log（文章 §六）。

为什么用事件追加（JSONL）而非直接存 Messages 数组：
- 单一事实源，不需要维护两份易不一致的状态；
- 可审计、可恢复、可回放；
- 中断恢复时可识别「未完成的工具调用」并将该 Turn 标记为已取消，
  避免把残缺上下文直接喂给模型（文章 §6.3）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_harness.messages import Message, ToolCall, validate_pairing

logger = logging.getLogger("agent_harness.session")

EVENT_USER_MESSAGE = "user_message"
EVENT_ASSISTANT_MESSAGE = "assistant_message"
EVENT_TOOL_CALL = "tool_call"
EVENT_TOOL_RESULT = "tool_result"
EVENT_TURN_STARTED = "turn_started"
EVENT_TURN_CANCELLED = "turn_cancelled"
EVENT_TURN_COMPLETED = "turn_completed"
EVENT_COMPACTION = "compaction"
EVENT_APPROVAL_REQUESTED = "approval_requested"
EVENT_APPROVAL_DECIDED = "approval_decided"


def new_id(prefix: str = "") -> str:
    return f"{prefix}{uuid.uuid4().hex[:16]}" if prefix else uuid.uuid4().hex[:16]


@dataclass
class Event:
    """事件日志一行记录。"""

    type: str
    data: dict[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: new_id("evt_"))
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.event_id, "ts": self.ts, "type": self.type, "data": self.data}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Event":
        return cls(
            event_id=raw.get("id") or new_id("evt_"),
            ts=float(raw.get("ts") or time.time()),
            type=raw.get("type") or "",
            data=raw.get("data") or {},
        )


class SessionStore:
    """JSONL 事件存储：一个 Session 一个文件，追加写、整读恢复。

    生产提示：单机文件存储适用于开发/小规模；多副本部署应替换为
    数据库/Redis 实现同一接口（见 README「 known limits 」）。
    """

    def __init__(self, base_dir: Path):
        self._base_dir = Path(base_dir)
        self._base_dir.mkdir(parents=True, exist_ok=True)
        self._locks: dict[str, asyncio.Lock] = {}

    def _path(self, session_id: str) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in session_id)
        return self._base_dir / f"{safe}.jsonl"

    def _lock(self, session_id: str) -> asyncio.Lock:
        return self._locks.setdefault(session_id, asyncio.Lock())

    async def append(self, session_id: str, event: Event) -> Event:
        async with self._lock(session_id):
            line = json.dumps(event.to_dict(), ensure_ascii=False)
            await asyncio.to_thread(self._append_line, session_id, line)
        return event

    def _append_line(self, session_id: str, line: str) -> None:
        # flush+fsync：进程崩溃/断电后已确认事件不丢失（记忆落盘可靠性要求）
        with self._path(session_id).open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    async def read_events(self, session_id: str) -> list[Event]:
        path = self._path(session_id)
        if not path.exists():
            return []
        lines = await asyncio.to_thread(path.read_text, encoding="utf-8", errors="replace")
        events: list[Event] = []
        for line in lines.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(Event.from_dict(json.loads(line)))
            except (ValueError, TypeError):
                logger.warning("session %s 含损坏事件行，已跳过: %s", session_id, line[:120])
        return events

    async def list_sessions(self) -> list[str]:
        return sorted(p.stem for p in self._base_dir.glob("*.jsonl"))


def events_to_messages(events: list[Event]) -> tuple[list[Message], bool]:
    """事件 → Messages，并报告是否存在未完成 Turn（工具调用未配对）。

    恢复规则（文章 §6.3）：
    - turn_cancelled / turn_completed 决定该 Turn 是否有效；
    - 若最后一个 Turn 未收尾且工具调用未配对，丢弃该 Turn 的残缺部分，
      并返回 incomplete=True 由调用方决定是否向用户提示。
    """
    # 压缩快照优先：以最后一个 compaction 事件的 snapshot 为基线，只续接其后的事件。
    # 快照在 Turn 完成时落盘（含本轮已配对的 assistant/tool 消息），故重启不丢摘要也不丢本轮产出。
    snapshot_idx = -1
    messages: list[Message] = []
    for idx, event in enumerate(events):
        if event.type == EVENT_COMPACTION and event.data.get("snapshot"):
            snapshot_idx = idx
            messages = [Message.from_dict(item) for item in event.data["snapshot"]]
    if snapshot_idx >= 0:
        events = events[snapshot_idx + 1:]
    turn_start_index = 0
    incomplete = False
    # 先切分 Turn：以 turn_started 为界，turn_completed/cancelled 为收尾
    segments: list[tuple[list[Event], str]] = []
    current: list[Event] = []
    for event in events:
        if event.type == EVENT_TURN_STARTED and current:
            segments.append((current, "open"))
            current = [event]
        else:
            current.append(event)
            if event.type in (EVENT_TURN_COMPLETED, EVENT_TURN_CANCELLED):
                segments.append((current, "completed" if event.type == EVENT_TURN_COMPLETED else "cancelled"))
                current = []
    if current:
        segments.append((current, "open"))

    for segment, status in segments:
        seg_messages: list[Message] = []
        for event in segment:
            _append_message(seg_messages, event)
        if status == "open":
            unpaired = validate_pairing(seg_messages)
            if unpaired:
                incomplete = True
                # 丢弃未配对的 assistant/tool 部分：从首个未配对调用的 assistant 消息起截断
                seg_messages = _truncate_unpaired(seg_messages)
        if status == "cancelled":
            # 已取消 Turn 不进入有效上下文（保留审计事件在日志中，但不喂模型）
            continue
        messages.extend(seg_messages)
        turn_start_index += len(seg_messages)
    _ = turn_start_index
    return messages, incomplete


def _truncate_unpaired(messages: list[Message]) -> list[Message]:
    unpaired = set(validate_pairing(messages))
    if not unpaired:
        return messages
    kept: list[Message] = []
    for message in messages:
        # assistant 携带未配对调用时，整条丢弃且其后的 tool 结果也不保留
        if message.tool_calls and any(c.call_id in unpaired for c in message.tool_calls):
            break
        if message.role == "tool" and message.tool_call_id in unpaired:
            break
        kept.append(message)
    return kept


def _append_message(out: list[Message], event: Event) -> None:
    data = event.data
    if event.type == EVENT_USER_MESSAGE:
        out.append(Message(role="user", content=data.get("content", "")))
    elif event.type == EVENT_ASSISTANT_MESSAGE:
        calls = [
            ToolCall(call_id=c.get("call_id") or c.get("id", ""), name=c.get("name", ""), arguments=c.get("arguments") or {})
            for c in (data.get("tool_calls") or [])
        ]
        out.append(Message(role="assistant", content=data.get("content", ""), tool_calls=calls))
    elif event.type == EVENT_TOOL_RESULT:
        out.append(
            Message(
                role="tool",
                content=data.get("content", ""),
                tool_call_id=data.get("tool_call_id", ""),
                name=data.get("name", ""),
            )
        )
    # turn_*/compaction/approval 事件不直接变成消息（compaction 摘要由上下文层单独处理）
