# Security and data handling

Relora's development MVP is designed for loopback access by one user. It is
not hardened for direct exposure to the public internet.

## Sensitive files

The following contain credentials or private message data and must never be
committed, shared, or included in bug reports:

- `.env` and provider API keys;
- Telethon `*.session` files;
- the Relora SQLite database;
- downloaded attachment and thumbnail caches;
- OTP and Telegram 2FA values.

A Telethon session contains enough authorization material to control the
connected account. Treat it like an account password. The development build
does not provide application-level encryption; use a trusted machine and disk
encryption.

## Network boundary

- Bind the backend and Vite development server to `127.0.0.1`.
- Do not publish either port through a router, public tunnel, or unrestricted
  reverse proxy.
- A future remote-access release must add HTTPS deployment guidance, trusted
  host enforcement, secure cookies, and a reviewed proxy configuration.

## AI providers

AI is opt-in. Local embedding does not require sending messages to a remote
provider. If a remote chat or embedding endpoint is configured, the operator
is responsible for that provider's privacy, retention, and training settings.
Relora must show the active provider and requested data scope before enabling
remote processing.

Telegram's current content-licensing terms restrict using platform data with
AI/ML technologies. Running Relora personally or locally does not itself prove
compliance, and rights to a chat's content may belong to other participants.
Review the current [Telegram content licensing terms](https://telegram.org/tos/content-licensing)
and [Telegram API terms](https://core.telegram.org/api/terms) before enabling
AI features. Relora does not train or fine-tune models on Telegram data.

## Reporting a vulnerability

Do not open a public issue containing credentials, sessions, message text, or
screenshots of private chats. Provide a minimal reproduction using synthetic
data and redact local paths and account identifiers.

