"""ChromaDB memory backend — vector search via chromadb and sentence-transformers.

Requires optional dependencies: pip install hive-agent[chromadb]
"""

from __future__ import annotations

import asyncio
import functools
import logging
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from hive.memory.semantic import MemoryRecord
from hive.tools.url_safety import validate_url

logger = logging.getLogger(__name__)


class ChromaBackend:
    """Memory backend using ChromaDB for vector similarity search.

    Use the async factory to create: ``backend = await ChromaBackend.create()``

    All blocking I/O (embedding inference, ChromaDB HTTP calls) is offloaded
    to a thread via run_in_executor to avoid blocking the event loop.

    Requires: chromadb, sentence-transformers
    Install: pip install hive-agent[chromadb]
    """

    def __init__(self, client: Any, collection: Any, embedder: Any, agent_id: str = ""):
        self._agent_id = agent_id
        self._client = client
        self._collection = collection
        self._embedder = embedder

    def _require_agent_id(self) -> str:
        """Fail closed when agent_id is missing -- never query with where=None."""
        if not self._agent_id:
            raise ValueError("ChromaBackend requires a non-empty agent_id for agent isolation")
        return self._agent_id

    @classmethod
    async def create(
        cls,
        collection_name: str = "hive_notes",
        agent_id: str = "",
        chroma_url: str = "http://localhost:8000",
        embedding_model: str = "all-MiniLM-L6-v2",
    ) -> ChromaBackend:
        """Async factory — offloads model loading and HTTP calls to a thread."""
        try:
            import chromadb
            from sentence_transformers import SentenceTransformer
        except ImportError as e:
            raise ImportError(
                "ChromaBackend requires chromadb and sentence-transformers. "
                "Install with: pip install hive-agent[chromadb]"
            ) from e

        from urllib.parse import urlparse

        # SSRF parity with web toolkit: reject loopback / metadata / CGNAT / private.
        blocked, validated_ip = validate_url(chroma_url)
        if blocked or not validated_ip:
            raise ValueError(f"Unsafe chroma_url: {blocked or 'no validated IP'}")

        parsed = urlparse(chroma_url)
        # Pin to the validated address so DNS rebinding cannot retarget the client.
        host = validated_ip
        scheme = (parsed.scheme or "http").lower()
        ssl = scheme == "https"
        if parsed.port is not None:
            port = parsed.port
        elif ssl:
            port = 443
        else:
            port = 8000

        loop = asyncio.get_running_loop()

        def _init() -> tuple[Any, Any, Any]:
            client = chromadb.HttpClient(host=host, port=port, ssl=ssl)
            collection = client.get_or_create_collection(collection_name)
            embedder = SentenceTransformer(embedding_model)
            return client, collection, embedder

        client, collection, embedder = await loop.run_in_executor(None, _init)
        return cls(client, collection, embedder, agent_id)

    async def _run_sync(self, fn: Any, *args: Any) -> Any:
        """Offload a blocking call to a thread."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, functools.partial(fn, *args))

    async def store(self, text: str, metadata: dict[str, Any] | None = None) -> str:
        agent_id = self._require_agent_id()
        mid = f"mem-{uuid4().hex[:8]}"
        meta = dict(metadata) if metadata else {}
        meta["agent_id"] = agent_id
        meta["created_at"] = datetime.now(UTC).isoformat()

        embedding = await self._run_sync(self._embedder.encode, text)

        def _add() -> None:
            self._collection.add(
                ids=[mid],
                embeddings=[embedding.tolist()],
                documents=[text],
                metadatas=[meta],
            )

        await self._run_sync(_add)
        return mid

    async def search(self, query: str, top_k: int = 5) -> list[MemoryRecord]:
        agent_id = self._require_agent_id()
        embedding = await self._run_sync(self._embedder.encode, query)
        where = {"agent_id": agent_id}

        def _query() -> Any:
            return self._collection.query(
                query_embeddings=[embedding.tolist()],
                n_results=top_k,
                where=where,
            )

        results = await self._run_sync(_query)

        records = []
        if results["ids"] and results["ids"][0]:
            for i, mid in enumerate(results["ids"][0]):
                doc = results["documents"][0][i] if results["documents"] else ""
                meta = dict(results["metadatas"][0][i]) if results["metadatas"] else {}
                created = meta.pop("created_at", datetime.now(UTC).isoformat())
                agent = meta.pop("agent_id", agent_id)
                records.append(
                    MemoryRecord(
                        memory_id=mid,
                        agent_id=agent,
                        thought=doc,
                        metadata=meta,
                        ts=datetime.fromisoformat(created),
                    )
                )
        return records

    async def recent(self, limit: int = 5) -> list[MemoryRecord]:
        agent_id = self._require_agent_id()
        where = {"agent_id": agent_id}
        # Chroma get has no order_by; over-fetch then sort client-side.
        # Cap prevents unbounded pulls on large collections.
        fetch_limit = max(limit, min(limit * 20, 500))

        def _get() -> Any:
            return self._collection.get(where=where, limit=fetch_limit)

        results = await self._run_sync(_get)

        records = []
        if results["ids"]:
            for i, mid in enumerate(results["ids"]):
                doc = results["documents"][i] if results["documents"] else ""
                meta = dict(results["metadatas"][i]) if results["metadatas"] else {}
                created = meta.pop("created_at", datetime.now(UTC).isoformat())
                agent = meta.pop("agent_id", agent_id)
                records.append(
                    MemoryRecord(
                        memory_id=mid,
                        agent_id=agent,
                        thought=doc,
                        metadata=meta,
                        ts=datetime.fromisoformat(created),
                    )
                )
        records.sort(key=lambda r: r.ts, reverse=True)
        return records[:limit]

    def recent_sync(self, limit: int = 5) -> list[MemoryRecord]:
        try:
            asyncio.get_running_loop()
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                r: list[MemoryRecord] = pool.submit(asyncio.run, self.recent(limit)).result()
                return r
        except RuntimeError:
            r2: list[MemoryRecord] = asyncio.run(self.recent(limit))
            return r2

    async def delete(self, memory_id: str) -> None:
        """Delete a memory only when it belongs to this backend's agent."""
        agent_id = self._require_agent_id()

        def _delete() -> None:
            self._collection.delete(
                ids=[memory_id],
                where={"agent_id": agent_id},
            )

        await self._run_sync(_delete)

    def count(self) -> int:
        """Return the number of memories for this backend's agent only."""
        agent_id = self._require_agent_id()
        # Collection.count() is global; scope via get+where (ids always returned).
        results = self._collection.get(where={"agent_id": agent_id}, include=[])
        ids = results.get("ids") or []
        return len(ids)
