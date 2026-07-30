"""TF-IDF memory backend — file-based JSONL storage with cosine similarity search."""

from __future__ import annotations

import logging
import math
import os
import re
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from hive.memory.semantic import MemoryRecord

logger = logging.getLogger(__name__)

# How many times _save will reload+retry when the JSONL changes underfoot
# (another process appended) before committing a final rewrite.
_SAVE_RACE_RETRIES = 3


def validate_agent_id(agent_id: str) -> None:
    """Reject path-traversal agent IDs (fail closed), matching notepad."""
    if not agent_id or "/" in agent_id or "\\" in agent_id or ".." in agent_id:
        raise ValueError(f"Invalid agent ID: {agent_id!r}")


class TFIDFBackend:
    """Default memory backend using JSONL file storage and TF-IDF search."""

    def __init__(self, storage_dir: Path, agent_id: str):
        validate_agent_id(agent_id)
        self._agent_id = agent_id
        self._dir = storage_dir / "memory" / agent_id
        self._dir.mkdir(parents=True, exist_ok=True)
        self._path = self._dir / "memories.jsonl"
        self._records: dict[str, MemoryRecord] = {}
        # Unreadable mid-file lines kept so a later _save cannot erase them.
        # Torn (unterminated) final lines are skipped, not preserved -- they are
        # expected from a concurrent appender mid-write.
        self._passthrough_lines: list[str] = []
        self._load()
        # (mtime_ns, size) of the JSONL as last loaded. Used to detect out-of-band
        # writes from other processes and reload the index without a restart.
        # mtime_ns (not float mtime) avoids coarse-second collisions when size
        # is unchanged after an in-place rewrite of equal length.
        self._stat = self._current_stat()

    def _current_stat(self) -> tuple[int, int] | None:
        try:
            st = self._path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _ingest_text(self, text: str, *, allow_torn_final: bool = True) -> None:
        """Parse JSONL ``text`` into ``_records`` / ``_passthrough_lines``.

        A complete append always ends in ``\\n``; if the file doesn't, the final
        line is a torn/half-written record we tolerate when ``allow_torn_final``.
        Mid-file failures are real corruption -- preserve the raw line so
        ``_save`` cannot destroy it.
        """
        if not text:
            return
        ends_clean = text.endswith("\n")
        # Split ONLY on "\n" -- str.splitlines() also breaks on \r, \v, \f, NEL
        # and Unicode line separators, which are legal inside JSON strings.
        lines = text.split("\n")
        if ends_clean and lines and lines[-1] == "":
            lines = lines[:-1]
        for idx, raw in enumerate(lines):
            line = raw.strip()
            if not line:
                continue
            try:
                rec = MemoryRecord.model_validate_json(line)
            except Exception:
                if allow_torn_final and idx == len(lines) - 1 and not ends_clean:
                    # Tolerate a partial/half-written last line from a concurrent
                    # appender; it will parse on the next reload once fully flushed.
                    continue
                # Mid-file soft parse error: keep the raw line for rewrite safety.
                if line not in self._passthrough_lines:
                    self._passthrough_lines.append(line)
                    logger.warning(
                        "Preserving unreadable memory line for agent %s (index %d)",
                        self._agent_id,
                        idx,
                    )
                continue
            self._records[rec.memory_id] = rec

    def _load(self) -> None:
        self._records = {}
        self._passthrough_lines = []
        if not self._path.exists():
            return
        self._ingest_text(self._path.read_text())

    def _reload_if_changed(self) -> None:
        """Reload the index if the JSONL changed on disk (another process appended).

        One cheap stat() per read; reloads only when (mtime, size) differs from
        the last load. In-process writes refresh the cached stat (see _append /
        _save), so they never trigger a redundant reload.
        """
        current = self._current_stat()
        if current == self._stat:
            return
        self._load()
        self._stat = current

    def _merge_appended_from_disk(self) -> None:
        """Merge newly appended lines without discarding in-memory mutations.

        Used by ``_save`` retries so a concurrent ``_append`` is kept, while a
        local delete/update that is not yet on disk is not undone by a full reload.
        """
        current = self._current_stat()
        if current == self._stat:
            return
        if current is None or self._stat is None or not self._path.exists():
            # No prior offset to merge from; additive full-file ingest of unknown ids.
            self._ingest_text(self._path.read_text() if self._path.exists() else "")
            self._stat = self._current_stat()
            return
        prev_size = self._stat[1]
        cur_size = current[1]
        if cur_size < prev_size:
            # Truncated/rewritten under us -- peer rewrite is source of truth.
            # Clear stale in-memory state before ingest so corrupt passthrough
            # (and deleted ids) from the prior file are not rewritten atop the
            # peer's content.
            self._records = {}
            self._passthrough_lines = []
            self._ingest_text(self._path.read_text())
            self._stat = self._current_stat()
            return
        if cur_size == prev_size:
            # Equal-size rewrite (mtime_ns changed): peer replaced content in
            # place. Reload like the shrink path -- a no-op would keep stale
            # in-memory state and clobber the peer on the subsequent replace.
            self._records = {}
            self._passthrough_lines = []
            self._ingest_text(self._path.read_text())
            self._stat = self._current_stat()
            return
        with open(self._path, "rb") as f:
            f.seek(prev_size)
            suffix = f.read().decode()
        self._ingest_text(suffix)
        self._stat = self._current_stat()

    def _serialize(self) -> str:
        lines = [r.model_dump_json() for r in self._records.values()]
        lines.extend(self._passthrough_lines)
        return "\n".join(lines) + "\n" if lines else ""

    def _save(self) -> None:
        """Atomically rewrite memories.jsonl from the in-memory index.

        Staging uses a unique temp file (never a fixed ``memories.tmp``) so
        concurrent writers cannot clobber each other's staged content. If the
        on-disk JSONL grows between stage and replace (an ``_append`` race),
        merge the new suffix and retry -- without a full reload that would undo
        local deletes/updates.
        """
        tmp: Path | None = None
        try:
            for attempt in range(_SAVE_RACE_RETRIES + 1):
                if attempt > 0:
                    self._merge_appended_from_disk()
                expected = self._stat
                content = self._serialize()
                if tmp is not None:
                    tmp.unlink(missing_ok=True)
                # Unique per attempt -- never the shared name memories.tmp.
                tmp = self._dir / f".memories.{uuid4().hex}.tmp"
                tmp.write_text(content)
                if self._current_stat() != expected and attempt < _SAVE_RACE_RETRIES:
                    continue
                os.replace(tmp, self._path)
                tmp = None
                self._stat = self._current_stat()
                return
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

    def _append(self, rec: MemoryRecord) -> None:
        with open(self._path, "a") as f:
            f.write(rec.model_dump_json() + "\n")
        self._stat = self._current_stat()

    async def store(self, text: str, metadata: dict[str, Any] | None = None) -> str:
        # Reload first: _append() refreshes self._stat, so without this an external
        # append since the last read would be masked (stat matches but the record
        # was never loaded) and later erased by a full-file _save().
        self._reload_if_changed()
        mid = f"mem-{uuid4().hex[:8]}"
        rec = MemoryRecord(
            memory_id=mid,
            agent_id=self._agent_id,
            thought=text,
            metadata=metadata or {},
        )
        self._records[mid] = rec
        self._append(rec)
        return mid

    async def search(self, query: str, top_k: int = 5) -> list[MemoryRecord]:
        self._reload_if_changed()
        if not self._records:
            return []
        query_tokens = _tokenize(query)
        if not query_tokens:
            return []

        idf = _compute_idf([_tokenize(_record_text(r)) for r in self._records.values()])
        query_vec = _tfidf_vector(query_tokens, idf)

        scored = []
        for rec in self._records.values():
            doc_vec = _tfidf_vector(_tokenize(_record_text(rec)), idf)
            sim = _cosine_similarity(query_vec, doc_vec)
            if sim > 0.05:
                scored.append((sim, rec))

        scored.sort(key=lambda x: x[0], reverse=True)

        now = datetime.now(UTC)
        results = []
        for _, rec in scored[:top_k]:
            rec.access_count += 1
            rec.last_accessed = now
            results.append(rec)

        if results:
            self._save()
        return results

    async def recent(self, limit: int = 5) -> list[MemoryRecord]:
        self._reload_if_changed()
        recs = sorted(self._records.values(), key=lambda r: r.ts, reverse=True)
        return recs[:limit]

    def recent_sync(self, limit: int = 5) -> list[MemoryRecord]:
        self._reload_if_changed()
        recs = sorted(self._records.values(), key=lambda r: r.ts, reverse=True)
        return recs[:limit]

    async def delete(self, memory_id: str) -> None:
        # Reload first: _save() rewrites the whole file from self._records, so
        # without this an external append since the last read would be lost.
        self._reload_if_changed()
        if memory_id in self._records:
            del self._records[memory_id]
            self._save()

    def count(self) -> int:
        self._reload_if_changed()
        return len(self._records)

    async def recall(self, memory_id: str) -> MemoryRecord | None:
        self._reload_if_changed()
        rec = self._records.get(memory_id)
        if rec:
            rec.access_count += 1
            rec.last_accessed = datetime.now(UTC)
            self._save()
        return rec

    async def update(
        self,
        memory_id: str,
        text: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        # Reload first so a full-file _save() preserves external appends.
        self._reload_if_changed()
        rec = self._records.get(memory_id)
        if rec is None:
            return False
        changed = False
        if text is not None:
            rec.thought = text
            changed = True
        if metadata is not None:
            rec.metadata = metadata
            changed = True
        if changed:
            self._save()
        return True

    async def consolidate(self, max_age_days: int = 30, min_access: int = 2) -> int:
        # Reload first so a full-file _save() preserves external appends.
        self._reload_if_changed()
        now = datetime.now(UTC)
        to_remove = []
        for mid, rec in self._records.items():
            age = (now - rec.ts).days
            if age > max_age_days and rec.access_count < min_access:
                to_remove.append(mid)
        for mid in to_remove:
            del self._records[mid]
        if to_remove:
            self._save()
        return len(to_remove)


_STOP_WORDS = {
    "the",
    "a",
    "an",
    "is",
    "are",
    "was",
    "were",
    "be",
    "been",
    "being",
    "have",
    "has",
    "had",
    "do",
    "does",
    "did",
    "will",
    "would",
    "could",
    "should",
    "may",
    "might",
    "shall",
    "can",
    "to",
    "of",
    "in",
    "for",
    "on",
    "with",
    "at",
    "by",
    "from",
    "as",
    "into",
    "through",
    "during",
    "before",
    "after",
    "and",
    "but",
    "or",
    "nor",
    "not",
    "so",
    "yet",
    "both",
    "either",
    "neither",
    "each",
    "every",
    "all",
    "any",
    "few",
    "more",
    "most",
    "other",
    "some",
    "such",
    "no",
    "only",
    "own",
    "same",
    "than",
    "too",
    "very",
    "just",
    "because",
    "about",
    "it",
    "its",
    "this",
    "that",
    "these",
    "those",
    "i",
    "me",
    "my",
    "we",
    "our",
    "you",
    "your",
    "he",
    "him",
    "his",
    "she",
    "her",
    "they",
    "them",
}


def _tokenize(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return [w for w in words if w not in _STOP_WORDS and len(w) > 1]


def _record_text(rec: MemoryRecord) -> str:
    """Extract searchable text from a record: thought + metadata string values."""
    parts = [rec.thought]
    for v in rec.metadata.values():
        if isinstance(v, str) and v:
            parts.append(v)
    return " ".join(parts)


def _compute_idf(docs: list[list[str]]) -> dict[str, float]:
    n = len(docs)
    if n == 0:
        return {}
    df: Counter[str] = Counter()
    for doc in docs:
        df.update(set(doc))
    return {term: math.log((n + 1) / (count + 1)) + 1 for term, count in df.items()}


def _tfidf_vector(tokens: list[str], idf: dict[str, float]) -> dict[str, float]:
    tf: Counter[str] = Counter(tokens)
    total = len(tokens) if tokens else 1
    return {t: (c / total) * idf.get(t, 1.0) for t, c in tf.items()}


def _cosine_similarity(a: dict[str, float], b: dict[str, float]) -> float:
    keys = set(a) & set(b)
    if not keys:
        return 0.0
    dot = sum(a[k] * b[k] for k in keys)
    mag_a = math.sqrt(sum(v * v for v in a.values()))
    mag_b = math.sqrt(sum(v * v for v in b.values()))
    if mag_a == 0 or mag_b == 0:
        return 0.0
    return dot / (mag_a * mag_b)
