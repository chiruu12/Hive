"""Tests for memory backend abstraction."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from hive.memory.semantic import MemoryRecord, SemanticMemory
from hive.memory.tfidf_backend import TFIDFBackend, validate_agent_id


class TestValidateAgentId:
    def test_rejects_path_traversal(self) -> None:
        for bad in ("", "../x", "a/b", "a\\b", "..", "foo/../bar"):
            with pytest.raises(ValueError, match="Invalid agent ID"):
                validate_agent_id(bad)

    def test_accepts_normal_id(self) -> None:
        validate_agent_id("coder-abc12345")

    def test_backend_rejects_traversal_agent_id(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="Invalid agent ID"):
            TFIDFBackend(tmp_path, "../escape")


class TestTFIDFBackend:
    @pytest.fixture
    def backend(self, tmp_path: Path) -> TFIDFBackend:
        return TFIDFBackend(tmp_path, "test-agent")

    @pytest.mark.asyncio
    async def test_store_and_search(self, backend):
        await backend.store("Python is a programming language", {"tags": "python"})
        await backend.store("JavaScript runs in browsers", {"tags": "js"})
        await backend.store("Python supports list comprehensions", {"tags": "python"})

        results = await backend.search("Python programming")
        assert len(results) > 0
        assert "Python" in results[0].thought

    @pytest.mark.asyncio
    async def test_store_returns_id(self, backend):
        mid = await backend.store("test note")
        assert mid.startswith("mem-")

    @pytest.mark.asyncio
    async def test_recent(self, backend):
        await backend.store("First")
        await backend.store("Second")
        await backend.store("Third")

        recent = await backend.recent(2)
        assert len(recent) == 2

    def test_recent_sync(self, backend):
        import asyncio

        asyncio.run(backend.store("Note 1"))
        asyncio.run(backend.store("Note 2"))

        recent = backend.recent_sync(2)
        assert len(recent) == 2

    @pytest.mark.asyncio
    async def test_delete(self, backend):
        mid = await backend.store("Delete me")
        assert backend.count() == 1

        await backend.delete(mid)
        assert backend.count() == 0

    @pytest.mark.asyncio
    async def test_recall(self, backend):
        mid = await backend.store("Important fact")
        rec = await backend.recall(mid)
        assert rec is not None
        assert rec.access_count == 1

    @pytest.mark.asyncio
    async def test_consolidate(self, backend):
        mid = await backend.store("Old note")
        backend._records[mid].ts = backend._records[mid].ts.replace(year=2020)
        backend._save()

        removed = await backend.consolidate(max_age_days=1, min_access=1)
        assert removed == 1
        assert backend.count() == 0

    @pytest.mark.asyncio
    async def test_persistence(self, tmp_path):
        b1 = TFIDFBackend(tmp_path, "agent")
        await b1.store("Persisted note")

        b2 = TFIDFBackend(tmp_path, "agent")
        assert b2.count() == 1
        results = await b2.search("Persisted")
        assert len(results) == 1

    def test_count_empty(self, backend):
        assert backend.count() == 0

    @pytest.mark.asyncio
    async def test_update_text(self, backend):
        mid = await backend.store("Original text")
        ok = await backend.update(mid, text="Updated text")
        assert ok is True
        rec = await backend.recall(mid)
        assert rec is not None
        assert rec.thought == "Updated text"

    @pytest.mark.asyncio
    async def test_update_metadata(self, backend):
        mid = await backend.store("Note", {"tags": "old"})
        ok = await backend.update(mid, metadata={"tags": "new"})
        assert ok is True
        rec = await backend.recall(mid)
        assert rec is not None
        assert rec.metadata["tags"] == "new"

    @pytest.mark.asyncio
    async def test_update_preserves_timestamp(self, backend):
        mid = await backend.store("Note")
        rec_before = await backend.recall(mid)
        assert rec_before is not None
        await backend.update(mid, text="Changed")
        rec_after = await backend.recall(mid)
        assert rec_after is not None
        assert rec_after.ts == rec_before.ts

    @pytest.mark.asyncio
    async def test_update_nonexistent(self, backend):
        ok = await backend.update("mem-nonexistent", text="nope")
        assert ok is False

    @pytest.mark.asyncio
    async def test_update_no_fields(self, backend):
        mid = await backend.store("Untouched")
        ok = await backend.update(mid)
        assert ok is True
        rec = await backend.recall(mid)
        assert rec is not None
        assert rec.thought == "Untouched"


class TestSemanticMemoryWithBackend:
    @pytest.mark.asyncio
    async def test_default_backend_is_tfidf(self, tmp_path):
        mem = SemanticMemory(tmp_path, "agent")
        assert isinstance(mem._backend, TFIDFBackend)

    @pytest.mark.asyncio
    async def test_custom_backend(self, tmp_path):
        custom = TFIDFBackend(tmp_path, "custom-agent")
        mem = SemanticMemory(tmp_path, "agent", backend=custom)
        assert mem._backend is custom

    @pytest.mark.asyncio
    async def test_store_delegates(self, tmp_path):
        mem = SemanticMemory(tmp_path, "agent")
        mid = await mem.store("Test thought", {"key": "value"})
        assert mid.startswith("mem-")
        assert mem.count() == 1

    @pytest.mark.asyncio
    async def test_search_delegates(self, tmp_path):
        mem = SemanticMemory(tmp_path, "agent")
        await mem.store("Python programming language")
        await mem.store("Java enterprise framework")

        results = await mem.search("Python")
        assert len(results) > 0

    @pytest.mark.asyncio
    async def test_forget_delegates_to_delete(self, tmp_path):
        mem = SemanticMemory(tmp_path, "agent")
        mid = await mem.store("Forget me")
        await mem.forget(mid)
        assert mem.count() == 0

    def test_recent_sync(self, tmp_path):
        import asyncio

        mem = SemanticMemory(tmp_path, "agent")
        asyncio.run(mem.store("Note"))
        recent = mem.recent(5)
        assert len(recent) == 1


class TestChromaBackendImport:
    @pytest.mark.asyncio
    async def test_import_error_without_deps(self):
        with patch.dict("sys.modules", {"chromadb": None, "sentence_transformers": None}):
            from hive.memory.chroma_backend import ChromaBackend

            # Public URL so SSRF validation does not fire before the import check.
            with pytest.raises(ImportError, match="chromadb"):
                await ChromaBackend.create(chroma_url="http://1.1.1.1:8000")


class TestChromaBackendSafety:
    """SSRF + agent-isolation guards (mocked HttpClient / collection)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        [
            "http://localhost:8000",
            "http://127.0.0.1:8000",
            "http://169.254.169.254/",
            "http://100.64.0.1:8000",
            "http://10.0.0.5:8000",
        ],
    )
    async def test_create_rejects_dangerous_chroma_url(self, url: str) -> None:
        from hive.memory.chroma_backend import ChromaBackend

        fake_chromadb = MagicMock()
        fake_st = MagicMock()
        with patch.dict(
            "sys.modules",
            {"chromadb": fake_chromadb, "sentence_transformers": fake_st},
        ):
            with pytest.raises(ValueError, match="Unsafe chroma_url"):
                await ChromaBackend.create(chroma_url=url, agent_id="agent-a")

        fake_chromadb.HttpClient.assert_not_called()

    @pytest.mark.asyncio
    async def test_create_pins_validated_ip_for_http_client(self) -> None:
        from hive.memory.chroma_backend import ChromaBackend

        fake_client = MagicMock()
        fake_collection = MagicMock()
        fake_client.get_or_create_collection.return_value = fake_collection
        fake_chromadb = MagicMock()
        fake_chromadb.HttpClient.return_value = fake_client
        fake_embedder = MagicMock()
        fake_st = MagicMock()
        fake_st.SentenceTransformer.return_value = fake_embedder

        with (
            patch.dict(
                "sys.modules",
                {"chromadb": fake_chromadb, "sentence_transformers": fake_st},
            ),
            patch(
                "hive.memory.chroma_backend.validate_url",
                return_value=(None, "203.0.113.10"),
            ),
        ):
            backend = await ChromaBackend.create(
                chroma_url="http://chroma.example:9000",
                agent_id="agent-a",
            )

        fake_chromadb.HttpClient.assert_called_once_with(host="203.0.113.10", port=9000, ssl=False)
        assert backend._agent_id == "agent-a"

    @pytest.mark.asyncio
    async def test_create_https_defaults_port_443_and_ssl(self) -> None:
        from hive.memory.chroma_backend import ChromaBackend

        fake_client = MagicMock()
        fake_collection = MagicMock()
        fake_client.get_or_create_collection.return_value = fake_collection
        fake_chromadb = MagicMock()
        fake_chromadb.HttpClient.return_value = fake_client
        fake_st = MagicMock()
        fake_st.SentenceTransformer.return_value = MagicMock()

        with (
            patch.dict(
                "sys.modules",
                {"chromadb": fake_chromadb, "sentence_transformers": fake_st},
            ),
            patch(
                "hive.memory.chroma_backend.validate_url",
                return_value=(None, "203.0.113.10"),
            ),
        ):
            await ChromaBackend.create(
                chroma_url="https://chroma.example/path",
                agent_id="agent-a",
            )

        fake_chromadb.HttpClient.assert_called_once_with(host="203.0.113.10", port=443, ssl=True)

    def _backend(self, agent_id: str = "agent-a") -> Any:
        from hive.memory.chroma_backend import ChromaBackend

        collection = MagicMock()
        embedder = MagicMock()
        embedder.encode.return_value = MagicMock(tolist=lambda: [0.1, 0.2])
        return ChromaBackend(MagicMock(), collection, embedder, agent_id=agent_id)

    @pytest.mark.asyncio
    async def test_search_empty_agent_id_fails_closed(self) -> None:
        backend = self._backend(agent_id="")
        with pytest.raises(ValueError, match="non-empty agent_id"):
            await backend.search("query")
        backend._collection.query.assert_not_called()

    @pytest.mark.asyncio
    async def test_store_empty_agent_id_fails_closed(self) -> None:
        backend = self._backend(agent_id="")
        with pytest.raises(ValueError, match="non-empty agent_id"):
            await backend.store("secret thought")
        backend._collection.add.assert_not_called()
        backend._embedder.encode.assert_not_called()

    @pytest.mark.asyncio
    async def test_recent_empty_agent_id_fails_closed(self) -> None:
        backend = self._backend(agent_id="")
        with pytest.raises(ValueError, match="non-empty agent_id"):
            await backend.recent(limit=3)
        backend._collection.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_store_pins_agent_id_over_caller_metadata(self) -> None:
        """Caller metadata must not re-tag a memory onto another agent."""
        backend = self._backend(agent_id="agent-a")
        await backend.store("note", metadata={"agent_id": "agent-b", "tag": "x"})
        kwargs = backend._collection.add.call_args.kwargs
        assert kwargs["metadatas"][0]["agent_id"] == "agent-a"
        assert kwargs["metadatas"][0]["tag"] == "x"

    @pytest.mark.asyncio
    async def test_delete_empty_agent_id_fails_closed(self) -> None:
        backend = self._backend(agent_id="")
        with pytest.raises(ValueError, match="non-empty agent_id"):
            await backend.delete("mem-abc")
        backend._collection.delete.assert_not_called()

    @pytest.mark.asyncio
    async def test_search_scopes_where_to_agent(self) -> None:
        backend = self._backend(agent_id="agent-a")
        backend._collection.query.return_value = {
            "ids": [[]],
            "documents": [[]],
            "metadatas": [[]],
        }
        await backend.search("hello", top_k=3)
        kwargs = backend._collection.query.call_args.kwargs
        assert kwargs["where"] == {"agent_id": "agent-a"}
        assert kwargs["n_results"] == 3

    @pytest.mark.asyncio
    async def test_delete_is_ownership_scoped(self) -> None:
        backend = self._backend(agent_id="agent-a")
        await backend.delete("mem-owned")
        backend._collection.delete.assert_called_once_with(
            ids=["mem-owned"],
            where={"agent_id": "agent-a"},
        )

    @pytest.mark.asyncio
    async def test_recent_bounds_get_limit(self) -> None:
        backend = self._backend(agent_id="agent-a")
        backend._collection.get.return_value = {
            "ids": [],
            "documents": [],
            "metadatas": [],
        }
        await backend.recent(limit=3)
        kwargs = backend._collection.get.call_args.kwargs
        assert kwargs["where"] == {"agent_id": "agent-a"}
        assert kwargs["limit"] == 60  # max(3, min(3 * 20, 500))

    def test_count_scopes_to_agent(self) -> None:
        backend = self._backend(agent_id="agent-a")
        backend._collection.get.return_value = {"ids": ["m1", "m2"]}
        assert backend.count() == 2
        backend._collection.get.assert_called_once_with(where={"agent_id": "agent-a"}, include=[])
        backend._collection.count.assert_not_called()

    def test_count_empty_agent_id_fails_closed(self) -> None:
        backend = self._backend(agent_id="")
        with pytest.raises(ValueError, match="non-empty agent_id"):
            backend.count()
        backend._collection.get.assert_not_called()


class TestCrossProcessReads:
    """Reads must reflect on-disk appends from another process (no restart)."""

    def _jsonl_path(self, tmp_path: Path) -> Path:
        return tmp_path / "memory" / "test-agent" / "memories.jsonl"

    def _external_line(self, agent_id: str, thought: str) -> str:
        # Simulate a different process appending a note to the same file.
        rec = MemoryRecord(memory_id=f"mem-{thought[:4]}", agent_id=agent_id, thought=thought)
        return rec.model_dump_json() + "\n"

    @pytest.mark.asyncio
    async def test_recent_sees_out_of_band_append(self, tmp_path: Path) -> None:
        backend = TFIDFBackend(tmp_path, "test-agent")
        await backend.store("first note")
        assert backend.count() == 1

        # Out-of-band append by "another process" -- same backend instance, no reload call.
        with open(self._jsonl_path(tmp_path), "a") as f:
            f.write(self._external_line("test-agent", "external note added elsewhere"))

        recent = backend.recent_sync(10)
        thoughts = {r.thought for r in recent}
        assert "external note added elsewhere" in thoughts  # visible without reconstruction
        assert backend.count() == 2

    @pytest.mark.asyncio
    async def test_search_and_async_recent_see_external_append(self, tmp_path: Path) -> None:
        backend = TFIDFBackend(tmp_path, "test-agent")
        await backend.store("agent wrote this")
        with open(self._jsonl_path(tmp_path), "a") as f:
            f.write(self._external_line("test-agent", "pineapple harvest schedule"))

        assert any(r.thought == "pineapple harvest schedule" for r in await backend.recent(10))
        results = await backend.search("pineapple harvest")
        assert any(r.thought == "pineapple harvest schedule" for r in results)

    @pytest.mark.asyncio
    async def test_same_process_writes_still_visible(self, tmp_path: Path) -> None:
        """No regression: a note stored by this backend is immediately visible."""
        backend = TFIDFBackend(tmp_path, "test-agent")
        await backend.store("my own note")
        assert backend.count() == 1
        assert any(r.thought == "my own note" for r in backend.recent_sync(5))

    @pytest.mark.asyncio
    async def test_delete_preserves_external_append(self, tmp_path: Path) -> None:
        """A full-file rewrite (delete) must not drop a note appended by another process."""
        backend = TFIDFBackend(tmp_path, "test-agent")
        mine = await backend.store("my own note")
        # Another process appends a note after our last read.
        with open(self._jsonl_path(tmp_path), "a") as f:
            f.write(self._external_line("test-agent", "external survivor"))

        await backend.delete(mine)  # rewrites the file from the in-memory set

        thoughts = {r.thought for r in backend.recent_sync(10)}
        assert "external survivor" in thoughts  # not overwritten by the delete's _save
        assert "my own note" not in thoughts

    @pytest.mark.asyncio
    async def test_update_preserves_external_append(self, tmp_path: Path) -> None:
        backend = TFIDFBackend(tmp_path, "test-agent")
        mine = await backend.store("editable note")
        with open(self._jsonl_path(tmp_path), "a") as f:
            f.write(self._external_line("test-agent", "external survivor 2"))

        await backend.update(mine, text="edited note")

        thoughts = {r.thought for r in backend.recent_sync(10)}
        assert {"edited note", "external survivor 2"} <= thoughts

    @pytest.mark.asyncio
    async def test_store_does_not_mask_prior_external_append(self, tmp_path: Path) -> None:
        """store() must reload first so an earlier external append isn't masked/erased.

        Greptile sequence: external append X -> store(Y) -> delete(old) must keep X.
        """
        backend = TFIDFBackend(tmp_path, "test-agent")
        old = await backend.store("old note")
        # External append BEFORE our next store -- store() must pick it up.
        with open(self._jsonl_path(tmp_path), "a") as f:
            f.write(self._external_line("test-agent", "external before store"))

        await backend.store("my new note")  # must not mask the external record

        thoughts = {r.thought for r in backend.recent_sync(10)}
        assert "external before store" in thoughts  # visible, not masked
        assert {"old note", "my new note"} <= thoughts

        # And a subsequent full-file rewrite must not erase the external record.
        await backend.delete(old)
        thoughts_after = {r.thought for r in backend.recent_sync(10)}
        assert "external before store" in thoughts_after
        assert "old note" not in thoughts_after

    @pytest.mark.asyncio
    async def test_tolerates_partial_last_line(self, tmp_path: Path) -> None:
        backend = TFIDFBackend(tmp_path, "test-agent")
        await backend.store("complete note")
        # A concurrent appender mid-write leaves a truncated JSON line.
        with open(self._jsonl_path(tmp_path), "a") as f:
            f.write('{"memory_id": "mem-partial", "agent_id": "test-agent", "thoug')

        recent = backend.recent_sync(10)  # must not raise
        thoughts = {r.thought for r in recent}
        assert "complete note" in thoughts
        assert backend.count() == 1  # the partial line is skipped


class TestTFIDFAtomicSave:
    """Regression for issue #45: unique temps, mid-file preserve, save/append races."""

    def _jsonl_path(self, tmp_path: Path, agent_id: str = "test-agent") -> Path:
        return tmp_path / "memory" / agent_id / "memories.jsonl"

    @pytest.mark.asyncio
    async def test_save_uses_unique_temp_not_shared_memories_tmp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        backend = TFIDFBackend(tmp_path, "test-agent")
        await backend.store("note")
        staged: list[str] = []
        real_replace = os.replace

        def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            staged.append(Path(src).name)
            real_replace(src, dst)

        monkeypatch.setattr(os, "replace", spy_replace)
        backend._save()

        assert staged
        assert "memories.tmp" not in staged
        assert all(name.startswith(".memories.") and name.endswith(".tmp") for name in staged)
        # Staging file must be gone after atomic replace.
        assert not list((tmp_path / "memory" / "test-agent").glob(".memories.*.tmp"))

    @pytest.mark.asyncio
    async def test_mid_file_corrupt_line_preserved_across_save(self, tmp_path: Path) -> None:
        path = self._jsonl_path(tmp_path)
        path.parent.mkdir(parents=True)
        good1 = MemoryRecord(
            memory_id="mem-aaaa", agent_id="test-agent", thought="first"
        ).model_dump_json()
        good2 = MemoryRecord(
            memory_id="mem-bbbb", agent_id="test-agent", thought="second"
        ).model_dump_json()
        path.write_text(f"{good1}\nTHIS IS NOT JSON\n{good2}\n")

        backend = TFIDFBackend(tmp_path, "test-agent")
        assert backend.count() == 2

        # Full rewrite must not permanently erase the unreadable mid-file line.
        await backend.update("mem-aaaa", text="first edited")

        disk = path.read_text()
        assert "THIS IS NOT JSON" in disk
        assert "first edited" in disk
        assert "second" in disk

        # A fresh backend still sees both parseable records.
        fresh = TFIDFBackend(tmp_path, "test-agent")
        thoughts = {r.thought for r in fresh.recent_sync(10)}
        assert {"first edited", "second"} <= thoughts
        assert fresh.count() == 2

    @pytest.mark.asyncio
    async def test_partial_last_line_not_preserved_as_passthrough(self, tmp_path: Path) -> None:
        """Torn final lines are skipped, not written back as passthrough garbage."""
        backend = TFIDFBackend(tmp_path, "test-agent")
        mid = await backend.store("complete note")
        with open(self._jsonl_path(tmp_path), "a") as f:
            f.write('{"memory_id": "mem-partial", "agent_id": "test-agent", "thoug')

        # Force reload + rewrite.
        backend._stat = None
        await backend.update(mid, text="complete note edited")

        disk = self._jsonl_path(tmp_path).read_text()
        assert "complete note edited" in disk
        assert "mem-partial" not in disk
        assert not disk.endswith('{"memory_id": "mem-partial"')

    @pytest.mark.asyncio
    async def test_save_retries_when_append_races(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """If another writer appends while we stage a rewrite, merge and keep it."""
        backend = TFIDFBackend(tmp_path, "test-agent")
        mid = await backend.store("base note")
        path = self._jsonl_path(tmp_path)
        raced = {"done": False}
        real_write_text = Path.write_text

        def write_text_with_race(
            self: Path,
            data: str,
            encoding: str | None = None,
            errors: str | None = None,
            newline: str | None = None,
        ) -> int:
            n = real_write_text(self, data, encoding=encoding, errors=errors, newline=newline)
            if self.name.startswith(".memories.") and self.suffix == ".tmp" and not raced["done"]:
                raced["done"] = True
                external = MemoryRecord(
                    memory_id="mem-race",
                    agent_id="test-agent",
                    thought="appended during save",
                )
                with open(path, "a") as f:
                    f.write(external.model_dump_json() + "\n")
            return n

        monkeypatch.setattr(Path, "write_text", write_text_with_race)
        await backend.delete(mid)  # triggers _save with race

        thoughts = {r.thought for r in backend.recent_sync(10)}
        assert "appended during save" in thoughts
        assert "base note" not in thoughts
        # Survives a fresh load too.
        fresh = TFIDFBackend(tmp_path, "test-agent")
        assert any(r.thought == "appended during save" for r in fresh.recent_sync(10))

    @pytest.mark.asyncio
    async def test_shrink_merge_drops_stale_passthrough(self, tmp_path: Path) -> None:
        """Peer rewrite (file shrinks) must not reintroduce prior corrupt passthrough."""
        path = self._jsonl_path(tmp_path)
        path.parent.mkdir(parents=True)
        good = MemoryRecord(
            memory_id="mem-keep", agent_id="test-agent", thought="kept note"
        ).model_dump_json()
        path.write_text(f"{good}\nTHIS IS NOT JSON\n")

        backend = TFIDFBackend(tmp_path, "test-agent")
        assert backend.count() == 1
        assert "THIS IS NOT JSON" in backend._passthrough_lines

        # Peer atomically rewrote a smaller clean file (no corrupt line).
        peer = MemoryRecord(
            memory_id="mem-peer", agent_id="test-agent", thought="peer rewrite"
        ).model_dump_json()
        path.write_text(f"{peer}\n")
        assert path.stat().st_size < backend._stat[1]  # type: ignore[index]

        backend._merge_appended_from_disk()
        assert backend._passthrough_lines == []
        thoughts = {r.thought for r in backend.recent_sync(10)}
        assert thoughts == {"peer rewrite"}

        # A subsequent rewrite must not resurrect the stale corrupt line.
        backend._save()
        disk = path.read_text()
        assert "THIS IS NOT JSON" not in disk
        assert "peer rewrite" in disk

    def test_current_stat_uses_mtime_ns(self, tmp_path: Path) -> None:
        backend = TFIDFBackend(tmp_path, "test-agent")
        path = self._jsonl_path(tmp_path)
        path.write_text("{}\n")
        st = path.stat()
        assert backend._current_stat() == (st.st_mtime_ns, st.st_size)

    @pytest.mark.asyncio
    async def test_equal_size_mtime_change_reloads_not_noop(self, tmp_path: Path) -> None:
        """Equal-size peer rewrite must reload; no-op would clobber peer on save."""
        from datetime import UTC, datetime

        path = self._jsonl_path(tmp_path)
        path.parent.mkdir(parents=True)
        fixed_ts = datetime(2026, 1, 1, tzinfo=UTC)

        def _line(mid: str, thought: str) -> str:
            # Same mid/thought widths + fixed ts so payloads are equal length.
            return (
                MemoryRecord(
                    memory_id=mid,
                    agent_id="test-agent",
                    thought=thought,
                    ts=fixed_ts,
                ).model_dump_json()
                + "\n"
            )

        line_a = _line("mem-aaaa", "CONTENT-AAA")
        line_b = _line("mem-bbbb", "CONTENT-BBB")
        assert len(line_a) == len(line_b)

        path.write_text(line_a)
        backend = TFIDFBackend(tmp_path, "test-agent")
        assert any(r.memory_id == "mem-aaaa" for r in backend.recent_sync(5))
        prev_stat = backend._stat

        path.write_text(line_b)
        cur = path.stat()
        assert cur.st_size == prev_stat[1]  # type: ignore[index]
        assert cur.st_mtime_ns != prev_stat[0]  # type: ignore[index]

        backend._merge_appended_from_disk()
        thoughts = {r.thought.strip() for r in backend.recent_sync(10)}
        assert thoughts == {"CONTENT-BBB"}
        assert "CONTENT-AAA" not in thoughts

        # Subsequent save must not resurrect the pre-rewrite record.
        backend._save()
        disk = path.read_text()
        assert "mem-bbbb" in disk
        assert "mem-aaaa" not in disk
