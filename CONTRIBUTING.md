# Contributing to Relora

Relora is an early, read-only client-cache MVP. Changes should preserve these
invariants:

- Telegram remains the source of truth; startup never triggers full-history
  backfill.
- Search hits and live updates do not claim continuous history coverage.
- No read acknowledgement or Telegram mutation is sent by a read path.
- Offline and partial results report their coverage honestly.
- Logs, tests, fixtures, screenshots, and issues contain no real user data.

Use Python 3.12 with `uv` for the backend and Node.js with `pnpm` for the
frontend. Add focused tests for behavior changes. Never use a real Telegram
account in automated tests; the gateway must be replaced by a fake.

