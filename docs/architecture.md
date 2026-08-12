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
 ├─ FederatedSearchService
 ├─ AskOrchestrator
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

## Search and Ask

Search returns local FTS results immediately and, while online, runs Telegram
keyword search in parallel. Results are de-duplicated by account, peer and
message ID. Remote hits are cached as isolated messages.

A bounded, single-chat Ask fills missing history segments up to the requested
time boundary or scan budget. An unbounded/global Ask combines cached hybrid
search with up to three remote keyword probes and must report that coverage is
best effort. Every run reports its actual range, counts, continuation cursor,
and limitations.

The LLM sees at most 100 source messages per call and is also capped by its
token budget. Map batches produce structured findings with evidence IDs;
reduce batches preserve those original IDs. Model output cannot introduce an
evidence ID that the server did not supply.

## Read-only invariant

The MVP gateway exposes no send, forward, archive, mute, reaction, deletion,
membership, or read-ack method. Fetching history, running search, opening a
chat, downloading an attachment, Today, and Ask must not alter Telegram read
state.

Future mutations must use a proposal/confirmation/executor boundary and must
not be added directly to the AI provider interface.

