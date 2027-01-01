# agent_harness/retrieval.py
"""向量记忆 / RAG（E2）：确定性哈希嵌入 + 可插拔索引。

为什么哈希嵌入：底座须离线可测、零外部模型依赖；词哈希符号投影对
关键词检索足够（验收基线），语义向量库由接入方按 VectorIndex 协议替换，
不改 Loop 与治理 Pipeline。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from agent_harness.tools import Plugin, ToolSpec

_TOKEN_RE = re.compile(r"[a-z0-9\u4e00-\u9fff]+", re.IGNORECASE)
DEFAULT_DIM = 128


def tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


class HashingEmbedder:
    """词哈希符号投影嵌入：同词同向量、确定性、无随机源。"""

    def __init__(self, dim: int = DEFAULT_DIM):
        self.dim = dim

    def embed(self, text: str) -> list[float]:
        vector = [0.0] * self.dim
        tokens = tokenize(text)
        if not tokens:
            return vector
        for token in tokens:
            digest = hashlib.md5(token.encode("utf-8")).digest()
            idx = int.from_bytes(digest[:4], "little") % self.dim
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            vector[idx] += sign
            # 相邻词 bigram 增强短语区分度（对中文短查询更友好）
            if len(token) > 1:
                idx2 = int.from_bytes(digest[5:9], "little") % self.dim
                vector[idx2] += 0.5 * sign
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        return [v / norm for v in vector]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(x * x for x in b)) or 1.0
    return dot / (na * nb)


@dataclass
class DocumentChunk:
    doc_id: str
    text: str
    embedding: list[float]


class VectorIndex(Protocol):
    def add(self, doc_id: str, text: str) -> None:
        ...

    def search(self, query: str, top_k: int = 5) -> list[dict[str, Any]]:
        ...

    def count(self) -> int:
        ...


class InMemoryVectorIndex:
    """进程内索引：底座默认（单机/测试）。"""

    def __init__(self, embedder: HashingEmbedder | None = None):
        self._embedder = embedder or HashingEmbedder()
        self._docs: dict[str, DocumentChunk] = {}
        self._lock = threading.Lock()

    def add(self, doc_id: str, text: str) -> None:
        with self._lock:
            self._docs[doc_id] = DocumentChunk(doc_id, text, self._embedder.embed(text))

    def search(self, query: str, top_k: int = 5) -> list[dict[str, Any]]:
        qv = self._embedder.embed(query)
        with self._lock:
            scored = [
                {"doc_id": d.doc_id, "text": d.text, "score": round(cosine_similarity(qv, d.embedding), 4)}
                for d in self._docs.values()
            ]
        scored.sort(key=lambda item: item["score"], reverse=True)
        return scored[: max(1, top_k)]

    def count(self) -> int:
        with self._lock:
            return len(self._docs)


class FileVectorIndex(InMemoryVectorIndex):
    """文件持久化索引：整文件 JSON + 临时文件原子替换 + fsync。"""

    def __init__(self, path: Path, embedder: HashingEmbedder | None = None):
        super().__init__(embedder)
        self._path = Path(path)
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return
        for doc_id, text in (raw.get("documents") or {}).items():
            self._docs[str(doc_id)] = DocumentChunk(str(doc_id), str(text), self._embedder.embed(str(text)))

    def _save_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"documents": {d: c.text for d, c in self._docs.items()}}
        tmp = self._path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self._path)

    def add(self, doc_id: str, text: str) -> None:
        with self._lock:
            self._docs[doc_id] = DocumentChunk(doc_id, text, self._embedder.embed(text))
            self._save_locked()


def rag_plugin(index: VectorIndex) -> Plugin:
    """RAG 工具插件：index_document/search_documents，走既有治理 Pipeline。"""

    async def index_document(doc_id: str, text: str) -> str:
        index.add(doc_id, text)
        return f"indexed document {doc_id} (total={index.count()})"

    async def search_documents(query: str, top_k: int = 5) -> str:
        hits = index.search(query, top_k=int(top_k))
        if not hits:
            return "no documents indexed"
        lines = [f"[{h['doc_id']}] score={h['score']} {h['text'][:200]}" for h in hits]
        return "\n".join(lines)

    return Plugin(
        name="rag",
        tools=[
            ToolSpec(
                name="index_document",
                description="将一段文本加入向量索引（长期记忆/RAG）",
                parameters={"type": "object", "properties": {
                    "doc_id": {"type": "string", "maxLength": 64},
                    "text": {"type": "string", "maxLength": 8000},
                }, "required": ["doc_id", "text"]},
                func=index_document,
            ),
            ToolSpec(
                name="search_documents",
                description="按自然语言查询检索最相关的已索引文档（返回 doc_id/分数/片段）",
                parameters={"type": "object", "properties": {
                    "query": {"type": "string", "maxLength": 2000},
                    "top_k": {"type": "integer", "minimum": 1, "maximum": 20},
                }, "required": ["query"]},
                func=search_documents,
            ),
        ],
    )
