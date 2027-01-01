# agent_harness/config.py
"""运行配置：全部来自环境变量，禁止硬编码密钥/模型名（代码规范·魔法值治理）。

为什么用 dataclass + from_env：底座被多个 Python 项目复用时，接入方只需注入
环境变量或直接构造 Settings，不需要改源码。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_MODEL = "qwen-plus"
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_MAX_ROUNDS = 8
DEFAULT_COMPACTION_TRIGGER_TOKENS = 8000
DEFAULT_COMPACTION_KEEP_TOKENS = 2000
DEFAULT_TOOL_TIMEOUT_SECONDS = 30.0
DEFAULT_APPROVAL_TIMEOUT_SECONDS = 120.0
CHARS_PER_TOKEN_ESTIMATE = 4


@dataclass
class Settings:
    """Harness 运行配置（不可变优先，接入方按需覆盖字段）。"""

    llm_base_url: str = DEFAULT_BASE_URL
    llm_api_key: str = ""
    llm_model: str = DEFAULT_MODEL
    llm_timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_rounds: int = DEFAULT_MAX_ROUNDS
    compaction_trigger_tokens: int = DEFAULT_COMPACTION_TRIGGER_TOKENS
    compaction_keep_tokens: int = DEFAULT_COMPACTION_KEEP_TOKENS
    tool_timeout_seconds: float = DEFAULT_TOOL_TIMEOUT_SECONDS
    approval_timeout_seconds: float = DEFAULT_APPROVAL_TIMEOUT_SECONDS
    api_token: str = ""  # 为空表示本地开发免鉴权（生产必须设置，见 README）
    data_dir: Path = field(default_factory=lambda: Path(".agent-harness-data"))
    host: str = "0.0.0.0"
    port: int = 8090

    @property
    def llm_enabled(self) -> bool:
        """是否配置了真实模型密钥；未配置时运行时应使用 FakeModel 或明确报错。"""
        return bool(self.llm_api_key.strip())

    @classmethod
    def from_env(cls) -> "Settings":
        """从环境变量构造配置（容器部署注入 AGENT_HARNESS_* / LLM_*）。"""
        return cls(
            llm_base_url=os.getenv("LLM_BASE_URL", DEFAULT_BASE_URL),
            llm_api_key=os.getenv("LLM_API_KEY", ""),
            llm_model=os.getenv("LLM_MODEL", DEFAULT_MODEL),
            llm_timeout_seconds=float(os.getenv("LLM_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)),
            max_rounds=int(os.getenv("AGENT_MAX_ROUNDS", DEFAULT_MAX_ROUNDS)),
            compaction_trigger_tokens=int(
                os.getenv("AGENT_COMPACTION_TRIGGER_TOKENS", DEFAULT_COMPACTION_TRIGGER_TOKENS)
            ),
            compaction_keep_tokens=int(
                os.getenv("AGENT_COMPACTION_KEEP_TOKENS", DEFAULT_COMPACTION_KEEP_TOKENS)
            ),
            tool_timeout_seconds=float(os.getenv("AGENT_TOOL_TIMEOUT_SECONDS", DEFAULT_TOOL_TIMEOUT_SECONDS)),
            approval_timeout_seconds=float(
                os.getenv("AGENT_APPROVAL_TIMEOUT_SECONDS", DEFAULT_APPROVAL_TIMEOUT_SECONDS)
            ),
            api_token=os.getenv("AGENT_HARNESS_API_TOKEN", ""),
            data_dir=Path(os.getenv("AGENT_HARNESS_DATA_DIR", ".agent-harness-data")),
            host=os.getenv("AGENT_HARNESS_HOST", "0.0.0.0"),
            port=int(os.getenv("AGENT_HARNESS_PORT", "8090")),
        )
