# agent_harness/tools.py
"""第五层·工具治理层：Registry / Plugin / Approval / Pipeline（文章 §七）。

治理原则（对应原文）：
- 模型只有建议权：Registry 统一入口做名称检查→参数解析→Schema 校验→审批→超时→执行；
- 可恢复错误反馈模型（ToolValidationError 等），权限违规不反馈、只审计（PermissionDeniedError）；
- Pipeline 可插拔：新增限流/重试/审计只加 Step，不改 execute 主流程（策略模式优于 if 堆砌）。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from agent_harness.errors import (
    PermissionDeniedError,
    ToolError,
    ToolNotFoundError,
    ToolValidationError,
)
from agent_harness.messages import ToolCall

logger = logging.getLogger("agent_harness.tools")

ToolFunc = Callable[..., Awaitable[Any]]
APPROVAL_AUTO = "auto"        # 无需审批直接执行
APPROVAL_REQUIRED = "required"  # 执行前需审批（人工或策略回调放行）

# 参数类型白名单（JSON Schema 子集校验，避免引入重型校验框架）
_TYPE_CHECKS: dict[str, Callable[[Any], bool]] = {
    "string": lambda v: isinstance(v, str),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


@dataclass
class ToolSpec:
    """工具定义 = 模型可见的 Schema + 运行时治理配置。"""

    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema（type=object）
    func: ToolFunc
    approval: str = APPROVAL_AUTO
    timeout_seconds: float | None = None  # None 时使用全局配置


@dataclass
class ToolContext:
    """一次工具执行的上下文（审计/审批/超时都从这里取数）。"""

    session_id: str = ""
    user_id: str = ""
    cancel_event: asyncio.Event | None = None


class ApprovalGate(Protocol):
    """审批策略接口：返回 True 放行。默认实现见 AutoApprovalGate。"""

    async def approve(self, call: ToolCall, spec: ToolSpec, context: ToolContext) -> bool:
        ...


class AutoApprovalGate:
    """默认免审批（仅适用于只读/无副作用工具；写操作必须在接入层注入真实审批）。"""

    async def approve(self, call: ToolCall, spec: ToolSpec, context: ToolContext) -> bool:
        return True


class DenyAllApprovalGate:
    """全拒绝：用于验证审批拒绝路径与审计（测试专用语义类）。"""

    async def approve(self, call: ToolCall, spec: ToolSpec, context: ToolContext) -> bool:
        return False


# ---------------- Pipeline Steps（可组合治理链） ----------------

@dataclass
class PipelineContext:
    call: ToolCall
    spec: ToolSpec | None
    arguments: dict[str, Any] = field(default_factory=dict)
    result: Any = None
    error: ToolError | None = None
    tool_context: ToolContext = field(default_factory=ToolContext)


class PipelineStep(Protocol):
    async def run(self, ctx: PipelineContext, nxt: Callable[[PipelineContext], Awaitable[None]]) -> None:
        ...


class LookupStep:
    """步骤1：工具名称检查（未注册 → ToolNotFoundError，可恢复反馈模型）。"""

    def __init__(self, registry: ToolRegistry):
        self._registry = registry

    async def run(self, ctx: PipelineContext, nxt: Callable[[PipelineContext], Awaitable[None]]) -> None:
        spec = self._registry.get(ctx.call.name)
        if spec is None:
            raise ToolNotFoundError(f"工具未注册: {ctx.call.name}（已注册: {', '.join(self._registry.names()) or '无'}）")
        ctx.spec = spec
        await nxt(ctx)


class ValidateStep:
    """步骤2：参数 Schema 校验（失败 → ToolValidationError，可恢复）。"""

    async def run(self, ctx: PipelineContext, nxt: Callable[[PipelineContext], Awaitable[None]]) -> None:
        assert ctx.spec is not None
        validate_arguments(ctx.call.name, ctx.spec.parameters, ctx.call.arguments)
        ctx.arguments = dict(ctx.call.arguments)
        await nxt(ctx)


class ApprovalStep:
    """步骤3：审批（拒绝 → PermissionDeniedError，不可恢复，审计留痕）。"""

    def __init__(self, gate: ApprovalGate):
        self._gate = gate

    async def run(self, ctx: PipelineContext, nxt: Callable[[PipelineContext], Awaitable[None]]) -> None:
        assert ctx.spec is not None
        if ctx.spec.approval == APPROVAL_REQUIRED:
            approved = await self._gate.approve(ctx.call, ctx.spec, ctx.tool_context)
            if not approved:
                raise PermissionDeniedError(f"工具 {ctx.call.name} 的调用未获审批，已拒绝执行")
        await nxt(ctx)


class TimeoutExecuteStep:
    """步骤4：带超时执行（超时 → ToolError 可恢复；函数真异常包装为可恢复错误）。"""

    def __init__(self, default_timeout_seconds: float):
        self._default_timeout = default_timeout_seconds

    async def run(self, ctx: PipelineContext, nxt: Callable[[PipelineContext], Awaitable[None]]) -> None:
        assert ctx.spec is not None
        timeout = ctx.spec.timeout_seconds or self._default_timeout
        try:
            ctx.result = await asyncio.wait_for(ctx.spec.func(**ctx.arguments), timeout=timeout)
        except TimeoutError as exc:
            raise ToolError(f"工具 {ctx.call.name} 执行超时（>{timeout}s）") from exc
        except ToolError:
            raise
        except Exception as exc:  # 工具内部异常统一包装，保留链路给上层记录
            raise ToolError(f"工具 {ctx.call.name} 执行失败: {exc}") from exc
        await nxt(ctx)


LOCAL_AUDIT_MAX_RECORDS = 1000


class AuditStep:
    """步骤5：审计（执行前后各落一条；异常时以 error 字段记录后重抛，不吞异常）。

    配置 Redis 审计存储后记录同时外置共享（任一副本的 /v1/audit 可见）；
    本地 `records` 视图保留至上限截尾，保既有同步读取兼容。审计存储写失败
    只记日志、不改变工具执行结果（与事件汇 `_emit` 同语义，业务异常照常重抛）。
    """

    def __init__(self, store: Any = None):
        self.records: list[dict[str, Any]] = []
        self._store = store

    @property
    def distributed(self) -> bool:
        return self._store is not None

    async def _record(self, record: dict[str, Any]) -> None:
        self.records.append(record)
        if len(self.records) > LOCAL_AUDIT_MAX_RECORDS:
            del self.records[: len(self.records) - LOCAL_AUDIT_MAX_RECORDS]
        if self._store is not None:
            try:
                await self._store.append(record)
            except Exception:
                logger.exception("audit store append failed tool=%s call_id=%s", record.get("tool"), record.get("call_id"))

    async def run(self, ctx: PipelineContext, nxt: Callable[[PipelineContext], Awaitable[None]]) -> None:
        started = time.time()
        try:
            await nxt(ctx)
        except ToolError as exc:
            await self._record({
                "tool": ctx.call.name, "call_id": ctx.call.call_id,
                "session_id": ctx.tool_context.session_id, "user_id": ctx.tool_context.user_id,
                "status": "error", "error": str(exc), "recoverable": exc.recoverable,
                "cost_ms": int((time.time() - started) * 1000),
            })
            raise
        await self._record({
            "tool": ctx.call.name, "call_id": ctx.call.call_id,
            "session_id": ctx.tool_context.session_id, "user_id": ctx.tool_context.user_id,
            "status": "ok", "cost_ms": int((time.time() - started) * 1000),
        })


def validate_arguments(tool_name: str, schema: dict[str, Any], arguments: dict[str, Any]) -> None:
    """JSON Schema 子集校验：required + 类型 + 枚举。未知参数在严格模式下拒绝。"""
    if not isinstance(arguments, dict):
        raise ToolValidationError(f"工具 {tool_name} 参数必须是对象，实际为 {type(arguments).__name__}")
    properties = schema.get("properties") or {}
    for required in schema.get("required") or []:
        if required not in arguments:
            raise ToolValidationError(f"工具 {tool_name} 缺少必填参数: {required}")
    for key, value in arguments.items():
        spec = properties.get(key)
        if spec is None:
            raise ToolValidationError(f"工具 {tool_name} 收到未知参数: {key}（允许: {', '.join(properties) or '无'}）")
        expected = spec.get("type")
        check = _TYPE_CHECKS.get(expected or "")
        if check is not None and not check(value):
            raise ToolValidationError(f"工具 {tool_name} 参数 {key} 类型错误：期望 {expected}，实际 {type(value).__name__}")
        enum_values = spec.get("enum")
        if enum_values is not None and value not in enum_values:
            raise ToolValidationError(f"工具 {tool_name} 参数 {key} 不在允许枚举内: {enum_values}")
        max_len = spec.get("maxLength")
        if max_len is not None and isinstance(value, str) and len(value) > int(max_len):
            raise ToolValidationError(f"工具 {tool_name} 参数 {key} 超过最大长度 {max_len}: {len(value)}")
        for bound_key, cmp_fn in (("minimum", lambda a, b: a < b), ("maximum", lambda a, b: a > b)):
            bound = spec.get(bound_key)
            if bound is not None and isinstance(value, (int, float)) and not isinstance(value, bool) and cmp_fn(value, bound):
                raise ToolValidationError(f"工具 {tool_name} 参数 {key} 越界 {bound_key}={bound}: {value}")
        max_items = spec.get("maxItems")
        if max_items is not None and isinstance(value, list) and len(value) > int(max_items):
            raise ToolValidationError(f"工具 {tool_name} 参数 {key} 超过最大条目 {max_items}: {len(value)}")


# ---------------- Registry / Plugin Container ----------------

class ToolRegistry:
    """工具注册表：统一入口 execute()，重复注册与依赖问题在启动期暴露。"""

    def __init__(
        self,
        default_timeout_seconds: float = 30.0,
        approval_gate: ApprovalGate | None = None,
        audit_store: Any = None,
    ):
        self._by_name: dict[str, ToolSpec] = {}
        self._approval_gate = approval_gate or AutoApprovalGate()
        self.audit = AuditStep(store=audit_store)
        self._pipeline: list[PipelineStep] = [
            self.audit,
            LookupStep(self),
            ValidateStep(),
            ApprovalStep(self._approval_gate),
            TimeoutExecuteStep(default_timeout_seconds),
        ]

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._by_name:
            raise ToolError(f"工具重复注册: {spec.name}")
        if not inspect.iscoroutinefunction(spec.func):
            raise ToolError(f"工具 {spec.name} 的 func 必须是 async 函数")
        self._by_name[spec.name] = spec

    def register_many(self, specs: list[ToolSpec]) -> None:
        for spec in specs:
            self.register(spec)

    def get(self, name: str) -> ToolSpec | None:
        return self._by_name.get(name)

    def names(self) -> list[str]:
        return sorted(self._by_name)

    def schemas(self) -> list[dict[str, Any]]:
        """给模型看的工具 Schema 列表（function calling 格式）。"""
        return [
            {
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": spec.parameters,
                },
            }
            for spec in sorted(self._by_name.values(), key=lambda s: s.name)
        ]

    def add_step(self, step: PipelineStep, position: int | None = None) -> None:
        """扩展治理链（限流/重试等新 Step 从这里接入，不改主流程）。"""
        if position is None:
            self._pipeline.append(step)
        else:
            self._pipeline.insert(position, step)

    async def execute(self, call: ToolCall, context: ToolContext | None = None) -> Any:
        """执行一次工具调用；结果以 Tool Result 文本返回给模型，结构化对象供调用方审计。"""
        ctx = PipelineContext(call=call, spec=None, tool_context=context or ToolContext())

        async def dispatch(index: int) -> None:
            if index >= len(self._pipeline):
                return
            step = self._pipeline[index]
            await step.run(ctx, lambda c: dispatch(index + 1))

        await dispatch(0)
        return ctx.result


@dataclass
class Plugin:
    """插件：容器负责依赖排序与注册检查（文章 §7.1 Plugin Container）。"""

    name: str
    tools: list[ToolSpec]
    depends_on: list[str] = field(default_factory=list)


class PluginContainer:
    """插件容器：启动时拓扑排序、查重、循环依赖检测；失败即 fail-fast。"""

    def __init__(self, registry: ToolRegistry):
        self._registry = registry
        self._plugins: dict[str, Plugin] = {}

    def add(self, plugin: Plugin) -> None:
        if plugin.name in self._plugins:
            raise ToolError(f"插件重复注册: {plugin.name}")
        self._plugins[plugin.name] = plugin

    def load_all(self) -> list[str]:
        """按依赖拓扑序注册全部插件工具，返回加载顺序。"""
        order = self._resolve_order()
        for name in order:
            self._registry.register_many(self._plugins[name].tools)
        return order

    def _resolve_order(self) -> list[str]:
        visiting: set[str] = set()
        done: list[str] = []
        done_set: set[str] = set()

        def visit(name: str, path: list[str]) -> None:
            if name in done_set:
                return
            if name in visiting:
                raise ToolError(f"插件循环依赖: {' -> '.join(path + [name])}")
            plugin = self._plugins.get(name)
            if plugin is None:
                raise ToolError(f"插件依赖未注册: {name}（依赖方: {' -> '.join(path) or '?'}）")
            visiting.add(name)
            for dep in plugin.depends_on:
                visit(dep, path + [name])
            visiting.remove(name)
            done_set.add(name)
            done.append(name)

        for plugin_name in list(self._plugins):
            visit(plugin_name, [])
        return done
