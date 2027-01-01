# agent_harness/errors.py
"""Harness 统一异常体系。

为什么分层：文章 §十三.2 指出「工具错误可反馈模型，但权限违规/系统故障不能吞」。
因此异常分为三类：可恢复（反馈模型）、需审批/权限（终止本轮并审计）、系统故障（上抛）。
"""


class HarnessError(RuntimeError):
    """底座根异常。"""


class ModelError(HarnessError):
    """模型交互层错误（网络/超时/上游 5xx），可按策略重试。"""


class ToolError(HarnessError):
    """工具执行错误。recoverable=True 时作为 Tool Result 反馈模型重试。"""

    def __init__(self, message: str, recoverable: bool = True):
        super().__init__(message)
        self.recoverable = recoverable


class PermissionDeniedError(ToolError):
    """权限/审批拒绝：不可恢复，不反馈模型自行决策，必须审计。"""

    def __init__(self, message: str):
        super().__init__(message, recoverable=False)


class ToolNotFoundError(ToolError):
    """工具未注册：可恢复（模型选错工具时反馈其重选）。"""


class ToolValidationError(ToolError):
    """参数 Schema 校验失败：可恢复，反馈模型修正参数。"""


class SessionError(HarnessError):
    """会话/事件日志错误。"""


class CompactionError(HarnessError):
    """上下文压缩错误。"""
