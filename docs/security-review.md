# Security controls and review policy

## Generic local MCP connections (issue #26)

Connection profiles and tool permissions are separate. The shared registry/manager
does not inherit desktop MCP configuration or grant tools during discovery. Local
stdio servers are explicitly installed/operator-selected executables, not sandboxes;
their account-level OS access is outside a read-only annotation's guarantees. The
owned Windows job/POSIX group bounds process lifetime; explicit pipe inheritance
is tested on the real hidden Windows host. Only minimal OS settings plus configured
environment/credential references reach the child; required helper executables need
explicit configuration. The existing hidden Node preload also applies to these
servers, but arbitrary native descendants require operator acceptance.

Nested arguments use a bounded JSON Schema subset, with unsupported references,
regular expressions and executable extensions denied. Both local and server schemas
are enforced before dispatch; raw nested leaves/keys are privacy-checked before
escaping. Stderr is privately drained and bounded, never copied into Discord errors.
No mutating tools (#28) or full native installation portability (#25) is
claimed here. See [mcp-connections.md](mcp-connections.md) for limits, shared API,
verification boundaries and per-server acceptance.

## MCP authentication and credential storage (issue #27)

Profiles hold references only; values live in the OS credential store (Windows
Credential Manager, macOS Keychain with interaction disabled, Linux Secret Service
over an encrypted session in a killable 3-second helper) or in explicit read-only
`BOTBRIDGE_MCP_*` environment variables. There is no plaintext fallback. Native
values are bound to the installation folder, operator, alias and complete profile,
so they cannot follow an edited endpoint or another connection. Environment
references intentionally reuse externally managed values; use distinct variable
names when profiles need isolation. OAuth is a
public-client authorization-code flow with PKCE S256, state/issuer/resource/scope
binding and a single-use loopback callback; authorization endpoints need their own
`allowed_origins`/`internal_origins`. Refresh tokens rotate under a cross-process
lease with generation-fenced commits; `runtime_state/mcp_auth.sqlite3` holds no
token material. Credentials never enable tools or change identity/policy checks, and
resolved values join the request's redaction set before results reach a provider.
Available native values are read off-loop before argument/context filtering and
retained through public-reply filtering. The selected tool's arguments are checked
again against its actual resolved credentials immediately before dispatch. Failed
native cleanup cannot roll back logout's inactive generation; a late HTTP 401 only
expires the token that was actually presented. Browser authorization URLs receive
a bounded IPv4/IPv6 DNS preflight, but the external browser's later resolution and
redirects cannot be pinned by the bridge.
Native macOS/Linux stores are exercised in the dedicated `credentials-macos` and
`credentials-linux` CI jobs with disposable keychains; add both to the required
checks when the ruleset is next reviewed. See [mcp-authentication.md](mcp-authentication.md).
The macOS job runs on the `macos-15-intel` hosted image. Since November 2026, GitHub's
arm64 macOS hosts (`macos-15`, `macos-26`) often accept a job and never come online, so
the job is cancelled after 15 minutes without running a step (actions/runner-images#15291).
The Intel image runs the same macOS 15 Keychain. Both macOS 15 images retire on
November 29, 2027, so move the job to a supported image before then.
The Intel pool has the same problem less often (seen on 2026-12-16); re-running the
cancelled job is the remedy, since no step has run.
The Linux job removes the hosted image's packages.microsoft.com apt sources before
`apt-get update`. It installs only Ubuntu packages, and on 2026-12-16 that repository
returned 403, which made `apt-get update` fail before anything was installed.
CI uses Node 24.24.0. Node 24.15.0 had a Windows-only stack buffer overrun in its TCP
code (fixed in 24.16.0) that intermittently killed `npm audit` with exit code 0xC0000409
and no output (nodejs/node#62991).

## Repository protections

Configure the default branch to require a pull request, one independent approval of the latest
push, dismissal of stale approvals, resolved conversations, an up-to-date branch,
and passing required checks. There is no bypass list. Deletion and force pushes are
blocked. Linear history requires squash or rebase merging. An author cannot approve
their own PR; a solo maintainer needs another trusted reviewer with write access.
Do not grant repository access to an unknown account just to satisfy this rule.

Required checks are the Ubuntu 24.04 and Windows 2022 test jobs, Quality and
dependency audits, and both CodeQL language jobs. Repository settings enforce these
requirements; committing workflow YAML alone does not enable branch protection.
Review and verify the active GitHub ruleset after changing job names or permissions.

The Quality job runs the fail-closed `scripts/check_ci_policy.py` workflow checker.
The [prompt-injection policy](prompt-injection.md) describes trusted authorization
sources, adversarial AC evidence and why candidate-controlled CI still needs
independent review. MCP/web and scoped memory capabilities are disabled by default.

CI uses SHA-pinned actions, read-only checkout credentials and no application
secrets. Only the CodeQL job has permission to publish security findings. PR code
never runs in a `pull_request_target` context. Tests use hosted runners and synthetic
identities, never a production bot home. Dependencies and actions receive weekly
Dependabot PRs; updates must pass the same checks and approval requirements.
Action updates also need the matching `ACTION_PINS` entry in the policy checker.

Ruff checks and formats shipped Python and tests. Mypy strictly checks the provider
contract, atomic health I/O, capability, MCP connection/transport and
authentication/credential modules and the connection CLI; the remaining dynamically
configured Discord code is not yet fully typed. Bandit blocks all medium/high findings without
rule or vulnerability exclusions. Its remaining low-severity findings identify
subprocess imports and calls: commands use argument arrays, never user text as shell
syntax; tree termination addresses owned PIDs. Review these findings when process
code changes. The optional control window adds subprocess findings for PM2, npm,
preflight and provider status commands; all use fixed argument arrays and run only
on an explicit button press. Its recovery-task removal and status checks pass the
task name to PowerShell `-Command` only after restricting it to 1-64 characters of
`[A-Za-z0-9_-]`. See [local-control.md](local-control.md) for its loopback,
session-secret and error-message boundaries. Dependency audits cover the installed Python development/runtime
environment and both locked PM2/logrotate graphs, failing on any known advisory.

PM2's namespace adapter patches the internal `God.getMonitorData` method for
metadata-only recovery queries. Every PM2 upgrade must revalidate that internal
contract using actual daemon-loss and lifecycle tests, including normal monitoring.
The managed CLI recognizes leading global flags and their values before selecting
the command; an option value named `stop` cannot change a `list` command. Unknown
options preserve normal behavior and arguments are forwarded unchanged.
Management operations explicitly set `BOTBRIDGE_PM2_METADATA_ONLY=1` so process-name
lookup and operation summaries use metadata instead of blocking Windows WMI metrics.
This requires the pinned Client.executeRemote adapter too. Direct PM2 monitoring
without this opt-in retains normal CPU/memory collection.
The adapter intentionally requires PM2 7.1.4. A dependency update that
changes this version must update and retest the adapter and both npm manifests
together. The production logrotate installer copies the committed manifest and integrity
lock and runs npm ci with lifecycle scripts disabled; CI audits that same graph.
For 7.1.4, compared with the previously reviewed 7.1.2, the files the adapter depends on
are byte-identical: `lib/paths.js`, `lib/Client.js`, `lib/God/ActionMethods.js`,
`lib/API/Modules/NPM.js` and the command-line parser. `lib/God.js` changes how a stop
that arrives while an app is still starting is handled: an intentional stop no longer
marks the app online or arms a restart, and a stopped app with a restart delay now shows
`stopped` instead of `waiting restart`. The real lifecycle test asserts `stopped` for
exit code 103. Other changes are a cluster-mode `node_args` fix, TAR module path and
shell hardening (GHSA-wg6h-79r6-hmj7, GHSA-47x5-53jc-g6m5; BotBridge installs no TAR
modules), `pm2.flush` behavior and type definitions. PM2 now depends on `ws` 8.23.1,
which the shared override already pinned for GHSA-37g9-w4hg-h9qr. `cli-tableau` 2.0.1 is
now vendored in `modules/cli-tableau` with a prototype pollution fix, dropping `chalk`
and five transitive packages from both graphs; like the bundled Chokidar copy, npm
overrides and `npm audit` cannot see it. It only formats PM2's CLI tables.
For 7.1.2, compared with the previously reviewed 7.0.4, the socket-path module and the
module installer are unchanged. `Client.executeRemote` keeps its signature; the Client
changes only make RPC disconnects close the connection being closed. God monitoring keeps
`getMonitorData` and `getFormatedProcesses`; it now runs CPU/memory queries one at a time
with a timeout and skips invalid process IDs. The global command-line options that
`scripts/manage.py` parses are unchanged.
The actual Windows lifecycle test also disables the metadata flag and checks that
ordinary process monitoring still returns numeric CPU and memory measurements.
Both npm graphs keep the shared overrides, including `ip-address` 10.7.4 for
[GHSA-rxp7-6hxx-x8q5](https://github.com/advisories/GHSA-rxp7-6hxx-x8q5).
Both graphs also pin `semver` 7.8.6 for
[GHSA-rfgr-cjwv-66j6](https://github.com/advisories/GHSA-rfgr-cjwv-66j6), a ReDoS in range
parsing published on 2026-12-15. PM2 7.1.4 pins `semver` 7.7.2 exactly, so the override
replaces it. In the logrotate graph `deep-metrics` requires `semver` ^5.3.0, so a nested
override gives it the fixed 5.7.3 rather than forcing it across a major version; the PM2
graph carries the same nested entry, unused there, because both graphs share one override
list. BotBridge
itself never calls semver. PM2 parses ranges only from its own constants, matched against
Node versions; the one outside value it reads is the daily update check's reply from PM2's
version server, which it compares as a version with `semver.lt`, not as a range.
PM2 7.1.2 and later no longer depend on `ip-address`, `basic-ftp` or `chokidar`, so those
three overrides currently match nothing; they stay as a guard if a later version brings
the packages back. PM2 instead ships its own patched copy of Chokidar 3.6.0 for
`pm2 start --watch`, which npm overrides and `npm audit` cannot see. BotBridge services
run with `watch: false`, so that copy is not used here.
pm2-logrotate is pinned at 3.0.1, compared with the previously reviewed 3.0.0 package.
3.0.1 ships the Boolean setting fix that `scripts/fix_logrotate.py` used to apply,
so the script now only confirms that exact fixed parser is present and changes nothing.
Its other changes are in rotation itself: one copy per log file at a time, cleanup of a
failed archive, retention that matches only that file's own archives, and archives that
keep the original extension. BotBridge's PM2 logs end in `.log`, so archive names
are unchanged. Its dependency list is unchanged. The package also adds upstream test
files that BotBridge does not run.
The unit suite asserts lock equality and the shared override policy. Auditing known advisories and
exact coverage do not establish absence of unknown vulnerabilities.

Provider child environments replace inherited `NODE_OPTIONS` with an absolute path to
the checkout-owned `scripts/hidden_windows.cjs` preload. Node descendants inherit that
path, including Node tools launched during `/work`; keep the checkout at its configured
location. The preload wraps all seven child-process launch APIs and updates named ESM
exports. It preserves arguments, callbacks, environment, working directory and stdio.
It cannot intercept processes launched directly by native provider executables.
`BOTBRIDGE_SHOW_CONSOLE=1` is an operator-only troubleshooting setting, propagated into
provider children and the configured service roster. It changes console visibility,
not permissions, credential filtering or provider output capture. Default recovery
rejects a saved visible roster; restore and save the hidden ecosystem after debugging.
Node's launch options are documented at https://nodejs.org/api/child_process.html.

Privacy scanning propagates unreadable directory/file errors, rejects links and
Windows reparse points, and reads every Markdown file on each refresh. Each filter
batch uses a complete immutable snapshot; a failed scan cannot fall back to stale
rules or publish partially loaded rules. The privacy directory remains trusted, operator-managed storage. This
literal filter is not semantic DLP and cannot prevent a model paraphrasing private
information. Keep private information out of public context.

Runtime scans run in worker threads. The request and public context share one complete
input snapshot; public replies receive a fresh scan so rules or ACL changes during
provider execution still apply. Concurrent batches never use partially loaded rules.
Quota reservations precede acknowledgements and private-DM setup. Admission attempts
count against the per-minute limits, even when they later time out in the queue.
Daily capacity is reserved atomically while waiting, and spent only when the provider
starts. Queue timeouts, cancellation or other failures before that point release the
daily reservation without refunding the admission rate. Once the provider starts,
failures and timeouts remain charged because provider work may already have occurred.
Unused reservations expire after the configured total deadline plus 25 seconds of
cleanup grace, so a crash cannot strand daily capacity for a full day. Expired
reservations cannot start a provider or claim capacity already reassigned elsewhere.
When optional scoped capabilities are configured, the same daily reservation is
charged before the capability attempt; the following provider reply does not charge
it twice. Queue failures still refund unused daily capacity. See
[scoped capabilities](scoped-capabilities.md) for the operator-owned tool registry,
DNS pinning, internal-origin exceptions, credential/audit rules, protocol limits and
per-server acceptance requirements. This feature is disabled by default.

Tool-enabled `/work` requires the numeric owner, CodexBot, explicit enablement and
successful private-DM setup. Only the owner's request text is included; channel
history, display names, attachments and public-context files are excluded. Work
results remain private. Local work still has the owner's configured tool access;
it is not an isolation boundary for a compromised owner account.

Request counts persist in SQLite, using atomic transactions. Defaults allow six
human admission attempts per minute across identities, 30 admissions per bot per minute
and 200 per bot in a rolling day. Discussion continuations count toward bot limits.
When upgrading an existing database, historical admission records are conservatively
imported once as spent daily usage; they age out normally rather than resetting limits.
Failed provider attempts consume their reservation. Limits apply before invoking
providers, and do not measure tokens or currency; configure provider-side spend
limits where supported. Changing limits requires restarting the consumer.

Recovery validates saved roster, executable, working directory, home, hidden-window
policy, ordered arguments and interpreter before resurrection. It preserves stopped
or fatal services. Degradation returns exit code 1 and writes a bounded journal;
operators must inspect fresh recovery/health state and repair the cause. It does not
restart stopped services merely to make monitoring green.

Recovery's metadata-only process-list RPC avoids Windows CPU/memory query delays.
The adapter enables it only for an explicit boolean flag in pinned PM2 7.1.4;
normal monitoring continues to collect metrics. The actual scheduled-task test
verifies cold recovery, deliberately stopped service preservation and cleanup.
