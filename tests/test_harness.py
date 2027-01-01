# tests/test_harness.py
"""底座核心单测：模型交互/执行循环/工具治理/会话恢复/上下文压缩/协作/审批。

每条用例对应文章一节，命名即依据；FakeModel 为伪造脚本，不冒充真实模型能力。
"""
from __future__ import annotations

import asyncio

import pytest

from agent_harness.builtin_tools import builtin_plugin
from agent_harness.context import Compactor
from agent_harness.errors import (
    PermissionDeniedError,
    ToolError,
    ToolValidationError,
)
from agent_harness.mcp import InMemoryMcpClient, McpServerConfig, McpToolDescriptor, register_mcp_servers
from agent_harness.messages import Message, ToolCall, estimate_tokens, validate_pairing
from agent_harness.model import FakeModel, ModelResponse
from agent_harness.session import SessionStore, events_to_messages
from agent_harness.subagents import SubAgent, SubAgentSpec, SubAgentToolFactory
from agent_harness.tools import (
    APPROVAL_REQUIRED,
    DenyAllApprovalGate,
    PluginContainer,
    ToolContext,
    ToolRegistry,
    ToolSpec,
    validate_arguments,
)


# ---- 模型交互层（§二）：流式分片缓冲 + 取消 ----
async def test_stream_yields_text_and_respects_cancel(fake_model):
    fake_model.push(ModelResponse(text="收到"))
    out = [ch async for ch in fake_model.stream([Message(role="user", content="hi")])]
    assert "".join(out) == "收到"
    ev = asyncio.Event()
    ev.set()
    with pytest.raises(Exception):
        await fake_model.complete([Message(role="user", content="x")], cancel_event=ev)


# ---- messages 配对校验（§十三.1）----
def test_validate_pairing_detects_unpaired():
    msgs = [
        Message(role="assistant", tool_calls=[ToolCall("c1", "get_current_time", {})]),
        Message(role="tool", content="ok", tool_call_id="c1"),
        Message(role="assistant", tool_calls=[ToolCall("c2", "x", {})]),
    ]
    assert validate_pairing(msgs) == ["c2"]


def test_estimate_tokens_positive():
    assert estimate_tokens([Message(role="user", content="你好世界" * 10)]) >= 1


# ---- 工具治理（§七）：校验/未注册/超时/审批/插件依赖 ----
def test_validate_arguments_required_and_type():
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
    with pytest.raises(ToolValidationError):
        validate_arguments("t", schema, {})
    with pytest.raises(ToolValidationError):
        validate_arguments("t", schema, {"n": "x"})  # type: ignore[arg-type]
    with pytest.raises(ToolValidationError):
        validate_arguments("t", schema, {"n": 1, "extra": 2})
    validate_arguments("t", schema, {"n": 1})  # ok


async def test_registry_execute_unknown_tool_recoverable(registry):
    with pytest.raises(ToolError) as ei:
        await registry.execute(ToolCall("c1", "no_such_tool", {}), ToolContext())
    assert ei.value.recoverable is True
    assert registry.audit.records[-1]["status"] == "error"


async def test_registry_approval_denied_not_recoverable():
    reg = ToolRegistry(approval_gate=DenyAllApprovalGate())

    async def danger() -> str:
        return "should not run"

    reg.register(ToolSpec("danger", "危险工具", {"type": "object", "properties": {}, "required": []}, danger, approval=APPROVAL_REQUIRED))
    with pytest.raises(PermissionDeniedError) as ei:
        await reg.execute(ToolCall("c1", "danger", {}), ToolContext())
    assert ei.value.recoverable is False


async def test_registry_timeout():
    reg = ToolRegistry(default_timeout_seconds=0.2)
    c = PluginContainer(reg)
    c.add(builtin_plugin())
    c.load_all()
    with pytest.raises(ToolError) as ei:
        await reg.execute(ToolCall("c1", "sleep_seconds", {"seconds": 5}), ToolContext())
    assert "超时" in str(ei.value)


async def test_registry_happy_path(registry):
    out = await registry.execute(ToolCall("c1", "get_current_time", {}), ToolContext())
    assert "T" in str(out)


def test_plugin_container_detects_cycle_and_missing():
    reg = ToolRegistry()
    c = PluginContainer(reg)
    from agent_harness.tools import Plugin

    c.add(Plugin(name="a", tools=[], depends_on=["b"]))
    c.add(Plugin(name="b", tools=[], depends_on=["a"]))
    with pytest.raises(ToolError, match="循环"):
        c.load_all()
    c2 = PluginContainer(reg)
    c2.add(Plugin(name="x", tools=[], depends_on=["ghost"]))
    with pytest.raises(ToolError, match="未注册"):
        c2.load_all()


def test_plugin_duplicate_tool_rejected(registry):
    with pytest.raises(ToolError, match="重复"):
        registry.register(registry.get("get_current_time"))  # type: ignore[arg-type]


# ---- Agent Loop（§五）：工具→反馈→收敛，及 max_rounds 强制收尾 ----
async def test_loop_tool_then_final(facade, fake_model):
    fake_model.push(ModelResponse(text="", tool_calls=[ToolCall("call_1", "get_current_time", {})]))
    fake_model.push(ModelResponse(text="当前时间已在上方工具结果中。"))
    result = await facade.runtime.run_turn("s-loop", "现在几点？")
    assert result.tool_calls_made == 1
    assert result.rounds == 2
    assert "时间" in result.text
    # 会话可恢复：历史含完整配对组
    events = await facade.store.read_events("s-loop")
    messages, incomplete = events_to_messages(events)
    assert not incomplete
    assert validate_pairing(messages) == []


async def test_loop_validation_error_feedback_then_recover(facade, fake_model):
    fake_model.push(ModelResponse(text="", tool_calls=[ToolCall("bad", "sleep_seconds", {})]))  # 缺 seconds
    fake_model.push(ModelResponse(text="参数错误已纠正"))
    result = await facade.runtime.run_turn("s-val", "睡一下")
    assert "纠正" in result.text


async def test_loop_max_rounds_forces_stop(settings, registry, store, fake_model):
    from agent_harness.runtime import HarnessFacade

    f = HarnessFacade(settings, registry, store=store, model=fake_model)
    for i in range(10):
        fake_model.push(ModelResponse(text="", tool_calls=[ToolCall(f"c{i}", "get_current_time", {})]))
    result = await f.runtime.run_turn("s-max", "一直查时间")
    assert result.rounds == settings.max_rounds
    assert result.error  # 强制收尾原因可见


# ---- Session 中断恢复（§6.3）：未完成工具调用不进入上下文 ----
async def test_session_recovers_and_drops_unpaired(store):
    from agent_harness.session import (
        EVENT_ASSISTANT_MESSAGE,
        EVENT_TOOL_RESULT,
        EVENT_TURN_STARTED,
        EVENT_USER_MESSAGE,
        Event,
    )

    sid = "s-recover"
    await store.append(sid, Event(type=EVENT_TURN_STARTED, data={"run_id": "r1"}))
    await store.append(sid, Event(type=EVENT_USER_MESSAGE, data={"content": "在吗"}))
    await store.append(sid, Event(type=EVENT_ASSISTANT_MESSAGE, data={"content": "在", "tool_calls": [{"call_id": "c1", "name": "get_current_time", "arguments": {}}]}))
    # c1 无结果、进程退出 → 未完成 Turn，恢复时应报告 incomplete 且截断残缺组
    messages, incomplete = events_to_messages(await store.read_events(sid))
    assert incomplete is True
    assert validate_pairing(messages) == []


# ---- 上下文压缩（§九）：不拆散配对组 ----
async def test_compaction_keeps_pairing():
    async def summarize(old):
        return "摘要：" + ";".join(m.content for m in old if m.content)[:50]

    compactor = Compactor(trigger_tokens=10, keep_tokens=20, summarizer=summarize)
    msgs = [Message(role="system", content="sys")]
    for i in range(8):
        msgs.append(Message(role="user", content=f"问题{i} " * 10))
        msgs.append(Message(role="assistant", tool_calls=[ToolCall(f"c{i}", "get_current_time", {})]))
        msgs.append(Message(role="tool", content=f"结果{i}", tool_call_id=f"c{i}"))
    out, did = await compactor.compact_if_needed(msgs)
    assert did is True
    assert out[0].role == "system"
    assert "[历史摘要]" in out[1].content
    assert validate_pairing(out) == []


async def test_compaction_skips_when_under_trigger():
    async def summarize(old):
        return "x"

    compactor = Compactor(trigger_tokens=10_000, keep_tokens=20, summarizer=summarize)
    msgs = [Message(role="user", content="hi")]
    out, did = await compactor.compact_if_needed(msgs)
    assert did is False and out == msgs


# ---- SubAgent（§十一）----
async def test_subagent_delegates_with_isolated_context(facade, settings, store):
    from agent_harness.runtime import AgentRuntime

    sub_model = FakeModel([ModelResponse(text="子结论：时间已获取")])
    sub_registry = ToolRegistry()
    PluginContainer(sub_registry).add(builtin_plugin())
    PluginContainer(sub_registry).load_all() if False else None
    # builtin 插件注册（sub_registry 为空 registry）
    c = PluginContainer(sub_registry)
    c.add(builtin_plugin())
    c.load_all()

    def factory(reg):
        return AgentRuntime(settings=settings, model=sub_model, registry=reg, store=store)

    sub = SubAgent(spec=SubAgentSpec(name="timer", description="查时间", system_prompt="你是计时助手", registry=sub_registry), runtime_factory=factory)
    out = await sub.delegate(task="查当前时间", background="用户问现在几点", expected_output="时间字符串")
    assert "子结论" in out
    # 主会话不应被子过程污染：子 session 独立
    assert sub.session_id.startswith("sub_")


# ---- MCP 适配（§十）----
async def test_mcp_adapt_and_register():
    async def echo(text: str = "") -> str:
        return f"echo:{text}"

    client = InMemoryMcpClient({
        "demo": {
            "tools": [McpToolDescriptor(name="echo", description="回显", input_schema={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}, server_name="demo")],
            "handlers": {"echo": echo},
        }
    })
    reg = ToolRegistry()
    names = await register_mcp_servers(reg, client, [McpServerConfig(name="demo")])
    assert names == ["demo"]
    assert "mcp_demo_echo" in reg.names()
    out = await reg.execute(ToolCall("c1", "mcp_demo_echo", {"text": "hi"}), ToolContext())
    assert out == "echo:hi"
