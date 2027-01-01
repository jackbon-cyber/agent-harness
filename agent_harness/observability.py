# agent_harness/observability.py
"""可观测性：结构化 JSON 日志（trace_id 贯穿）+ 指标（含直方图桶）+ OTel 可选追踪。

为什么自研轻量指标：底座定位为可嵌入库，离线可测；close-production-gaps
为其增加 Prometheus 直方图桶累积，OTel 为可选依赖，未启用时 no-op 降级。
"""
from __future__ import annotations

import contextvars
import json
import logging
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

trace_id_ctx: contextvars.ContextVar[str] = contextvars.ContextVar("trace_id", default="-")

DEFAULT_HISTOGRAM_BUCKETS_MS: tuple[float, ...] = (
    10.0, 25.0, 50.0, 100.0, 250.0, 500.0, 1000.0, 2500.0, 5000.0, 10000.0, 30000.0,
)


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
    """线程安全计数器+耗时样本+直方图：Turn/模型/工具/Token 全覆盖。"""

    def __init__(self, histogram_buckets_ms: tuple[float, ...] = DEFAULT_HISTOGRAM_BUCKETS_MS):
        self._lock = threading.Lock()
        self._counters: dict[str, int] = {}
        self._durations_ms: dict[str, list[float]] = {}
        self._token_totals = {"prompt": 0, "completion": 0}
        self._buckets = tuple(sorted(float(b) for b in histogram_buckets_ms))
        self._bucket_counts: dict[str, list[int]] = {}
        self._sums: dict[str, float] = {}

    def inc(self, name: str, value: int = 1) -> None:
        with self._lock:
            self._counters[name] = self._counters.get(name, 0) + value

    def observe_ms(self, name: str, value_ms: float) -> None:
        with self._lock:
            samples = self._durations_ms.setdefault(name, [])
            samples.append(float(value_ms))
            if len(samples) > 1000:
                del samples[: len(samples) - 1000]
            counts = self._bucket_counts.setdefault(name, [0] * (len(self._buckets) + 1))
            for idx, bound in enumerate(self._buckets):
                if value_ms <= bound:
                    counts[idx] += 1
            counts[-1] += 1
            self._sums[name] = self._sums.get(name, 0.0) + float(value_ms)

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
                counts = self._bucket_counts.get(name, [])
                buckets = {str(self._buckets[i]): counts[i] for i in range(len(self._buckets))} if counts else {}
                buckets["+Inf"] = counts[-1] if counts else len(ordered)
                durations[name] = {
                    "count": len(ordered),
                    "avg_ms": round(sum(ordered) / len(ordered), 1),
                    "p95_ms": round(ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))], 1),
                    "max_ms": round(ordered[-1], 1),
                    "sum_ms": round(self._sums.get(name, 0.0), 1),
                    "buckets": buckets,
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
            lines.append(f"# TYPE {name} histogram")
            for le, cum in stats.get("buckets", {}).items():
                lines.append(f'{name}_bucket{{le="{le}"}} {cum}')
            lines.append(f"{name}_count {stats['count']}")
            lines.append(f"{name}_sum {stats.get('sum_ms', 0)}")
            lines.append(f"{name}_avg_ms {stats['avg_ms']}")
            lines.append(f"{name}_p95_ms {stats['p95_ms']}")
        return "\n".join(lines) + "\n"


# ---------------- OpenTelemetry（可选，缺依赖自动降级） ----------------

def setup_tracing(endpoint: str = "", service_name: str = "agent-harness") -> bool:
    """装配 OTLP HTTP 导出；sdk/导出器不可用时返回 False 并降级 no-op。"""
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,
        )
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        logging.getLogger("agent_harness.observability").warning("otel sdk 未安装，追踪降级为 no-op")
        return False
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    exporter = OTLPSpanExporter(endpoint=endpoint or None)
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return True


@contextmanager
def start_span(name: str, attributes: dict[str, Any] | None = None) -> Iterator[Any]:
    """Turn 级 span：OTel 可用时真实记录，否则 no-op（不影响主流程）。"""
    try:
        from opentelemetry import trace
    except ImportError:
        yield None
        return
    tracer = trace.get_tracer("agent_harness")
    with tracer.start_as_current_span(name) as span:
        if attributes:
            for key, value in attributes.items():
                span.set_attribute(key, value)
        yield span
