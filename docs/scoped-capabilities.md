# Scoped MCP and web access (issue #17)

Capabilities are disabled in fresh installations and when existing configuration
omits the `capabilities` key. Native Codex, Claude and Gemini providers keep their
existing text-only restrictions. The bridge executes one explicit read-only operation
and supplies its result as untrusted data to the selected provider. Models, channel
history, attachments, display names, bot handoffs and remote tool descriptions cannot
select operations or grant permissions. Ordinary text replies continue to work when
a capability server fails.

## Commands

Use a numeric bot mention in the configured channel, followed by one command:

```text
<@BOT_ID> /web https://example.com/page
<@BOT_ID> /search search terms
<@BOT_ID> /mcp docs {"query":"search terms"}
<@BOT_ID> /mcp list
```

`/web` fetches one page with GET. It does not execute scripts, load linked resources,
use browser sessions or log into sites. `/search` calls the configured MCP search alias
with a `query` string. `/mcp` selects a configured alias, never an arbitrary endpoint or
tool name. Every MCP alias references a connection and declares bounded scalar or
nested object/array arguments through an explicit
[input schemas](mcp-connections.md). Fixed arguments cannot be overridden. A command
inside `/discuss`, `/work`, a quote or a tool result does not invoke this dispatcher.
Discussion continuations cannot invoke capabilities. A bot reply beginning with one
of these commands remains ordinary discussion text, including with capabilities disabled.
An explicit human capability command is denied when capabilities are disabled;
it does not fall back to a model reply.

`/mcp list` is for the owner only. It shows the aliases this bot lets the owner use,
each with an example of its required argument names and types, and names any optional
ones. Fixed arguments, connection names, endpoints, remote tool names and credentials
are never shown, and listing contacts no server. The reply goes to the owner's DM
with this bot; the channel only gets a notice that it was delivered privately.
Anyone else gets the usual capability denial.

## Operator configuration

Add a reviewed `capabilities` object to the ignored `bridge_config.json`. This example
remains disabled; replace the URL, actual tool name and numeric identities with values
verified for your read-only server before considering enablement:

```json
{
  "enabled": false,
  "web": false,
  "internal_origins": [],
  "connections": {
    "version": 1,
    "servers": {
      "docs-server": {
        "transport": "http",
        "endpoint": "https://mcp.example.com/mcp",
        "protocol": "2025-11-25",
        "authentication": {
          "type": "bearer",
          "credential": {"source": "environment", "name": "BOTBRIDGE_MCP_DOCS"}
        }
      }
    }
  },
  "tools": {
    "docs": {
      "connection": "docs-server",
      "name": "search_docs",
      "read_only": true,
      "user_ids": [123456789],
      "bot_ids": [987654321],
      "input_schema": {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
        "additionalProperties": false
      },
      "fixed_arguments": {"collection": "public"}
    }
  },
  "search": "docs"
}
```

User and bot IDs must also appear in the bridge's global allowlist and enabled roster.
Every tool needs its own explicit user/bot scope. At most 32 aliases are allowed;
`list` and `web` are reserved in any letter case and are rejected as aliases;
argument graphs share the [schema and size limits](mcp-connections.md).
Search aliases require the exact query-only input schema shown above.
The unreleased inline HTTP/`parameters` format is replaced, with no migration path.
`{"type": "none"}` selects an unauthenticated server. Environment reference names must
start with `BOTBRIDGE_MCP_` and use uppercase ASCII; existing Discord/provider credentials
cannot be selected. Set the value in the bot process environment without committing it
or posting it in Discord, then restart through the normal deployment process. Native
OS credential stores, custom headers and OAuth sign-in are described in
[mcp-authentication.md](mcp-authentication.md).

All configured tools must have `read_only: true`; other values fail configuration
validation, including when requested by the owner. This ticket provides no new file writes,
memory access, shell execution or external write approvals. Existing owner-only private
`/work` remains a separate explicitly enabled capability; scoped memory (issue #18) has its
own policy in [scoped-memory.md](scoped-memory.md).
`read_only: true` is an operator assertion, not a sandbox for a malicious MCP server.
Review the server implementation, credential scopes and fixed collection/resource
arguments before granting it access. Remote annotations confer no authority to allow
a call. An explicit `readOnlyHint: false` or `destructiveHint: true` in the discovered
tool definition vetoes the call; malformed annotations or non-boolean values for these
hints also fail closed. Missing hints preserve the operator-approved policy. These
checks cannot prove that a server truthfully describes its behavior.

Public destinations require HTTPS and globally routable unicast addresses. DNS answers
are checked and the connector uses those same addresses, with no DNS cache, proxy or
cookies. A mixed public/private DNS answer fails closed. Each web redirect is rechecked.
The public policy also conservatively blocks IPv6 translation/tunnel ranges, deprecated
site-local and reserved addresses (including deprecated IPv4-compatible IPv6) and
the IETF special-purpose block `2001::/23`. IPv4-mapped IPv6 is classified using its
embedded IPv4 address, so mapped public IPv4 remains permitted. It handles
`192.0.0.0/24` explicitly (except its two public anycasts) because the supported Python
3.11 runtime predates [classification fixes](https://docs.python.org/3/library/ipaddress.html#ipaddress.IPv4Address.is_global).
MCP redirects are refused so bearer credentials cannot follow them. An internal server
needs a separate explicit entry in `internal_origins`, such as
`https://mcp.internal.example:8443`, with no path, query, credentials or wildcard.
That exact scheme/host/port grants an exception to public-address and HTTPS requirements
for both MCP and `/web`; it does not grant other internal destinations. Plain HTTP in
this list deliberately permits cleartext traffic and must be confined to a trusted
local test service. Keep credentials on HTTPS in deployments.

## Supported protocol and provider behavior

Each tool specifies exactly one supported protocol; negotiation cannot downgrade to
another revision. **MCP 2026-07-28 Streamable HTTP** uses stateless POST JSON-RPC,
protocol/method/name headers and client `_meta`. **MCP 2025-11-25 Streamable HTTP**
uses initialize/initialized and an optional server session ID, followed by best-effort
bounded DELETE cleanup. Session IDs are treated as sensitive and redacted alongside
bearer credentials. Both accept bounded JSON or request-scoped SSE responses and
support paginated `tools/list` and text `tools/call` results. SSE is parsed incrementally:
empty priming events and comments are ignored, LF/CRLF/CR framing and split UTF-8
are supported, and the first correlated final response completes the request without
waiting for EOF. An unterminated event is not dispatched; bytes after the final response
are not processed. Legacy request cancellation or timeout sends a best-effort
`notifications/cancelled` carrying the active request ID, even without a session.
Initialization is never cancelled. Modern HTTP cancellation closes the stream and
sends no legacy notification. Request IDs are random safe JSON integers to avoid
fixed-ID reuse across sessionless clients. A server can decline cancellation; this
client signals it but cannot guarantee remote execution stops. Sensitive session state lasts
only for the active bridge request. The client does not import server instructions, roots, sampling, elicitation, provider
configuration, hooks or plugins. Server-initiated requests, input requests, non-text
results and schemas requiring `x-mcp-header` mirroring fail closed. There are no
subscriptions, reconnections or persisted sessions. Other protocol revisions and legacy
HTTP+SSE transports are unsupported; OAuth uses the explicit operator sign-in described
in [mcp-authentication.md](mcp-authentication.md). Local stdio 2025-11-25 is
available through [registered connection profiles](mcp-connections.md); use a compatible server
rather than relaxing the checks. See the [stateless transport specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http)
and [2025 Streamable HTTP specification](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports).

| Provider identity | Dispatch | Native tools/inherited MCP |
| --- | --- | --- |
| CodexBot | Bridge HTTP/stdio -> sanitized result -> existing Codex text call | Disabled in public mode |
| ClaudeBot | Bridge HTTP/stdio -> sanitized result -> existing Claude text call | Disabled in public mode |
| AntigravityBot | Bridge HTTP/stdio -> sanitized result -> existing Gemini text call | No native tools configured |

HTTP/web commands launch no subprocesses; registered stdio profiles launch an
explicit operator-selected server under the [owned process host](mcp-connections.md).
Hidden Windows defaults and `BOTBRIDGE_SHOW_CONSOLE=1` remain available. Codex's own
[MCP configuration](https://learn.chatgpt.com/docs/extend/mcp?surface=cli) is intentionally
not used as a bridge capability registry.

## Limits, privacy and acceptance evidence

Each admitted command shares the existing persistent human/bot admission limits,
daily allowance, queue capacity and per-bot execution lock. Daily capacity is charged
when a capability attempt starts, before any network activity; its subsequent provider
reply uses that same reservation. Capability failure/cancellation after that point stays
charged. Cancellation or expiry while still queued gives the daily reservation back.
HTTP operations have a 15-second total network deadline, a 64 KiB body limit per response,
three web redirects or three MCP discovery pages, and at most one MCP tool call.
2025-11-25 initialization/notification, cancellation signalling and session termination add
protocol-only requests; cancellation and termination share at most two additional seconds,
and cleanup does not mask a call failure. Bodies
with compression are refused. Tool text supplied to providers is capped at 16000
characters. Stdio uses the separate framing/stderr bounds and owned lifecycle in
[MCP connections](mcp-connections.md). Network I/O is asynchronous; privacy scans
run off the event loop.

Actual argument values are privacy-checked before JSON escaping or network dispatch.
Tool output is checked against current private-memory rules and known scoped
credentials before being supplied to a provider; public replies are checked again.
HTTP credentials go only in the selected server's Authorization header; stdio credentials
go only to explicitly configured child environment names. Audit entries record
the configured alias (or generic command), authorization decision and outcome; they
contain no queries, URLs, arguments, result bodies or exception messages. Literal
redaction is not semantic DLP against a server that encodes or paraphrases a secret;
do not register untrusted servers or give them credentials beyond their scope.

`tests/test_capability_http.py` uses real local sockets for redirects, private DNS
destinations, pinned connection addresses, oversized bodies, compression, encoding,
timeouts and cancellation. Only OS DNS resolution is substituted for deterministic
DNS tests. `tests/test_capabilities.py` runs the actual HTTP/MCP client and Discord
consumer against a local server, covering both protocols, sessions/cleanup, JSON/SSE, malformed protocol replies,
registry/identity scopes, injection in descriptions/results, private arguments with
quotes/backslashes, synthetic credential redaction, all three identities, persistent
quota charging, replay and queued expiry. External model inference is a controlled
test sink, not a replacement for the authorization or transport being tested.
`tests/test_mcp_streaming.py` adds held-open SSE streams, empty primers, chunked
framing/UTF-8, bounded malformed and oversized events, and real cancellation notifications
for active discovery/tool requests. It checks initialization exclusions, both protocol
revisions, sessionless requests, timeouts and failed/hanging cleanup.
`tests/test_mcp_list.py` covers `/mcp list` through the Discord consumer: owner-only
parsing, refusal for other users, bots and disabled capabilities, per-user and per-bot
filtering, examples that show only argument names and types, no server contact, no
internals or credentials in the reply, delivery to the owner's verified DM only, and
rejection of `list` and `web` aliases in any letter case.

These isolated checks do not establish acceptance of an operator's particular server,
credential scope or live Discord delivery. Keep the feature disabled until required CI,
security review and an isolated acceptance run for each configured tool/server pass.
Record the exact configuration revision, server protocol, tool arguments/scopes and
redacted outcome before a separately authorized deployment. No live acceptance or
deployment is claimed by the automated fixture tests.
