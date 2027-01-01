# agent_harness/mcp.py
"""第六层·扩展接入层：MCP 接入（文章 §十）。

为什么只做适配层不做传输：MCP 解决「发现与调用」标准化，不解决权限/审批/安全；
治理仍走 ToolRegistry 的 Pipeline（ApprovalStep 等）。本模块负责：
配置解析 → 工具发现（list_tools）→ 适配为内部 ToolSpec → 注册到 Registry。
真实 MCP Server 的 stdio/HTTP 传输由接入方实现 McpClient 协议后注入。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from agent_harness.errors import ToolError
from agent_harness.tools import APPROVAL_AUTO, Plugin, ToolRegistry, ToolSpec

logger = logging.getLogger("agent_harness.mcp")


@dataclass
class McpServerConfig:
    name: str
    command: str = ""
    args: list[str] = field(default_factory=list)
    url: str = ""
    cwd: str = ""


@dataclass
class McpToolDescriptor:
    """MCP Server 暴露的工具描述（发现阶段产物）。"""

    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)
    server_name: str = ""


class McpClient(Protocol):
    """MCP 客户端协议：接入方用官方 SDK 或自研传输实现。"""

    async def list_tools(self, server: McpServerConfig) -> list[McpToolDescriptor]:
        ...

    async def call_tool(self, server: McpServerConfig, name: str, arguments: dict[str, Any]) -> Any:
        ...


def load_mcp_config(path: Path | str) -> list[McpServerConfig]:
    """读取 mcpServers 配置（与文章 §10.2 的 JSON 形态一致）。"""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    servers = raw.get("mcpServers") or {}
    configs: list[McpServerConfig] = []
    for name, cfg in servers.items():
        configs.append(
            McpServerConfig(
                name=name,
                command=cfg.get("command", ""),
                args=list(cfg.get("args") or []),
                url=cfg.get("url", ""),
                cwd=cfg.get("cwd", ""),
            )
        )
    return configs


async def adapt_mcp_tools(
    client: McpClient,
    server: McpServerConfig,
    approval_by_tool: dict[str, str] | None = None,
) -> list[ToolSpec]:
    """发现并适配单个 Server 的全部工具为内部 ToolSpec（统一治理入口）。"""

    discovered = await client.list_tools(server)
    specs: list[ToolSpec] = []
    for descriptor in discovered:
        tool_name = f"mcp_{server.name}_{descriptor.name}"

        def _make_func(server_name: str, remote_name: str, client_ref: McpClient, server_ref: McpServerConfig):
            async def _call(**kwargs: Any) -> Any:
                return await client_ref.call_tool(server_ref, remote_name, kwargs)

            return _call

        specs.append(
            ToolSpec(
                name=tool_name,
                description=f"[MCP:{server.name}] {descriptor.description or descriptor.name}",
                parameters=descriptor.input_schema or {"type": "object", "properties": {}, "required": []},
                func=_make_func(server.name, descriptor.name, client, server),
                approval=(approval_by_tool or {}).get(descriptor.name, APPROVAL_AUTO),
            )
        )
    logger.info("MCP server %s 发现工具 %d 个", server.name, len(specs))
    return specs


async def register_mcp_servers(
    registry: ToolRegistry,
    client: McpClient,
    servers: list[McpServerConfig],
    approval_by_tool: dict[str, str] | None = None,
) -> list[str]:
    """将多个 MCP Server 的工具批量注册进 Registry（经 PluginContainer 统一校验）。"""
    from agent_harness.tools import PluginContainer

    container = PluginContainer(registry)
    loaded: list[str] = []
    for server in servers:
        specs = await adapt_mcp_tools(client, server, approval_by_tool)
        container.add(Plugin(name=f"mcp-{server.name}", tools=specs))
        loaded.append(server.name)
    container.load_all()
    return loaded


class InMemoryMcpClient:
    """内存 MCP Client：测试与示例专用，模拟 Server 的发现/调用，不冒充真实协议传输。"""

    def __init__(self, servers: dict[str, dict[str, Any]]):
        # servers: {server_name: {"tools": [descriptor...], "handlers": {tool: callable}}}
        self._servers = servers

    async def list_tools(self, server: McpServerConfig) -> list[McpToolDescriptor]:
        entry = self._servers.get(server.name)
        if entry is None:
            raise ToolError(f"MCP Server 未知的内存配置: {server.name}")
        return list(entry.get("tools") or [])

    async def call_tool(self, server: McpServerConfig, name: str, arguments: dict[str, Any]) -> Any:
        entry = self._servers.get(server.name) or {}
        handler = (entry.get("handlers") or {}).get(name)
        if handler is None:
            raise ToolError(f"MCP 工具无处理器: {server.name}.{name}")
        result = handler(**arguments)
        if hasattr(result, "__await__"):
            result = await result
        return result
