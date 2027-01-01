# agent_harness/messages.py
"""统一消息模型（文章 §四/§九）：内部表示与 OpenAI 兼容格式互转。

为什么独立成模块：Tool Call 与 Tool Result 的配对关系（tool_call_id）是恢复、
压缩、中断三大机制的共同约束源头，必须集中校验，不能散落在各层。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

ROLE_SYSTEM = "system"
ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"
ROLE_TOOL = "tool"


@dataclass
class ToolCall:
    """模型发出的一次工具调用请求（仅是请求，尚未执行）。"""

    call_id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class Message:
    """一条上下文消息。tool_calls 仅 assistant 可携带；tool_call_id 仅 tool 可携带。"""

    role: str
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str = ""
    name: str = ""

    def to_openai(self) -> dict[str, Any]:
        """转 OpenAI Chat Completions 格式（模型交互层直接使用）。"""
        out: dict[str, Any] = {"role": self.role, "content": self.content}
        if self.tool_calls:
            out["tool_calls"] = [
                {
                    "id": call.call_id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": _dumps(call.arguments)},
                }
                for call in self.tool_calls
            ]
        if self.tool_call_id:
            out["tool_call_id"] = self.tool_call_id
        if self.name and self.role == ROLE_TOOL:
            out["name"] = self.name
        return out

    def to_dict(self) -> dict[str, Any]:
        """序列化为可落盘 dict（压缩快照持久化专用，与 from_dict 对称）。"""
        return {
            "role": self.role,
            "content": self.content,
            "tool_call_id": self.tool_call_id,
            "name": self.name,
            "tool_calls": [
                {"call_id": c.call_id, "name": c.name, "arguments": c.arguments} for c in self.tool_calls
            ],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Message":
        """从事件日志/外部协议还原消息（会话恢复路径）。"""
        calls = []
        for raw in data.get("tool_calls") or []:
            args = raw.get("arguments") or {}
            if isinstance(args, str):
                args = _loads(args)
            calls.append(ToolCall(call_id=raw.get("call_id") or raw.get("id", ""), name=raw.get("name", ""), arguments=args))
        return cls(
            role=data.get("role", ROLE_USER),
            content=data.get("content", "") or "",
            tool_calls=calls,
            tool_call_id=data.get("tool_call_id", "") or "",
            name=data.get("name", "") or "",
        )


def _dumps(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)


def _loads(value: str) -> dict[str, Any]:
    import json

    try:
        parsed = json.loads(value)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def validate_pairing(messages: list[Message]) -> list[str]:
    """校验 Tool Call / Tool Result 配对（文章 §十三.1），返回未配对的 call_id 列表。

    恢复与压缩都必须先过这一关：未配对的调用说明该 Turn 被中断，
    不能作为有效上下文直接喂给模型。
    """
    requested: list[str] = []
    answered: set[str] = set()
    for message in messages:
        for call in message.tool_calls:
            requested.append(call.call_id)
        if message.role == ROLE_TOOL and message.tool_call_id:
            answered.add(message.tool_call_id)
    return [call_id for call_id in requested if call_id not in answered]


def estimate_tokens(messages: list[Message]) -> int:
    """字符数粗估 Token（4 字符 ≈ 1 Token），仅作压缩触发预判。

    精确 Usage 以模型返回的 usage 字段为准并由调用方校准（文章 §9.2）。
    """
    from agent_harness.config import CHARS_PER_TOKEN_ESTIMATE

    total_chars = 0
    for message in messages:
        total_chars += len(message.content) + len(message.name) + len(message.tool_call_id)
        for call in message.tool_calls:
            total_chars += len(call.name) + len(_dumps(call.arguments))
    return max(1, total_chars // max(1, CHARS_PER_TOKEN_ESTIMATE))
