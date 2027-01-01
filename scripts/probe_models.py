# scripts/probe_models.py
"""低成本模型探针：对候选模型做最小真实调用（简单对话 + 工具调用），输出延时/usage。

密钥只从环境变量 LLM_API_KEY 读取，禁止写入仓库。选型依据脚本输出后人工确认。
"""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent_harness.builtin_tools import builtin_plugin
from agent_harness.messages import Message
from agent_harness.model import OpenAICompatibleModel
from agent_harness.tools import PluginContainer, ToolRegistry

CANDIDATES = ["qwen-flash-2025-07-28", "deepseek-v4.1-flash-1214", "qwen3-coder-flash-2025-07-28"]


async def probe(model_name: str, base: str, key: str, schemas):
    client = OpenAICompatibleModel(base, key, model_name, timeout_seconds=30)
    started = time.time()
    try:
        simple = await client.complete([Message(role="user", content="只回复两个字：收到")])
    except Exception as exc:  # noqa: BLE001 探针脚本需捕获全部失败并结构化输出，不做生产路径处理
        return {"model": model_name, "ok": False, "stage": "simple", "error": str(exc)[:300]}
    simple_ms = int((time.time() - started) * 1000)
    started = time.time()
    try:
        tool_resp = await client.complete(
            [Message(role="user", content="现在几点？必须调用 get_current_time 工具获取时间，不要臆造。")],
            tools=schemas,
        )
    except Exception as exc:  # noqa: BLE001 同上：探针需结构化呈现失败
        return {"model": model_name, "ok": False, "stage": "tool", "error": str(exc)[:300], "simple_ms": simple_ms}
    tool_ms = int((time.time() - started) * 1000)
    return {
        "model": model_name,
        "ok": True,
        "simple_ms": simple_ms,
        "tool_ms": tool_ms,
        "simple_text": simple.text[:50],
        "tool_calls": [c.name for c in tool_resp.tool_calls],
        "usage": tool_resp.usage,
    }


async def main():
    base = os.environ["LLM_BASE_URL"].rstrip("/")
    key = os.environ["LLM_API_KEY"]
    registry = ToolRegistry()
    container = PluginContainer(registry)
    container.add(builtin_plugin())
    container.load_all()
    for name in CANDIDATES:
        print(await probe(name, base, key, registry.schemas()))


if __name__ == "__main__":
    asyncio.run(main())
