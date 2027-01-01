# agent_harness/builtin_tools.py
"""内置示例工具插件（时间/延时/笔记）：验证治理链路的最小可用工具集。

delete_note 标记 APPROVAL_REQUIRED：验证审批闭环（拒绝则不执行、批准才删）。
笔记存储经 NoteStore 抽象：默认进程内存（兼容），配置 AGENT_NOTES_PATH
后由 server.build_registry 注入 FileNoteStore 实现落盘重启恢复（U4）。
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from agent_harness.tools import APPROVAL_REQUIRED, Plugin, ToolSpec

TIME_TOOL = "get_current_time"
SLEEP_TOOL = "sleep_seconds"
CREATE_NOTE_TOOL = "create_note"
DELETE_NOTE_TOOL = "delete_note"


class NoteStore(Protocol):
    """笔记存储契约：内存/文件实现共用，工具闭包只依赖此接口。"""

    def create(self, note_id: str, content: str) -> None: ...
    def delete(self, note_id: str) -> bool: ...
    def exists(self, note_id: str) -> bool: ...
    def clear(self) -> None: ...


class InMemoryNoteStore:
    """进程内存笔记存储（默认）：单进程演示与测试兼容。"""

    def __init__(self) -> None:
        self._notes: dict[str, str] = {}
        self._lock = threading.Lock()

    def create(self, note_id: str, content: str) -> None:
        with self._lock:
            self._notes[note_id] = content

    def delete(self, note_id: str) -> bool:
        with self._lock:
            return self._notes.pop(note_id, None) is not None

    def exists(self, note_id: str) -> bool:
        with self._lock:
            return note_id in self._notes

    def clear(self) -> None:
        with self._lock:
            self._notes.clear()


class FileNoteStore:
    """文件笔记存储（U4）：整文件 JSON，临时文件 + os.replace 原子写 + fsync。"""

    def __init__(self, path: Path | str):
        self._path = Path(path)
        self._lock = threading.Lock()
        self._notes: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return
        self._notes = {str(k): str(v) for k, v in (raw.get("notes") or {}).items()}

    def _save_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump({"notes": self._notes}, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self._path)

    def create(self, note_id: str, content: str) -> None:
        with self._lock:
            self._notes[note_id] = content
            self._save_locked()

    def delete(self, note_id: str) -> bool:
        with self._lock:
            if note_id not in self._notes:
                return False
            del self._notes[note_id]
            self._save_locked()
            return True

    def exists(self, note_id: str) -> bool:
        with self._lock:
            return note_id in self._notes

    def clear(self) -> None:
        with self._lock:
            self._notes.clear()
            self._save_locked()


_default_store = InMemoryNoteStore()


async def get_current_time() -> str:
    """返回当前 UTC ISO 时间（只读、无副作用，auto 审批）。"""
    return datetime.now(UTC).isoformat()


async def sleep_seconds(seconds: float = 0.1) -> str:
    """延时后返回确认（用于演示超时治理：睡眠超过工具超时应被拦截）。"""
    await asyncio.sleep(seconds)
    return f"slept {seconds}s"


def make_note_funcs(store: NoteStore):
    """工厂：绑定指定存储生成 create/delete（闭包隔离默认与注入存储）。"""

    async def create_note(note_id: str, content: str) -> str:
        store.create(note_id, content)
        return f"created note {note_id} ({len(content)} chars)"

    async def delete_note(note_id: str) -> str:
        """删除笔记：高危写操作，必须经 ApprovalStep 批准后才到这里。"""
        if not store.delete(note_id):
            return f"note {note_id}不存在（无需删除）"
        return f"deleted note {note_id}"

    return create_note, delete_note


create_note, delete_note = make_note_funcs(_default_store)


def note_exists(note_id: str) -> bool:
    return _default_store.exists(note_id)


def reset_notes() -> None:
    _default_store.clear()


def builtin_plugin(note_store: NoteStore | None = None) -> Plugin:
    store = note_store or _default_store
    create_fn, delete_fn = (create_note, delete_note) if store is _default_store else make_note_funcs(store)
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
                func=create_fn,
            ),
            ToolSpec(
                name=DELETE_NOTE_TOOL,
                description="删除指定笔记（需人工审批，拒绝则不会执行）",
                parameters={
                    "type": "object",
                    "properties": {"note_id": {"type": "string", "maxLength": 64}},
                    "required": ["note_id"],
                },
                func=delete_fn,
                approval=APPROVAL_REQUIRED,
            ),
        ],
    )
