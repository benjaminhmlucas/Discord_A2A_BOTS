# Contributing

Use a separate checkout and synthetic fixtures. Run every check in [TESTING.md](docs/TESTING.md), including the release checker, unit tests, setup integration and exact coverage gates, before submitting a change. Never use production bot credentials or private memory in tests or pull requests.

Every shipped Python module must have 100% statement and branch coverage without exclusions. Do not remove modules from measurement or add coverage pragmas to meet the threshold. Add behavior tests for reachable paths; simplify provably unreachable code while preserving behavior. JavaScript production configuration also requires 100% coverage. Windows native integration must pass before release; a Linux-only run cannot verify Windows setup.

Keep configuration and credentials out of source. Add regression tests for changes to routing, numeric authorization, privacy filtering, bounded queues, cancellation, state transitions and log cleanup. Tests should assert behavior, including failures, rather than duplicate implementation.

Preserve the Windows duplicate-process mutex and kill-on-close job. Review CLI flags against the installed version before changing provider behavior. Keep public chat free of local execution tools and inherited integrations.

Pull requests need an independent approval of the latest push, resolved conversations and all required checks. Review approvals are dismissed when code changes. The enforced default-branch ruleset has no bypass list. See [security review policy](docs/security-review.md); MIT licensing and private vulnerability reporting are configured.

Dependabot groups weekly version updates by ecosystem (Python, GitHub Actions and PM2 tools) and assigns them to benjaminhmlucas. Review and test each grouped dependency graph together. Before closing superseded individual PRs, verify that the replacement contains every intended update and passes all required checks. Grouping does not approve, merge or resolve incompatible constraints automatically; security updates retain their existing separate behavior. See [GitHub's grouping reference](https://docs.github.com/en/code-security/reference/supply-chain-security/dependabot-options-reference#groups).

Python source has no comments and no docstrings. Explain intent through names, structure and tests, and fix the underlying problem instead of documenting a workaround. `python scripts/check_comments.py` enforces this: any new or changed Python file must have none. Existing files that still have them are listed with their content hash in `scripts/comment_debt.json`; editing such a file means removing its comments and deleting its entry. Never add entries to that file.

`SOURCE_MANIFEST.json` records a SHA-256 digest of every tracked file's committed content. `python scripts/check_manifest.py` fails when any digest is missing, extra or stale. After staging a change, including a Dependabot update, run `python scripts/check_manifest.py --write` and commit the result.

Keep action references pinned to verified upstream commits and synchronize any enforced trusted action allowlist in the same reviewed update. Every PM2 upgrade must update both locked npm graphs and revalidate the version-specific namespace/monitoring adapter with real lifecycle and recovery tests.

Run `python scripts/check_ci_policy.py`, `python scripts/check_comments.py`, `python scripts/check_manifest.py`, `ruff check .`, `ruff format --check .`, `mypy`, `bandit -r . -c pyproject.toml -ll`, and `python -m pip_audit --strict` after installing development requirements. Audit both locked npm manifests with `npm ci --ignore-scripts --prefix dependencies/pm2`, `npm audit --prefix dependencies/pm2 --audit-level=low` and the equivalent commands for `dependencies/logrotate`. CI also runs extended CodeQL analysis for Python and JavaScript. Workflow action updates must also update the reviewed commit in the checker's `ACTION_PINS`. Strict type checking covers the provider contract, health I/O, authorization and scoped capability/HTTP/MCP boundaries; expand it when changing additional interfaces.
