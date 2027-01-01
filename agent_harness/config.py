# agent_harness/config.py
"""运行配置：全部来自环境变量，禁止硬编码密钥/模型名（代码规范·魔法值治理）。

为什么用 dataclass + from_env：底座被多个 Python 项目复用时，接入方只需注入
环境变量或直接构造 Settings，不需要改源码。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# 默认低成本模型：经真实探针验证（MaaS 端点 qwen-flash 简单 666ms/工具 560ms/231 tokens 为三候选最低）
DEFAULT_MODEL = "qwen-flash-2025-07-28"
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_MAX_ROUNDS = 8
DEFAULT_COMPACTION_TRIGGER_TOKENS = 8000
DEFAULT_COMPACTION_KEEP_TOKENS = 2000
DEFAULT_TOOL_TIMEOUT_SECONDS = 30.0
DEFAULT_APPROVAL_TIMEOUT_SECONDS = 120.0
DEFAULT_MODEL_MAX_RETRIES = 2
DEFAULT_RATE_LIMIT_PER_MINUTE = 60
DEFAULT_MAX_MESSAGE_CHARS = 20000
DEFAULT_LOG_LEVEL = "INFO"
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
    model_max_retries: int = DEFAULT_MODEL_MAX_RETRIES
    rate_limit_per_minute: int = DEFAULT_RATE_LIMIT_PER_MINUTE
    max_message_chars: int = DEFAULT_MAX_MESSAGE_CHARS
    log_level: str = DEFAULT_LOG_LEVEL
    api_token: str = ""  # 为空表示本地开发免鉴权（生产必须设置，见 README）
    data_dir: Path = field(default_factory=lambda: Path(".agent-harness-data"))
    host: str = "0.0.0.0"
    port: int = 8090
    # ---- close-production-gaps（全部可选，默认关闭保兼容）----
    redis_url: str = ""  # AGENT_REDIS_URL 非空启用 RedisSessionStore
    redis_prefix: str = "agent-harness"
    api_keys_json: str = ""  # AGENT_API_KEYS_JSON（明文 key 列表，加载后哈希）
    api_keys_file: str = ""  # AGENT_API_KEYS_FILE（JSON 文件路径）
    notes_path: str = ""  # AGENT_NOTES_PATH 非空启用 FileNoteStore
    rag_enabled: bool = False  # AGENT_RAG_ENABLED=true 注册 RAG 工具
    rag_data_path: str = ""  # AGENT_RAG_DATA_PATH 非空启用 FileVectorIndex
    otel_enabled: bool = False  # AGENT_OTEL_ENABLED=true 启用 OTel
    otel_endpoint: str = ""  # OTEL_EXPORTER_OTLP_ENDPOINT 或 AGENT_OTEL_ENDPOINT
    tls_cert_file: str = ""  # AGENT_TLS_CERT_FILE
    tls_key_file: str = ""  # AGENT_TLS_KEY_FILE
    approval_webhook_url: str = ""  # AGENT_APPROVAL_WEBHOOK_URL
    approval_webhook_secret: str = ""  # AGENT_APPROVAL_WEBHOOK_SECRET（HMAC）
    audit_max_records: int = 1000  # AGENT_AUDIT_MAX_RECORDS（Redis 审计 List 封顶，默认与端点上限一致）

    @property
    def llm_enabled(self) -> bool:
        """是否配置了真实模型密钥；未配置时运行时应使用 FakeModel 或明确报错。"""
        return bool(self.llm_api_key.strip())

    @classmethod
    def from_env(cls) -> Settings:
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
            model_max_retries=int(os.getenv("AGENT_MODEL_MAX_RETRIES", DEFAULT_MODEL_MAX_RETRIES)),
            rate_limit_per_minute=int(os.getenv("AGENT_RATE_LIMIT_PER_MINUTE", DEFAULT_RATE_LIMIT_PER_MINUTE)),
            max_message_chars=int(os.getenv("AGENT_MAX_MESSAGE_CHARS", DEFAULT_MAX_MESSAGE_CHARS)),
            log_level=os.getenv("AGENT_LOG_LEVEL", DEFAULT_LOG_LEVEL),
            api_token=os.getenv("AGENT_HARNESS_API_TOKEN", ""),
            data_dir=Path(os.getenv("AGENT_HARNESS_DATA_DIR", ".agent-harness-data")),
            host=os.getenv("AGENT_HARNESS_HOST", "0.0.0.0"),
            port=int(os.getenv("AGENT_HARNESS_PORT", "8090")),
            redis_url=os.getenv("AGENT_REDIS_URL", ""),
            redis_prefix=os.getenv("AGENT_REDIS_PREFIX", "agent-harness"),
            api_keys_json=os.getenv("AGENT_API_KEYS_JSON", ""),
            api_keys_file=os.getenv("AGENT_API_KEYS_FILE", ""),
            notes_path=os.getenv("AGENT_NOTES_PATH", ""),
            rag_enabled=os.getenv("AGENT_RAG_ENABLED", "").lower() in ("1", "true", "yes"),
            rag_data_path=os.getenv("AGENT_RAG_DATA_PATH", ""),
            otel_enabled=os.getenv("AGENT_OTEL_ENABLED", "").lower() in ("1", "true", "yes"),
            otel_endpoint=os.getenv("AGENT_OTEL_ENDPOINT", os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")),
            tls_cert_file=os.getenv("AGENT_TLS_CERT_FILE", ""),
            tls_key_file=os.getenv("AGENT_TLS_KEY_FILE", ""),
            approval_webhook_url=os.getenv("AGENT_APPROVAL_WEBHOOK_URL", ""),
            approval_webhook_secret=os.getenv("AGENT_APPROVAL_WEBHOOK_SECRET", ""),
            audit_max_records=int(os.getenv("AGENT_AUDIT_MAX_RECORDS", "1000")),
        )

    @property
    def tls_enabled(self) -> bool:
        return bool(self.tls_cert_file and self.tls_key_file)
