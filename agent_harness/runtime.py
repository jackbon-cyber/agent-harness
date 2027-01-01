# agent_harness/runtime.py
"""第二层·执行控制层：Agent Loop / Tool Calling（文章 §五）。

Loop 纪律：
- 无工具调用 → 结束本 Turn；达 max_rounds → 强制收尾（防死循环与费用失控）；
- 同一轮多个互不依赖的工具调用并行执行（asyncio.gather），结果按 call_id 配对回填；
- 可恢复工具错误作为 Tool Result 反馈模型；权限错误终止本轮并审计（不交给模型）；
- cancel_event 只取消当前 Turn，不销毁 Session（文章 §3.2）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from agent_harness.config import Settings
from agent_harness.context import Compactor, build_summary_messages
from agent_harness.errors import (
    HarnessError,
    ModelError,
    PermissionDeniedError,
    ToolError,
)
from agent_harness.messages import (
    ROLE_ASSISTANT,
    ROLE_SYSTEM,
    ROLE_TOOL,
    Message,
    validate_pairing,
)
from agent_harness.model import ModelClient
from agent_harness.observability import Metrics, start_span, trace_id_ctx
from agent_harness.session import (
    EVENT_ASSISTANT_MESSAGE,
    EVENT_COMPACTION,
    EVENT_TOOL_RESULT,
    EVENT_TURN_CANCELLED,
    EVENT_TURN_COMPLETED,
    EVENT_TURN_STARTED,
    EVENT_USER_MESSAGE,
    Event,
    SessionStore,
    events_to_messages,
)
from agent_harness.storage import SessionStoreProtocol
from agent_harness.tools import ToolContext, ToolRegistry

logger = logging.getLogger("agent_harness.runtime")

EventSink = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass
class TurnResult:
    run_id: str
    session_id: str
    text: str
    rounds: int
    tool_calls_made: int
    compacted: bool
    cancelled: bool = False
    error: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_ms: int = 0


@dataclass
class AgentRuntime:
    """单 Agent 运行时：绑定模型、工具注册表、会话存储与配置。

    接入方用法：
        runtime = AgentRuntime(settings, model, registry, store)
        result = await runtime.run_turn(session_id, "查一下北京天气", system_prompt="...")
    """

    settings: Settings
    model: ModelClient
    registry: ToolRegistry
    store: SessionStoreProtocol
    compactor: Compactor | None = None
    metrics: Metrics = field(default_factory=Metrics)
    cancel_signal: Any = None  # RedisCancelSignal（分布式）/ None（单机本地）
    _cancel_events: dict[str, asyncio.Event] = field(default_factory=dict)
    _run_ids: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.compactor is None:
            self.compactor = Compactor(
                trigger_tokens=self.settings.compaction_trigger_tokens,
                keep_tokens=self.settings.compaction_keep_tokens,
                summarizer=self._summarize_history,
            )

    async def _summarize_history(self, old: list[Message]) -> str:
        started = time.time()
        self.metrics.inc("agent_harness_model_calls_total")
        response = await self.model.complete(build_summary_messages(old))
        self.metrics.observe_ms("agent_harness_model_seconds", (time.time() - started) * 1000)
        usage = response.usage or {}
        self.metrics.add_tokens(int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0))
        return response.text.strip() or "（摘要为空，保留最近对话）"

    def cancel(self, session_id: str) -> bool:
        """取消会话当前 Turn（不删 Session 历史）。同步版只命中本副本运行中的 Turn。

        分布式部署请用 cancel_async（经 Redis 信号中止任一副本的 Turn）。
        """
        event = self._cancel_events.get(session_id)
        if event is None:
            return False
        event.set()
        return True

    async def cancel_async(self, session_id: str) -> bool:
        """分布式取消：先经 Redis 信号广播（键+频道），再命中本地事件。返回是否命中运行中 Turn。

        无 cancel_signal 时与 cancel() 同义。信号带时间戳，运行副本 watcher 以本轮
        开始时间为界认领，_cancel 后新 Turn 不会被陈旧信号误杀。
        """
        hit = False
        local_run = self._run_ids.get(session_id)
        signal_run = ""
        if self.cancel_signal is not None:
            try:
                signal_run = await self.cancel_signal.running_run_id(session_id) or ""
            except Exception:
                logger.exception("cancel lookup failed session=%s", session_id)
                signal_run = ""
            if signal_run or local_run:
                hit = True
                try:
                    await self.cancel_signal.request_cancel(session_id, signal_run or local_run or "")
                except Exception:
                    logger.exception("cancel signal request failed session=%s", session_id)
        event = self._cancel_events.get(session_id)
        if event is not None:
            event.set()
            hit = True
        return hit

    async def run_turn(
        self,
        session_id: str,
        user_text: str,
        system_prompt: str = "You are a helpful assistant.",
        user_id: str = "",
        on_event: EventSink | None = None,
    ) -> TurnResult:
        """执行一个完整 Turn：恢复上下文 →（压缩）→ Loop → 落事件日志（含 OTel span）。"""
        with start_span("agent_harness.turn", {"session_id": session_id, "user_id": user_id}):
            return await self._run_turn_inner(session_id, user_text, system_prompt, user_id, on_event)

    async def _run_turn_inner(
        self,
        session_id: str,
        user_text: str,
        system_prompt: str = "You are a helpful assistant.",
        user_id: str = "",
        on_event: EventSink | None = None,
    ) -> TurnResult:
        """run_turn 实现体：span 包裹由 run_turn 负责。"""
        from agent_harness.session import new_id

        run_id = new_id("run_")
        token = trace_id_ctx.set(run_id)
        cancel_event = asyncio.Event()
        self._cancel_events[session_id] = cancel_event
        self._run_ids[session_id] = run_id
        started = time.time()
        self.metrics.inc("agent_harness_turns_total")
        watcher: asyncio.Task[Any] | None = None
        try:
            if self.cancel_signal is not None:
                try:
                    await self.cancel_signal.register_running(session_id, run_id)
                except Exception:
                    logger.exception("cancel register_running failed session=%s", session_id)
                watcher = asyncio.create_task(
                    self._watch_external_cancel(session_id, run_id, cancel_event, started),
                    name=f"cancel-watcher-{session_id}",
                )
            await self.store.append(session_id, Event(type=EVENT_TURN_STARTED, data={"run_id": run_id}))
            await self.store.append(session_id, Event(type=EVENT_USER_MESSAGE, data={"content": user_text}))
            await self._emit(on_event, {"type": "turn_started", "run_id": run_id, "session_id": session_id})

            history, incomplete = await self._load_history(session_id)
            messages: list[Message] = [Message(role=ROLE_SYSTEM, content=system_prompt)] + history
            assert self.compactor is not None
            outcome = await self.compactor.compact_detailed(messages)
            messages = outcome.messages
            compacted = outcome.compacted
            if compacted:
                self.metrics.inc("agent_harness_compactions_total")

            result = await self._loop(session_id, run_id, messages, user_id, cancel_event, on_event)
            result.compacted = compacted
            result.cost_ms = int((time.time() - started) * 1000)
            self.metrics.observe_ms("agent_harness_turn_seconds", result.cost_ms)
            # 压缩快照在 Turn 收尾时落盘：快照包含 system 之外的完整有效上下文
            # （摘要+保留段+本轮新增的已配对消息），重启恢复直接以此为基线。
            if compacted and not cancel_event.is_set():
                snapshot_msgs = [m for m in messages if m.role != ROLE_SYSTEM]
                if validate_pairing(snapshot_msgs):
                    # 仍有未配对（多为最后一轮工具未返回已由 Loop 保证配对，此处防御性跳过落盘）
                    logger.warning("compaction snapshot skipped: unpaired calls remain")
                else:
                    await self.store.append(session_id, Event(type=EVENT_COMPACTION, data={
                        "run_id": run_id,
                        "summary": outcome.summary,
                        "dropped_count": outcome.dropped_count,
                        "snapshot": [m.to_dict() for m in snapshot_msgs],
                    }))
            if cancel_event.is_set():
                await self.store.append(session_id, Event(type=EVENT_TURN_CANCELLED, data={"run_id": run_id}))
                self.metrics.inc("agent_harness_turns_cancelled_total")
            else:
                await self.store.append(session_id, Event(type=EVENT_TURN_COMPLETED, data={"run_id": run_id, "rounds": result.rounds}))
                if result.error:
                    self.metrics.inc("agent_harness_turns_error_total")
            extra = {"run_id": run_id, "session_id": session_id, "rounds": result.rounds, "cost_ms": result.cost_ms}
            logger.info("turn done rounds=%s incomplete_history=%s", result.rounds, incomplete, extra=extra)
            return result
        finally:
            if watcher is not None:
                watcher.cancel()
                try:
                    await watcher
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.exception("cancel watcher failed session=%s", session_id)
            if self.cancel_signal is not None:
                try:
                    await self.cancel_signal.clear(session_id, run_id, started)
                    await self.cancel_signal.unregister_running(session_id, run_id)
                except Exception:
                    logger.exception("cancel signal cleanup failed session=%s", session_id)
            if self._run_ids.get(session_id) == run_id:
                self._run_ids.pop(session_id, None)
            self._cancel_events.pop(session_id, None)
            trace_id_ctx.reset(token)

    async def _watch_external_cancel(
        self, session_id: str, run_id: str, cancel_event: asyncio.Event, started: float
    ) -> None:
        """感知任一副本发出的取消信号：命中即置位本地事件（信号带 started 下界防陈旧误杀）。"""
        assert self.cancel_signal is not None
        try:
            await self.cancel_signal.watch(session_id, run_id, cancel_event.set, not_before=started)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("cancel watcher error session=%s", session_id)

    async def _load_history(self, session_id: str) -> tuple[list[Message], bool]:
        events = await self.store.read_events(session_id)
        messages, incomplete = events_to_messages(events)
        return messages, incomplete

    async def _emit(self, sink: EventSink | None, payload: dict[str, Any]) -> None:
        if sink is not None:
            try:
                await sink(payload)
            except Exception:  # 事件通道失败不能影响主循环，仅记录
                logger.exception("event sink failed: %s", payload.get("type"))

    async def _loop(
        self,
        session_id: str,
        run_id: str,
        messages: list[Message],
        user_id: str,
        cancel_event: asyncio.Event,
        on_event: EventSink | None,
    ) -> TurnResult:
        tool_calls_made = 0
        prompt_tokens = 0
        completion_tokens = 0
        rounds = 0
        for round_no in range(1, self.settings.max_rounds + 1):
            rounds = round_no
            if cancel_event.is_set():
                return TurnResult(run_id, session_id, "", rounds, tool_calls_made, False, cancelled=True, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
            model_started = time.time()
            self.metrics.inc("agent_harness_model_calls_total")
            try:
                response = await self.model.complete(messages, tools=self.registry.schemas(), cancel_event=cancel_event)
            except ModelError as exc:
                if cancel_event.is_set():
                    return TurnResult(run_id, session_id, "", rounds, tool_calls_made, False, cancelled=True, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
                self.metrics.inc("agent_harness_model_errors_total")
                return TurnResult(run_id, session_id, f"模型调用失败：{exc}", rounds, tool_calls_made, False, error=str(exc), prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
            if cancel_event.is_set():
                return TurnResult(run_id, session_id, "", rounds, tool_calls_made, False, cancelled=True, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
            self.metrics.observe_ms("agent_harness_model_seconds", (time.time() - model_started) * 1000)
            _usage = response.usage or {}
            _p, _c = int(_usage.get("prompt_tokens") or 0), int(_usage.get("completion_tokens") or 0)
            prompt_tokens += _p
            completion_tokens += _c
            self.metrics.add_tokens(_p, _c)
            assistant = Message(role=ROLE_ASSISTANT, content=response.text, tool_calls=response.tool_calls)
            messages.append(assistant)
            await self.store.append(
                session_id,
                Event(type=EVENT_ASSISTANT_MESSAGE, data={
                    "content": response.text,
                    "tool_calls": [{"call_id": c.call_id, "name": c.name, "arguments": c.arguments} for c in response.tool_calls],
                }),
            )
            await self._emit(on_event, {"type": "assistant", "run_id": run_id, "round": round_no, "text": response.text,
                                        "tool_calls": [c.name for c in response.tool_calls]})
            if not response.tool_calls:
                return TurnResult(run_id, session_id, response.text, rounds, tool_calls_made, False, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
            # 同轮工具调用并行执行，逐个按 call_id 配对回填
            outcomes = await asyncio.gather(
                *[self._execute_one(session_id, call, user_id, cancel_event, on_event) for call in response.tool_calls],
                return_exceptions=True,
            )
            tool_calls_made += len(response.tool_calls)
            for call, outcome in zip(response.tool_calls, outcomes):
                if isinstance(outcome, PermissionDeniedError):
                    return TurnResult(run_id, session_id, f"工具调用被拒绝：{outcome}", rounds, tool_calls_made, False, error=str(outcome))
                if isinstance(outcome, BaseException):
                    content = f"工具错误（可重试）: {outcome}"
                else:
                    content = _stringify(outcome)
                tool_message = Message(role=ROLE_TOOL, content=content, tool_call_id=call.call_id, name=call.name)
                messages.append(tool_message)
                await self.store.append(
                    session_id,
                    Event(type=EVENT_TOOL_RESULT, data={"tool_call_id": call.call_id, "name": call.name, "content": content}),
                )
        return TurnResult(run_id, session_id, "已达到最大循环次数，任务强制收尾。", rounds, tool_calls_made, False,
                          error=f"超过 max_rounds={self.settings.max_rounds}", prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)

    async def _execute_one(self, session_id: str, call: Any, user_id: str, cancel_event: asyncio.Event, on_event: EventSink | None) -> Any:
        await self._emit(on_event, {"type": "tool_call", "session_id": session_id, "tool": call.name, "call_id": call.call_id, "arguments": call.arguments})
        context = ToolContext(session_id=session_id, user_id=user_id, cancel_event=cancel_event)
        started = time.time()
        self.metrics.inc("agent_harness_tool_calls_total")
        try:
            result = await self.registry.execute(call, context)
        except PermissionDeniedError:
            self.metrics.inc("agent_harness_tool_denied_total")
            self.metrics.observe_ms("agent_harness_tool_seconds", (time.time() - started) * 1000)
            raise
        except ToolError as exc:
            self.metrics.observe_ms("agent_harness_tool_seconds", (time.time() - started) * 1000)
            if not exc.recoverable:
                self.metrics.inc("agent_harness_tool_denied_total")
                raise PermissionDeniedError(str(exc)) from exc
            self.metrics.inc("agent_harness_tool_errors_total")
            return exc
        self.metrics.observe_ms("agent_harness_tool_seconds", (time.time() - started) * 1000)
        await self._emit(on_event, {"type": "tool_result", "session_id": session_id, "tool": call.name, "call_id": call.call_id})
        return result

    async def ask(self, session_id: str, text: str, **kwargs: Any) -> TurnResult:
        """run_turn 的别名，供简单接入方使用。"""
        return await self.run_turn(session_id, text, **kwargs)


def _stringify(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


class HarnessFacade:
    """门面：接入方一行构造完整运行时（模型未配置密钥时报错而非静默降级）。"""

    def __init__(self, settings: Settings, registry: ToolRegistry, store: SessionStoreProtocol | None = None, model: ModelClient | None = None):
        self.settings = settings
        self.registry = registry
        self.store = store or SessionStore(settings.data_dir)
        if model is not None:
            self.model = model
        elif settings.llm_enabled:
            from agent_harness.model import OpenAICompatibleModel

            self.model = OpenAICompatibleModel(
                base_url=settings.llm_base_url,
                api_key=settings.llm_api_key,
                model=settings.llm_model,
                timeout_seconds=settings.llm_timeout_seconds,
                max_retries=settings.model_max_retries,
            )
        else:
            raise HarnessError(
                "未配置 LLM_API_KEY 且未注入 model：请设置环境变量 LLM_API_KEY，"
                "或注入 FakeModel（仅测试）、或完成真实模型配置。禁止静默降级。"
            )
        self.runtime = AgentRuntime(settings=settings, model=self.model, registry=registry, store=self.store)

    async def prompt(self, session_id: str, text: str, **kwargs: Any) -> TurnResult:
        return await self.runtime.run_turn(session_id, text, **kwargs)
