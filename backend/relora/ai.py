from __future__ import annotations

import asyncio
import json
import math
import re
import struct
from dataclasses import asdict, dataclass
from typing import Any, Protocol

import httpx
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from .models import SemanticChunk


@dataclass(slots=True)
class AiMessage:
    evidence_id: str
    text: str
    chat_title: str
    sender_name: str | None
    sent_at: str


class ChatModel(Protocol):
    async def findings(self, question: str, messages: list[AiMessage]) -> list[dict[str, Any]]: ...
    async def synthesize(
        self, question: str, findings: list[dict[str, Any]]
    ) -> dict[str, Any]: ...


class EmbeddingModel(Protocol):
    name: str
    dimensions: int
    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class DeterministicChatModel:
    """Offline, non-generative fallback that never invents unsupported claims."""

    async def findings(self, question: str, messages: list[AiMessage]) -> list[dict[str, Any]]:
        terms = _terms(question)
        ranked: list[tuple[int, AiMessage]] = []
        for message in messages:
            lowered = message.text.casefold()
            score = sum(1 for term in terms if term in lowered)
            if score or not terms:
                ranked.append((score, message))
        ranked.sort(key=lambda pair: (pair[0], pair[1].sent_at), reverse=True)
        return [
            {
                "text": item.text[:500],
                "evidence_ids": [item.evidence_id],
                "relevance": score,
            }
            for score, item in ranked[:12]
        ]

    async def synthesize(
        self, question: str, findings: list[dict[str, Any]]
    ) -> dict[str, Any]:
        if not findings:
            return {
                "answer": "未找到足够信息。",
                "claims": [],
                "provider": "deterministic-fallback",
            }
        claims = [
            {
                "id": f"claim-{index + 1}",
                "text": item["text"],
                "evidence_ids": item.get("evidence_ids", []),
            }
            for index, item in enumerate(findings[:8])
        ]
        return {
            "answer": "\n".join(f"- {claim['text']}" for claim in claims),
            "claims": claims,
            "provider": "deterministic-fallback",
        }


class OpenAICompatibleChatModel:
    def __init__(self, base_url: str, model: str, api_key: str | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key

    async def findings(self, question: str, messages: list[AiMessage]) -> list[dict[str, Any]]:
        payload = [asdict(message) for message in messages]
        content = await self._complete(
            "Return JSON only: {\"findings\":[{\"text\":str,\"evidence_ids\":[str]}]}. "
            "Use only supplied evidence IDs and omit unrelated messages.",
            f"Question: {question}\nEvidence: {json.dumps(payload, ensure_ascii=False)}",
        )
        parsed = _json_object(content)
        return list(parsed.get("findings", []))

    async def synthesize(
        self, question: str, findings: list[dict[str, Any]]
    ) -> dict[str, Any]:
        content = await self._complete(
            "Return JSON only: {\"answer\":str,\"claims\":[{\"id\":str,\"text\":str,"
            "\"evidence_ids\":[str]}]}. Every claim must cite supplied evidence IDs.",
            f"Question: {question}\nFindings: {json.dumps(findings, ensure_ascii=False)}",
        )
        return _json_object(content)

    async def _complete(self, system: str, user: str) -> str:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        async with httpx.AsyncClient(timeout=120) as client:
            response = await client.post(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json={
                    "model": self.model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    "temperature": 0,
                    "response_format": {"type": "json_object"},
                },
            )
            response.raise_for_status()
            return str(response.json()["choices"][0]["message"]["content"])


class OllamaChatModel(OpenAICompatibleChatModel):
    def __init__(self, base_url: str, model: str) -> None:
        # Ollama exposes an OpenAI-compatible endpoint at /v1.
        normalized = base_url.rstrip("/")
        if not normalized.endswith("/v1"):
            normalized += "/v1"
        super().__init__(normalized, model, api_key="ollama")


class FastEmbedModel:
    name = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    dimensions = 384

    def __init__(self, model_name: str | None = None) -> None:
        if model_name:
            self.name = model_name
        self._model = None

    async def embed(self, texts: list[str]) -> list[list[float]]:
        def run() -> list[list[float]]:
            if self._model is None:
                from fastembed import TextEmbedding

                self._model = TextEmbedding(model_name=self.name)
            return [list(map(float, value)) for value in self._model.embed(texts)]

        return await asyncio.to_thread(run)


class OpenAICompatibleEmbeddingModel:
    def __init__(
        self, base_url: str, model: str, api_key: str | None = None, dimensions: int = 384
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.name = model
        self.api_key = api_key
        self.dimensions = dimensions

    async def embed(self, texts: list[str]) -> list[list[float]]:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        async with httpx.AsyncClient(timeout=120) as client:
            response = await client.post(
                f"{self.base_url}/embeddings",
                headers=headers,
                json={"model": self.name, "input": texts},
            )
            response.raise_for_status()
            return [list(map(float, item["embedding"])) for item in response.json()["data"]]


class VectorIndex:
    """sqlite-vec facade with a portable cosine fallback over stored float blobs."""

    async def upsert(self, session: AsyncSession, chunk: SemanticChunk, vector: list[float]) -> None:
        if not vector:
            raise ValueError("embedding vector must not be empty")
        chunk.embedding = _pack(vector)
        await session.flush()
        if len(vector) == 384:
            try:
                await session.execute(
                    text(
                        "INSERT OR REPLACE INTO semantic_vectors(chunk_id, embedding) "
                        "VALUES (:chunk_id, :embedding)"
                    ),
                    {"chunk_id": chunk.id, "embedding": chunk.embedding},
                )
            except Exception:
                pass

    async def delete(self, session: AsyncSession, chunk_id: int) -> None:
        try:
            await session.execute(
                text("DELETE FROM semantic_vectors WHERE chunk_id = :chunk_id"),
                {"chunk_id": chunk_id},
            )
        except Exception:
            pass
        chunk = await session.get(SemanticChunk, chunk_id)
        if chunk:
            await session.delete(chunk)

    async def clear_embedding(self, session: AsyncSession, chunk: SemanticChunk) -> None:
        try:
            await session.execute(
                text("DELETE FROM semantic_vectors WHERE chunk_id = :chunk_id"),
                {"chunk_id": chunk.id},
            )
        except Exception:
            pass
        chunk.embedding = None
        chunk.embedding_model = None

    async def search(
        self,
        session: AsyncSession,
        vector: list[float],
        *,
        limit: int = 50,
        candidate_ids: set[int] | None = None,
    ) -> list[tuple[int, float]]:
        if len(vector) == 384 and candidate_ids is None:
            try:
                rows = await session.execute(
                    text(
                        "SELECT chunk_id, distance FROM semantic_vectors "
                        "WHERE embedding MATCH :embedding AND k = :limit ORDER BY distance"
                    ),
                    {"embedding": _pack(vector), "limit": limit},
                )
                return [(int(row[0]), 1.0 / (1.0 + float(row[1]))) for row in rows]
            except Exception:
                pass
        query = select(SemanticChunk).where(SemanticChunk.embedding.is_not(None))
        if candidate_ids is not None:
            if not candidate_ids:
                return []
            query = query.where(SemanticChunk.id.in_(candidate_ids))
        chunks = list((await session.scalars(query)).all())
        scores = [
            (chunk.id, _cosine(vector, _unpack(chunk.embedding or b""))) for chunk in chunks
        ]
        return sorted(scores, key=lambda pair: pair[1], reverse=True)[:limit]


def _pack(vector: list[float]) -> bytes:
    return struct.pack(f"<{len(vector)}f", *vector)


def _unpack(value: bytes) -> list[float]:
    if not value:
        return []
    return list(struct.unpack(f"<{len(value) // 4}f", value))


def _cosine(left: list[float], right: list[float]) -> float:
    if not left or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    norms = math.sqrt(sum(a * a for a in left)) * math.sqrt(sum(b * b for b in right))
    return dot / norms if norms else 0.0


def _terms(question: str) -> list[str]:
    terms = re.findall(r"[\w\u4e00-\u9fff]+", question.casefold())
    return [term for term in terms if len(term) > 1][:12]


def _json_object(value: str) -> dict[str, Any]:
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", value, re.DOTALL)
        if not match:
            raise ValueError("Model did not return JSON")
        parsed = json.loads(match.group(0))
    if not isinstance(parsed, dict):
        raise ValueError("Model response must be a JSON object")
    return parsed
