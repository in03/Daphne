"""
Tier 2 local recall: hybrid search (FAISS + SQLite FTS5) with RRF merge.

Stores conversation turns and evicted working memory. Used by local_recall
before hitting Graphiti. Embeddings via OpenAI text-embedding-3-small.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, UTC
from pathlib import Path

import aiosqlite
import numpy as np

from .config import settings

logger = logging.getLogger(__name__)

EMBEDDING_DIM = 1536
RRF_K = 60

if settings.data_dir:
    LOCAL_STORE_DB_PATH = Path(settings.data_dir) / "local_store.db"
    FAISS_INDEX_PATH = Path(settings.data_dir) / "local_store.faiss"
else:
    LOCAL_STORE_DB_PATH = Path(__file__).parent.parent / "local_store.db"
    FAISS_INDEX_PATH = Path(__file__).parent.parent / "local_store.faiss"

_faiss_lock = asyncio.Lock()
_faiss_index: "faiss.IndexFlatL2 | None" = None
_faiss_row_to_chunk_id: list[int] = []  # row_id -> chunk id


def _get_embedding(text: str) -> list[float]:
    """Sync embedding call (OpenAI). Run in executor if needed from async."""
    from openai import OpenAI

    client = OpenAI(api_key=settings.openai_api_key or None)
    resp = client.embeddings.create(
        model="text-embedding-3-small",
        input=text[:8192],
    )
    return resp.data[0].embedding


async def _embed(text: str) -> list[float]:
    """Async wrapper: run embedding in executor to avoid blocking."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _get_embedding, text)


def _load_faiss() -> "faiss.IndexFlatL2":
    import faiss

    global _faiss_index, _faiss_row_to_chunk_id
    if _faiss_index is not None:
        return _faiss_index
    if FAISS_INDEX_PATH.exists():
        _faiss_index = faiss.read_index(str(FAISS_INDEX_PATH))
        # Rebuild row->chunk_id from DB on load (handled in init)
        _faiss_row_to_chunk_id = []
    else:
        _faiss_index = faiss.IndexFlatL2(EMBEDDING_DIM)
        _faiss_row_to_chunk_id = []
    return _faiss_index


def _save_faiss() -> None:
    import faiss

    global _faiss_index
    if _faiss_index is not None:
        faiss.write_index(_faiss_index, str(FAISS_INDEX_PATH))


@asynccontextmanager
async def _get_db() -> AsyncIterator[aiosqlite.Connection]:
    db = await aiosqlite.connect(LOCAL_STORE_DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL")
    try:
        yield db
    finally:
        await db.close()


async def init_local_store() -> None:
    """Create tables and FTS5. Rebuild FAISS row->chunk_id mapping from DB."""
    import faiss

    global _faiss_index, _faiss_row_to_chunk_id

    async with _get_db() as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS local_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                source TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL,
                faiss_row_id INTEGER
            )
        """)
        await db.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS local_chunks_fts USING fts5(
                user_id,
                content,
                content='local_chunks',
                content_rowid='id'
            )
        """)
        # Triggers to keep FTS in sync
        await db.execute("""
            CREATE TRIGGER IF NOT EXISTS local_chunks_ai AFTER INSERT ON local_chunks BEGIN
                INSERT INTO local_chunks_fts(rowid, user_id, content) VALUES (new.id, new.user_id, new.content);
            END
        """)
        await db.execute("""
            CREATE TRIGGER IF NOT EXISTS local_chunks_ad AFTER DELETE ON local_chunks BEGIN
                INSERT INTO local_chunks_fts(local_chunks_fts, rowid, user_id, content) VALUES ('delete', old.id, old.user_id, old.content);
            END
        """)
        await db.execute("""
            CREATE TRIGGER IF NOT EXISTS local_chunks_au AFTER UPDATE ON local_chunks BEGIN
                INSERT INTO local_chunks_fts(local_chunks_fts, rowid, user_id, content) VALUES ('delete', old.id, old.user_id, old.content);
                INSERT INTO local_chunks_fts(rowid, user_id, content) VALUES (new.id, new.user_id, new.content);
            END
        """)
        await db.commit()

    # Load FAISS and rebuild row->chunk_id mapping from DB
    global _faiss_index, _faiss_row_to_chunk_id
    async with _faiss_lock:
        if FAISS_INDEX_PATH.exists():
            _faiss_index = faiss.read_index(str(FAISS_INDEX_PATH))
        else:
            _faiss_index = faiss.IndexFlatL2(EMBEDDING_DIM)
        _faiss_row_to_chunk_id = []
        async with _get_db() as db:
            cursor = await db.execute(
                "SELECT id FROM local_chunks WHERE faiss_row_id IS NOT NULL ORDER BY faiss_row_id"
            )
            rows = await cursor.fetchall()
            _faiss_row_to_chunk_id = [r["id"] for r in rows]

    logger.info(f"Local store initialized at {LOCAL_STORE_DB_PATH}")


async def _add_chunk(user_id: str, source: str, content: str) -> int:
    """Insert chunk, embed, add to FAISS, update faiss_row_id. Returns chunk id."""
    await init_local_store()
    created_at = datetime.now(UTC).isoformat()

    embedding = await _embed(content)
    vec = np.array([embedding], dtype=np.float32)

    global _faiss_row_to_chunk_id
    async with _faiss_lock:
        async with _get_db() as db:
            await db.execute(
                """
                INSERT INTO local_chunks (user_id, source, content, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (user_id, source, content, created_at),
            )
            await db.commit()
            cursor = await db.execute("SELECT last_insert_rowid()")
            row = await cursor.fetchone()
            chunk_id = row[0]

        idx = _load_faiss()
        row_id = idx.ntotal
        idx.add(vec)
        _faiss_row_to_chunk_id.append(chunk_id)
        _save_faiss()

        async with _get_db() as db:
            await db.execute(
                "UPDATE local_chunks SET faiss_row_id = ? WHERE id = ?",
                (row_id, chunk_id),
            )
            await db.commit()

    return chunk_id


async def ingest_conversation(user_id: str, user_message: str, assistant_message: str) -> None:
    """Store one conversation turn for hybrid search. Fire-and-forget safe."""
    content = f"User: {user_message}\nAssistant: {assistant_message}"
    try:
        await _add_chunk(user_id, "conversation", content)
        logger.debug(f"[{user_id}] Ingested conversation chunk")
    except Exception as e:
        logger.warning(f"Local store ingest_conversation failed: {e}")


async def ingest_evicted_working_memory(user_id: str, key: str, value: str) -> None:
    """Store evicted working memory key-value for hybrid search."""
    content = f"{key}: {value}"
    try:
        await _add_chunk(user_id, "evicted_working_memory", content)
        logger.debug(f"[{user_id}] Ingested evicted working memory: {key}")
    except Exception as e:
        logger.warning(f"Local store ingest_evicted_working_memory failed: {e}")


def _rrf_merge(ranked_by_id: dict[int, list[float]]) -> list[int]:
    """Merge ranked lists by chunk id using RRF. Returns ordered chunk ids."""
    scores: dict[int, float] = {}
    for chunk_id, ranks in ranked_by_id.items():
        scores[chunk_id] = sum(1.0 / (RRF_K + r) for r in ranks)
    return [c for c, _ in sorted(scores.items(), key=lambda x: -x[1])]


async def search_hybrid(
    user_id: str,
    query: str,
    max_results: int = 10,
) -> list[dict]:
    """
    Run FTS and FAISS in parallel, merge with RRF. Returns list of dicts
    with keys: id, user_id, source, content, created_at.
    """
    await init_local_store()

    async def fts_search() -> list[tuple[int, int]]:
        """Returns (chunk_id, rank) list."""
        # FTS5: search content column, filter by user_id
        match_expr = "content:" + query.replace('"', '""') if query.strip() else ""
        if not match_expr:
            return []
        async with _get_db() as db:
            cursor = await db.execute(
                """
                SELECT rowid FROM local_chunks_fts
                WHERE local_chunks_fts MATCH ? AND user_id = ?
                ORDER BY bm25(local_chunks_fts) LIMIT ?
                """,
                (match_expr, user_id, max_results * 2),
            )
            rows = await cursor.fetchall()
        return [(r[0], i) for i, r in enumerate(rows)]

    async def faiss_search() -> list[tuple[int, int]]:
        """Returns (chunk_id, rank) list for this user."""
        if not settings.openai_api_key:
            return []
        query_embedding = await _embed(query)
        vec = np.array([query_embedding], dtype=np.float32)

        async with _faiss_lock:
            idx = _load_faiss()
            if idx.ntotal == 0:
                return []
            k = min(max_results * 2, idx.ntotal)
            distances, row_ids = idx.search(vec, k)

        async with _get_db() as db:
            chunk_ids = []
            for row_id in row_ids[0]:
                if row_id < 0 or row_id >= len(_faiss_row_to_chunk_id):
                    continue
                cid = _faiss_row_to_chunk_id[row_id]
                chunk_ids.append(cid)
            if not chunk_ids:
                return []
            placeholders = ",".join("?" * len(chunk_ids))
            cursor = await db.execute(
                f"SELECT id FROM local_chunks WHERE id IN ({placeholders}) AND user_id = ?",
                (*chunk_ids, user_id),
            )
            rows = await cursor.fetchall()
            user_chunk_ids = [r["id"] for r in rows]
        # Preserve order from FAISS (by distance), assign ranks
        order = {cid: i for i, cid in enumerate(chunk_ids) if cid in user_chunk_ids}
        return [(cid, order[cid]) for cid in chunk_ids if cid in order]

    fts_tuples, faiss_tuples = await asyncio.gather(fts_search(), faiss_search())

    fts_ranks = {cid: r for cid, r in fts_tuples}
    faiss_ranks = {cid: r for cid, r in faiss_tuples}
    all_ids = set(fts_ranks) | set(faiss_ranks)
    ranked_by_id: dict[int, list[float]] = {}
    for cid in all_ids:
        ranks = []
        if cid in fts_ranks:
            ranks.append(float(fts_ranks[cid]))
        if cid in faiss_ranks:
            ranks.append(float(faiss_ranks[cid]))
        if ranks:
            ranked_by_id[cid] = ranks

    merged_ids = _rrf_merge(ranked_by_id)[:max_results]
    if not merged_ids:
        return []

    async with _get_db() as db:
        placeholders = ",".join("?" * len(merged_ids))
        cursor = await db.execute(
            f"SELECT id, user_id, source, content, created_at FROM local_chunks WHERE id IN ({placeholders})",
            tuple(merged_ids),
        )
        rows = await cursor.fetchall()
    by_id = {r["id"]: dict(r) for r in rows}
    return [by_id[cid] for cid in merged_ids if cid in by_id]


async def get_chunks_by_ids(chunk_ids: list[int]) -> list[dict]:
    """Return chunk rows for the given ids (order not preserved)."""
    if not chunk_ids:
        return []
    await init_local_store()
    async with _get_db() as db:
        placeholders = ",".join("?" * len(chunk_ids))
        cursor = await db.execute(
            f"SELECT id, user_id, source, content, created_at FROM local_chunks WHERE id IN ({placeholders})",
            tuple(chunk_ids),
        )
        rows = await cursor.fetchall()
    return [dict(r) for r in rows]
