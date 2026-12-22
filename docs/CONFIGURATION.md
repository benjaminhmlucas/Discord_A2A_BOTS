# Configuration

Run `initialize.py` with your own IDs. It refuses to overwrite existing local settings, stores no credentials and starts no processes.

| File | Purpose | Commit? |
|---|---|---|
| `bridge_config.example.json` | Zero IDs and empty roster; reference defaults | Yes |
| `bridge_config.json` | Your channel, owner, bot identities and trusted-user allowlist | No |
| `local_settings.example.json` | Relative Node/CLI/privacy-directory examples | Yes |
| `local_settings.json` | Machine-specific runtime paths | No |
| `public_context.example.md` | Fictional example context | Yes |
| `public_context.md` | Locally approved public provider context | No |
| `.env.example` | Credential variable names with blank values | Yes |
| `.env` and authentication stores | Actual credentials | No |
| `log_management.config.json` | Resolved local log scopes, rotation size (`rotate_bytes`), archives kept per log (`retain_archives`) and retention thresholds. `rotate` marks the folder whose PM2 application logs are rotated; other scopes are only cut to size. `rotate_bytes` can't exceed `max_active_file_bytes`. | No |
| `.pm2/`, `runtime_state/`, `private_memory/` | Process state, transactions, local context and logs | No |

`bot_ids` maps `codex`, `antigravity` and `claude` to distinct Discord application/user IDs. `enabled_bots` defines participation order as a subset of those IDs. Restart bots after changing identities or roster. Initialization enables all three; tokens must belong to the corresponding identities.

`allowed_user_ids` accepts trusted numeric Discord users. An empty list is invalid. `owner_id` identifies the single local-work owner, while `allow_work` defaults to false. The owner must also be allowlisted for requests.

`collaboration` holds the bot collaboration settings and defaults to `{"phase1": false}`. Turning `phase1` on makes failure notices name the bot and its [failure reason](failure-reasons.md), and makes discussions hand turns only to bots that are connected and within their provider and local limits ([usage and eligibility](usage-eligibility.md)); reasons and usage are recorded in health files and logs either way. The optional `usage_ttl_seconds` (integer, 60 to 86400, default 600) sets how long usage observations stay fresh. The optional `delivery_window_seconds` (integer, 30 to 300, default 120) bounds how long a failed send is retried with the same nonce, and how long an unconfirmed post waits before the bridge checks channel history ([safe delivery](safe-delivery.md)); it applies whether `phase1` is on or off.

`BOTBRIDGE_CONFIG_FILE` is a configuration-path override used by offline tests. Do not set it in production unless deliberately selecting another local configuration. It does not override the separate local settings file.

The default model entry for Codex is blank so the CLI uses its default. Configure a model available to your account if needed. The Gemini model and provider CLI versions are documented starting points; changing them requires verification with your account.

`local_settings.json` may also contain an optional `runtime_credentials` list of credential names. When present, providers read each listed name only from this installation's OS credential store and fail closed if it is missing; unlisted names keep using the process or Windows User environment. The [local control window](local-control.md) maintains this list when you save or remove a credential. `runtime_state/control_verified.json` records only the time each credential was last verified there, never a value.

The local privacy-marker directory is not automatically added to public context. Keep it outside Git. Marked values are literal redaction rules, not a general classification system.
