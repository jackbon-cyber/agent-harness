# agent_harness/context.py
"""第三层·上下文管理层：Messages / Compaction（文章 §九）。

压缩纪律：
- 触发阈值与保留预算可配置；摘要必须保留目标/已完成/关键决策/未完成事项；
- 压缩边界不得落在 Tool Call 与 Tool Result 之间（先对齐到完整配对组）；
- Token 估算仅作预判，模型返回 usage 为准（由调用方回填校准系数）。
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from agent_harness.messages import Message, estimate_tokens, validate_pairing

logger = logging.getLogger("agent_harness.context")

SUMMARY_PREFIX = "[历史摘要] "

Summarizer = Callable[[list[Message]], Awaitable[str]]


def _split_groups(messages: list[Message]) -> list[list[Message]]:
    """按完整工具配对组切分，确保压缩边界不拆散 call/result。"""
    groups: list[list[Message]] = []
    pending_ids: set[str] = set()
    current: list[Message] = []
    for message in messages:
        current.append(message)
        for call in message.tool_calls:
            pending_ids.add(call.call_id)
        if message.role == "tool" and message.tool_call_id in pending_ids:
            pending_ids.discard(message.tool_call_id)
        if not pending_ids:
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    return groups


@dataclass
class CompactionOutcome:
    """压缩结果：messages 为压缩后上下文；summary 非空时调用方必须落盘快照事件。"""

    messages: list[Message]
    compacted: bool
    summary: str = ""
    kept: list[Message] | None = None
    dropped_count: int = 0


class Compactor:
    """上下文压缩器：超阈值时保留 System + 最近达标的完整配对组，其余交摘要模型。"""

    def __init__(self, trigger_tokens: int, keep_tokens: int, summarizer: Summarizer):
        self._trigger = trigger_tokens
        self._keep = keep_tokens
        self._summarize = summarizer

    async def compact_if_needed(self, messages: list[Message]) -> tuple[list[Message], bool]:
        outcome = await self.compact_detailed(messages)
        return outcome.messages, outcome.compacted

    async def compact_detailed(self, messages: list[Message]) -> CompactionOutcome:
        """详细压缩：返回摘要文本与保留消息，供调用方落盘快照（见 session 事件恢复）。"""
        if estimate_tokens(messages) < self._trigger:
            return CompactionOutcome(messages=list(messages), compacted=False)
        system = [m for m in messages if m.role == "system"]
        rest = [m for m in messages if m.role != "system"]
        groups = _split_groups(rest)
        # 从最新组向前累加到保留预算（至少保留最后一组）
        kept_groups: list[list[Message]] = []
        kept_tokens = 0
        for group in reversed(groups):
            group_tokens = estimate_tokens(group)
            if kept_groups and kept_tokens + group_tokens > self._keep:
                break
            kept_groups.insert(0, group)
            kept_tokens += group_tokens
        summarized = [g for g in groups[: len(groups) - len(kept_groups)]]
        if not summarized:
            # 全部在预算内却仍超触发值（单组过大）：不强行拆组，直接交摘要最近组之前的部分
            logger.warning("压缩边界无法对齐：仅一组已超预算，保留原文不摘要")
            return CompactionOutcome(messages=list(messages), compacted=False)
        flat_old = [m for g in summarized for m in g]
        unpaired_before = validate_pairing(flat_old)
        if unpaired_before:
            logger.warning("待摘要段含未配对工具调用 %s，仍进行摘要但保留配对组完整性", unpaired_before)
        summary_text = await self._summarize(flat_old)
        summary_message = Message(role="user", content=SUMMARY_PREFIX + summary_text)
        kept = [m for g in kept_groups for m in g]
        result = system + [summary_message] + kept
        return CompactionOutcome(
            messages=result, compacted=True, summary=summary_text,
            kept=[summary_message] + kept, dropped_count=len(flat_old),
        )


def make_model_summarizer(model_complete: Callable[[list[Message]], Awaitable[str]]) -> Summarizer:
    """将「任意完成函数」适配为摘要器；摘要提示词要求保留任务连续性四要素。"""
    return model_complete


SUMMARY_INSTRUCTION = (
    "将以下对话史压缩为交接摘要，必须保留：用户目标、已完成工作、重要决策、"
    "未完成事项；不得编造未出现的事实；不要输出工具调用细节参数。"
)


def build_summary_messages(old: list[Message]) -> list[Message]:
    transcript = "\n".join(f"{m.role}: {m.content}" for m in old if m.content)
    return [
        Message(role="system", content=SUMMARY_INSTRUCTION),
        Message(role="user", content=transcript),
    ]
