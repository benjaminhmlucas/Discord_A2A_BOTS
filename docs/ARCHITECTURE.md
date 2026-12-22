# Architecture

Each identity launcher selects its configured bot ID and calls the shared Discord consumer. Tokens are loaded only at runtime and the connected identity is checked against the configured ID.

The consumer checks the channel and numeric authorization, captures the original request and earlier history, redacts marked private values, and waits for a bounded queue slot. It calls the selected provider under a deadline, filters public output, and sends replies with restricted Discord mentions.

For a discussion, SQLite stores content-free transaction metadata. The next connected participant gets a fresh one-use handoff token. Duplicate or forged handoffs cannot advance the same transaction. A turn is handed over only after Discord confirms the post that carries the handoff, and every post uses a stable nonce so a retry cannot post twice ([safe delivery](safe-delivery.md)). Completion, expiry and failure close the chain.

Codex and Claude run isolated CLI subprocesses; Gemini uses bounded HTTP requests. Windows process protection prevents duplicate identities in the same checkout and terminates inherited descendants when a bot process exits.

PM2 supervises the bots, aggregate log manager and independent health monitor. Direct logs rotate before their byte limit. The log manager rotates PM2's own logs: when one reaches `rotate_bytes` (10 MB), it is gzipped to a dated archive and emptied in place, so PM2 keeps writing to the same file, and only the newest `retain_archives` (5) archives of each log are kept. Aggregate cleanup covers only configured top-level log scopes. Health includes connected identities, heartbeat freshness, provider failures with their [reasons](failure-reasons.md), each bot's [usage state](usage-eligibility.md), log-manager freshness and disk headroom.

This template deliberately excludes legacy listeners, unrelated integrations, nightly posting tasks, live diagnostics, personal memory, historical logs and repair backups.
