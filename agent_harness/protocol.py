# agent_harness/protocol.py
"""第八节·对外协议（文章 §八）：解耦输入/输出通道的统一请求协议。

为什么定义 DTO 而非直接暴露内部对象：外部系统（Web/IDE/业务系统）只依赖
稳定协议，不依赖 Runtime 内部结构；协议变更时 Adapter 层隔离影响。
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

MethodPrompt = Literal["prompt"]
MethodCancel = Literal["cancel"]
MethodHealth = Literal["health"]


class JsonRpcRequest(BaseModel):
    """通用请求信封：{id, method, params}（文章 §八示例结构）。"""

    id: str
    method: str
    params: dict[str, Any] = Field(default_factory=dict)


class PromptParams(BaseModel):
    session_id: str = Field(..., alias="sessionId")
    message: str
    system_prompt: str = Field(default="You are a helpful assistant.", alias="systemPrompt")
    user_id: str = Field(default="", alias="userId")

    model_config = {"populate_by_name": True}


class CancelParams(BaseModel):
    session_id: str = Field(..., alias="sessionId")

    model_config = {"populate_by_name": True}


class ApprovalDecision(BaseModel):
    """人工审批结论（ApprovalStep 的外部实现通道）。"""

    call_id: str
    approved: bool
    reason: str = ""


class PromptResult(BaseModel):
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
