---
name: Tier 2 Local Recall
overview: Implement a local hybrid search layer (FAISS + SQLite FTS5) with RRF merge, ingest conversation and evicted working memory, add local_recall tool with parallel sub-queries, and automatic eviction when working memory exceeds key count. Marvin event handler for conversation capture where possible, post-response hook as fallback.
todos:
  - id: deps
    content: Add faiss-cpu and openai to pyproject.toml
    status: completed
  - id: local-store
    content: "Create daphne/local_store.py: SQLite FTS5 + FAISS, ingest_conversation, ingest_evicted_working_memory, search_hybrid with RRF"
    status: completed
  - id: config
    content: Add openai_api_key and working_memory_eviction_threshold to config.py
    status: completed
  - id: eviction
    content: Implement automatic eviction in set_working_memory when key count exceeds threshold
    status: completed
  - id: conversation-handler
    content: Create ConversationLogHandler with on_user_message/on_actor_message, wire into sms.py and cli.py
    status: completed
  - id: local-recall-tool
    content: Add local_recall(queries, user_id) tool with parallel sub-queries and RRF merge
    status: completed
  - id: agent-prompt
    content: Update AGENT_INSTRUCTIONS with Tier 2 (local_recall) and tool ordering
    status: completed
  - id: docker-env
    content: Add OPENAI_API_KEY to daphne-sms in both docker-compose files
    status: completed
  - id: readme-docs
    content: Document memory architecture, eviction behavior, RRF/alternatives in README
    status: completed
isProject: false
---

# Tier 2 Local Recall Implementation

## Architecture

```mermaid
flowchart TB
    subgraph ingestion [Ingestion]
        ConvLog[Conversation Logging]
        WMEvict[Working Memory Eviction]
    end

    subgraph store [Local Store]
        FTS[(SQLite FTS5)]
        FAISS[(FAISS Index)]
    end

    subgraph retrieval [Retrieval]
        local_recall[local_recall tool]
        RRF[RRF Merge]
    end

    UserMsg[User Message] --> ConvLog
    AgentMsg[Agent Response] --> ConvLog
    ConvLog --> FTS
    ConvLog --> FAISS

    set_working_memory --> WMEvict
    WMEvict --> FTS
    WMEvict --> FAISS

    local_recall --> FTS
    local_recall --> FAISS
    FTS --> RRF
    FAISS --> RRF
    RRF --> Results[Ranked Results]
```



## 1. Dependencies

Add to [pyproject.toml](pyproject.toml):

- `faiss-cpu` - Vector search
- `openai` - Embeddings (text-embedding-3-small)

SQLite FTS5 is built into Python's sqlite3; no extra package.

## 2. Local Store Module

**New file:** `daphne/local_store.py`

**Data model:**

- Table `local_chunks`: id, user_id, source (conversation | evicted_working_memory), content, created_at
- FTS5 virtual table `local_chunks_fts` over (user_id, content) for keyword search
- FAISS index: one per user_id (or single index with user_id filter at query time for simplicity)

**Storage layout:**

- SQLite: `{DATA_DIR}/local_store.db` (or same dir as memory.db)
- FAISS: `{DATA_DIR}/local_store_{user_id}.faiss` (per-user indexes) or single `local_store.faiss` with metadata in SQLite

**Key functions:**

- `ingest_conversation(user_id, user_message, assistant_message)` - embed both, insert into FTS + FAISS
- `ingest_evicted_working_memory(user_id, key, value)` - embed "key: value", insert
- `search_hybrid(user_id, query, max_results)` - run FTS and FAISS in parallel, merge with RRF
- `init_local_store()` - create tables, load/create FAISS index

**RRF formula:** `score = sum(1 / (k + rank))` with k=60 (standard). Merge by chunk id, sort by combined RRF score.

**Embedding:** OpenAI `text-embedding-3-small` via `openai` package. Need `OPENAI_API_KEY` in config (already used for Graphiti).

## 3. Conversation Ingestion

**Marvin event handler** (preferred): Create `ConversationLogHandler(AsyncHandler)` with `user_id` in constructor.

- `on_user_message(event)` - store `event.message` content in handler state
- `on_actor_message(event)` - extract assistant text via `get_text_from_parts`, now have user + assistant, call `ingest_conversation(user_id, user_msg, assistant_msg)` in background via `asyncio.create_task`
- Fire-and-forget; do not block response

**Integration points:**

- [daphne/sms.py](daphne/sms.py) `get_response()`: add `handlers=[ConversationLogHandler(phone_number)]` to `marvin.say_async`
- [daphne/sms.py](daphne/sms.py) `chat_stream`: add same handler to the `marvin.say_async` call
- [daphne/cli.py](daphne/cli.py) `run_chat()`: add handler with `user_id="cli"`

**Fallback:** If Marvin handler does not fire (e.g. different Marvin version), add post-response hook: after `marvin.say_async` returns, call `ingest_conversation(phone_number, message_text, str(response))`. Implement fallback in a way that only runs if handler did not capture (e.g. handler sets a flag, or we always run post-response as backup).

**Recommendation:** Use both - handler for streaming path (where we get messages as they arrive), post-response for non-streaming (simpler, we have both messages at end). For get_response we have both messages at return; for streaming the handler gives us on_actor_message at the end. So: handler is sufficient for both - we get user at start, assistant at end. Use handler only; add post-response as fallback if handler fails in testing.

## 4. Working Memory Eviction

**Automatic eviction** in [daphne/working_memory.py](daphne/working_memory.py):

- Add config: `WORKING_MEMORY_EVICTION_THRESHOLD` (default: 20 keys)
- In `set_working_memory()`: before/after the upsert, check total key count for user
- If count > threshold: select oldest N keys by `updated_at` (e.g. evict 5 or evict down to threshold-5)
- For each evicted key: call `ingest_evicted_working_memory(user_id, key, value)`, then `delete_working_memory(user_id, key)`

**README note:** Document that eviction is automatic at threshold; behavior may need tuning (evict count, threshold value). Monitor for over-eviction of still-relevant context.

## 5. local_recall Tool

**New tool** in [daphne/agent.py](daphne/agent.py):

```python
async def local_recall(queries: list[str], user_id: str = "cli") -> str
```

- Accept 1-5 queries (validation). Run each through `search_hybrid` in parallel via `asyncio.gather`
- Merge results across all queries with RRF (each query's result set gets its own rank, then fuse)
- Dedupe by chunk id
- Return formatted string (same style as deep_recall)
- Tool description: "Search local memory (recent conversations, evicted working memory). Cheap. Use this BEFORE deep_recall. You may pass multiple queries in parallel for different aspects of a question."

## 6. Agent Prompt Updates

Revise memory tier section in [daphne/agent.py](daphne/agent.py) AGENT_INSTRUCTIONS:

- **Tier 2 (new):** Local recall - `local_recall` searches recent conversations and evicted working memory. Use 1-3 parallel queries if helpful. CHEAP. Use before deep_recall.
- **Tier 3:** Deep archive (Graphiti) - `deep_recall` ONCE per topic only when local_recall finds nothing
- **Order:** Working memory -> Conversation history -> local_recall -> deep_recall

## 7. Config Updates

Add to [daphne/config.py](daphne/config.py):

- `openai_api_key: str = ""` - for embeddings (env: OPENAI_API_KEY)
- `working_memory_eviction_threshold: int = 20`
- Optional: `local_store_path` or use existing `data_dir`

## 8. Docker / Deployment

- Add `OPENAI_API_KEY` to daphne-sms container env (already in Graphiti; add to daphne-sms for embeddings)
- `daphne_data` volume already mounts `/data`; local_store.db and FAISS files go there
- No new volumes needed

## 9. README Documentation

Add section to [README.md](README.md) or [docs/](docs/):

- **Memory architecture:** Tier 1 (working memory), Tier 2 (local recall = FAISS + FTS5, RRF), Tier 3 (Graphiti)
- **Eviction:** Automatic when working memory exceeds N keys; document threshold, note to monitor behavior
- **Hybrid merge:** RRF used; mention alternatives (score weighting, vector-only fallback) for future tuning

## Files Changed Summary


| File                         | Change                                                |
| ---------------------------- | ----------------------------------------------------- |
| `pyproject.toml`             | Add faiss-cpu, openai                                 |
| `daphne/local_store.py`      | **New** - FAISS + FTS5, RRF, ingest + search          |
| `daphne/working_memory.py`   | Add eviction logic in set_working_memory              |
| `daphne/agent.py`            | Add local_recall tool, update prompt, tool order      |
| `daphne/sms.py`              | Add ConversationLogHandler to both say_async paths    |
| `daphne/cli.py`              | Add ConversationLogHandler with user_id=cli           |
| `daphne/config.py`           | Add openai_api_key, working_memory_eviction_threshold |
| `docker/docker-compose.yml`  | Add OPENAI_API_KEY to daphne-sms env                  |
| `scripts/docker-compose.yml` | Same                                                  |
| `README.md` or docs          | Memory architecture, eviction, RRF notes              |


