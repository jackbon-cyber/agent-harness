# agent_harness/observability.py
"""可观测性：结构化 JSON 日志（trace_id 贯穿）+ 指标注册表（Prometheus 文本导出）。

为什么自研轻量指标而非引 prometheus_client：底座定位为可嵌入库，零额外依赖、
离线可测；需要直方图分位时可由导出层按 duration_ms 原始样本聚合（接入方可替换）。
"""
from __future__ import annotations

import contextvars
import json
import logging
import sys
import threading
import time
from typing import Any

trace_id_ctx: contextvars.ContextVar[str] = contextvars.ContextVar("trace_id", default="-")


class JsonFormatter(logging.Formatter):
    """每条日志一行 JSON：ts/level/logger/trace_id/message + 结构化 extras。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)),
            "level": record.levelname,
            "logger": record.name,
            "trace_id": trace_id_ctx.get(),
            "msg": record.getMessage(),
        }
        for key in ("run_id", "session_id", "tool", "rounds", "cost_ms", "error_type"):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str = "INFO") -> None:
    """进程级配置：重复调用幂等，避免测试间重复 handler。"""
    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        if getattr(handler, "_is_harness", False):
            root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stdout)
    handler._is_harness = True  # type: ignore[attr-defined]
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)


class Metrics:
    """线程安全计数器+耗时样本：Turn/模型/工具/Token/压缩/审批全覆盖。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._counters: dict[str, int] = {}
        self._durations_ms: dict[str, list[float]] = {}
        self._token_totals = {"prompt": 0, "completion": 0}

    def inc(self, name: str, value: int = 1) -> None:
        with self._lock:
            self._counters[name] = self._counters.get(name, 0) + value

    def observe_ms(self, name: str, value_ms: float) -> None:
        with self._lock:
            samples = self._durations_ms.setdefault(name, [])
            samples.append(float(value_ms))
            # 防止长进程样本无界增长：仅保留最近 1000 个样本用于分位估算
            if len(samples) > 1000:
                del samples[: len(samples) - 1000]

    def add_tokens(self, prompt: int, completion: int) -> None:
        with self._lock:
            self._token_totals["prompt"] += int(prompt)
            self._token_totals["completion"] += int(completion)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            durations = {}
            for name, values in self._durations_ms.items():
                if not values:
                    continue
                ordered = sorted(values)
                durations[name] = {
                    "count": len(ordered),
                    "avg_ms": round(sum(ordered) / len(ordered), 1),
                    "p95_ms": round(ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))], 1),
                    "max_ms": round(ordered[-1], 1),
                }
            return {
                "counters": dict(self._counters),
                "tokens": dict(self._token_totals),
                "durations": durations,
            }

    def prometheus_text(self) -> str:
        snap = self.snapshot()
        lines: list[str] = []
        for name, value in sorted(snap["counters"].items()):
            lines.append(f"# TYPE {name} counter")
            lines.append(f"{name} {value}")
        lines.append("# TYPE agent_harness_tokens counter")
        lines.append(f"agent_harness_prompt_tokens {snap['tokens']['prompt']}")
        lines.append(f"agent_harness_completion_tokens {snap['tokens']['completion']}")
        for name, stats in snap["durations"].items():
            lines.append(f"# TYPE {name} summary")
            lines.append(f"{name}_count {stats['count']}")
            lines.append(f"{name}_avg_ms {stats['avg_ms']}")
            lines.append(f"{name}_p95_ms {stats['p95_ms']}")
        return "\n".join(lines) + "\n"
