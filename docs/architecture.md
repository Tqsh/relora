# Relora architecture

Relora treats Telegram as the source of truth and SQLite as a sparse,
persistent client cache. It intentionally does not mirror a user's entire
message history after login.

## Runtime

```text
Vue 3 / TypeScript / Vite
            │ REST + SSE
FastAPI, one process and one worker
 ├─ TelegramActor
 ├─ CacheCoverageService
 ├─ AgentService
 │   ├─ persistent sessions and turns
 │   ├─ get_entity / get_msg native tools
 │   └─ durable trace and safe run logs
 ├─ TodayService
 └─ DurableJobRunner
            │
SQLite WAL + FTS5 + optional sqlite-vec
```

Only `TelegramActor` may own the Telethon client and session. Adding Uvicorn
workers is unsafe because two clients must not share one Telethon SQLite
session. Scale-out, if it is ever needed, requires moving the actor into a
single dedicated process first.

## Sparse message cache

Messages enter the local database from one of five sources:

- `live_update`: a new or edited message received after Relora connects;
- `history_page`: a continuous page loaded while viewing or scrolling;
- `server_search`: an isolated Telegram keyword-search result;
- `ask_scan`: history fetched to answer a bounded question;
- `today_window`: the bounded local-day window used by Today.

`history_segments` records only history proven to be continuously fetched by
a cursor chain. A server-search hit never expands a segment. Telegram update
state means that live events have caught up; it does not prove that historical
messages are cached.

An upstream delete removes message text, attachment bytes, FTS/vector entries,
and derived evidence. A minimal tombstone remains so a stale cached copy cannot
reappear. Cache clearing is different: it removes coverage and permits a future
remote fetch.

## Persistent Agent

Search and Ask are one Agent product. A session contains immutable turn scope
snapshots, a compact summary of older valid turns, and the most recent eight
canonical answers. The model can call only two native read-only functions:
`get_entity(search|detail)` and `get_msg(search|latest|before|context)`.

Every run persists safe progress events, validated evidence references,
structured artifacts, model-call metrics and sanitized tool logs. Raw reasoning,
provider payloads and complete tool responses remain in memory only. Final
rendering starts only after claim evidence has been validated, and SSE can replay
from a per-run sequence cursor after reconnect.

## Read-only invariant

The MVP gateway exposes no send, forward, archive, mute, reaction, deletion,
membership, or read-ack method. Fetching history, running search, opening a
chat, downloading an attachment, Today, and Agent must not alter Telegram read
state.

Future mutations must use a proposal/confirmation/executor boundary and must
not be added directly to the AI provider interface.
