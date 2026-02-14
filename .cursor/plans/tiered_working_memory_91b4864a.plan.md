---
name: Tiered working memory
overview: Add a lightweight per-user working memory layer that sits between conversation history and Graphiti, reducing Graphiti calls from ~100% of interactions to only when the agent genuinely needs deep/archival recall. This is a prompt engineering + small persistence change, not a major architectural overhaul.
todos:
  - id: working-memory-persistence
    content: Create `daphne/working_memory.py` with SQLite persistence (get/set/delete/format) using existing aiosqlite dependency
    status: completed
  - id: update-context-tool
    content: Add `update_context` tool to agent with user_id parameter for working memory writes
    status: completed
  - id: rename-graphiti-tools
    content: Rename `save_memory` -> `archive_memory` and `recall` -> `deep_recall` with updated docstrings framing them as expensive/archival
    status: completed
  - id: revise-system-prompt
    content: Revise AGENT_INSTRUCTIONS with memory tier guidance so agent prefers working memory over Graphiti
    status: completed
  - id: inject-working-memory
    content: Modify `SMSHandler.get_response()` in sms.py to load and inject working memory into the instructions parameter
    status: completed
  - id: smoke-test
    content: "Test the flow end-to-end: first message populates working memory, subsequent messages use it without Graphiti calls"
    status: completed
isProject: false
---

# Tiered Working Memory for Daphne

## Why this is a small lift

Letta's "memory OS" sounds impressive but the core mechanism is straightforward: a text block the agent can edit + tools to do so + a system prompt that teaches the agent when to use each tier. The "OS" framing comes from the research paper analogy (virtual memory paging). The actual implementation is ~150 lines of new code and a system prompt revision.

What makes Letta complex is their *infrastructure* (hosted service, multi-agent orchestration, stateful server). For a single-user personal knowledge agent, we don't need any of that.

## Current flow (every turn)

```
User message -> Agent sees: system prompt + thread history + message
             -> Agent reflexively calls recall/save_memory (Graphiti)
             -> Graphiti: entity extraction + dedup + embedding + graph ops ($$$)
             -> Agent responds
```

## Proposed flow

```
User message -> Load working memory from SQLite
             -> Agent sees: system prompt + WORKING MEMORY + thread history + message
             -> Agent answers from working memory / conversation history (most turns)
             -> Agent calls update_context when it learns something new (cheap, local)
             -> Agent calls deep_recall / archive_memory ONLY when needed (rare)
             -> Agent responds
```

## Implementation

### 1. Working memory persistence -- new file `daphne/working_memory.py` (~80 lines)

Uses the existing `aiosqlite` dependency and the existing `reminders.db` database (or a separate `memory.db` in the same `DATA_DIR`).

Schema:

```sql
CREATE TABLE IF NOT EXISTS working_memory (
    user_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, key)
);
```

Exposes:

- `async get_working_memory(user_id: str) -> dict[str, str]`
- `async set_working_memory(user_id: str, key: str, value: str)`
- `async delete_working_memory(user_id: str, key: str)`
- `format_working_memory(memory: dict) -> str` -- renders the dict as the structured text block for injection

### 2. New agent tool -- `update_context` in [daphne/agent.py](daphne/agent.py)

```python
async def update_context(key: str, value: str) -> str:
    """Update working memory with a key-value pair.
    Use for persistent user facts: name, preferences, active lists, etc.
    This is FREE and instant -- prefer this over archive_memory for active context.
    To remove a key, pass an empty string as value.
    """
    # user_id injected via closure or global context
    await set_working_memory(user_id, key, value)
    return f"Context updated: {key}"
```

No LLM calls. No embeddings. Just a SQLite upsert. The tool is a closure created per-turn (so it captures the current `user_id`), or we pass `user_id` as a parameter.

### 3. Rename existing Graphiti tools for clarity

In [daphne/agent.py](daphne/agent.py):

- `save_memory` -> `archive_memory` (same implementation, new name + docstring)
- `recall` -> `deep_recall` (same implementation, new name + docstring)

The name change is important -- it signals to the agent that these are heavyweight operations, not the default choice.

### 4. Revised system prompt in [daphne/agent.py](daphne/agent.py)

Key additions to `AGENT_INSTRUCTIONS`:

```
## Memory Tiers

You have three levels of memory, from cheapest to most expensive:

1. **Working Memory** (always visible above): Contains active user context.
   - READ it first -- most questions can be answered from here.
   - UPDATE it with `update_context` when you learn persistent facts.
   - Keep it lean: user identity, preferences, active list names, current topics.

2. **Conversation History**: Recent messages are already in your context.
   - For "what did I just say" or continuing a topic, just look above.

3. **Deep Archive** (Graphiti): Structured knowledge graph. EXPENSIVE.
   - Use `deep_recall` ONLY when working memory + conversation can't answer.
   - Use `archive_memory` ONLY for information worth long-term structured storage.
   - Do NOT call these on routine interactions (greetings, simple list adds, etc.)
```

### 5. Inject working memory per turn in [daphne/sms.py](daphne/sms.py)

In `SMSHandler.get_response()` (around line 244), before calling `marvin.say_async`:

```python
# Load working memory for this user
memory = await get_working_memory(phone_number)
memory_block = format_working_memory(memory) if memory else "No working memory yet."

instructions=(
    f"## Working Memory\n{memory_block}\n\n"
    f"The user's phone number is {phone_number}. "
    f"Use this as the phone_number parameter for reminders.\n"
    f"Current time: {now_aest.strftime('%Y-%m-%d %H:%M %Z')} "
    f"(UTC: {now_utc.strftime('%Y-%m-%dT%H:%M:%S+00:00')})"
)
```

Working memory goes first in instructions (recency-adjacent to conversation history for best attention).

### 6. Tool binding with user context

The `update_context` tool needs to know which user it's operating on. Two options:

- **Option A (simple)**: Create the tool as a closure in `get_response()` that captures `phone_number`, and pass a per-turn tools list to `marvin.say_async`. Marvin supports this.
- **Option B (cleaner)**: Add `user_id` as a tool parameter and let the agent pass it (it already knows the phone number from instructions).

Option B is simpler to implement since it doesn't require changing how tools are registered on the agent singleton.

## What this does NOT include (the remaining 20%)

- **Local vector search layer**: A local embedding store for medium-term recall. Would further reduce Graphiti calls but requires embedding infrastructure. Can be added later.
- **Background consolidation**: A job that periodically moves important working memory into Graphiti for long-term graph storage. Nice-to-have, not urgent.
- **Pre-compaction flush**: OpenClaw-style "save before context is lost" mechanism. Marvin threads persist history, so this is less critical.
- **Automatic working memory updates**: Having the system auto-extract facts after each turn (requires an extra LLM call). The agent-driven approach is free.

## Files changed


| File                       | Change                                                                                                                   |
| -------------------------- | ------------------------------------------------------------------------------------------------------------------------ |
| `daphne/working_memory.py` | **New** -- SQLite persistence + formatting (~80 lines)                                                                   |
| `daphne/agent.py`          | Revised system prompt, add `update_context` tool, rename `save_memory`->`archive_memory`, rename `recall`->`deep_recall` |
| `daphne/sms.py`            | Load and inject working memory into `instructions` per turn                                                              |


## Expected cost impact

- Most turns: zero Graphiti calls (working memory + conversation history suffice)
- Occasional turns: one Graphiti call (deep recall or archival save)
- Estimated reduction: 70-80% fewer Graphiti calls, bringing ~$10 -> ~$2-3 over the same period
- Working memory cost: effectively zero (SQLite reads/writes, no LLM, no embeddings)

