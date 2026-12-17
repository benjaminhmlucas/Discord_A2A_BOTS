# Provider usage and handoff eligibility

Each bot records what its provider reports about usage limits. When `collaboration.phase1` is on, a discussion hands the next turn only to a bot that is connected to Discord and allowed to use its provider. With the flag off, usage is still recorded and shown in the health file, but discussions keep the fixed bot order.

Usage state comes only from signals the bridge reads itself: provider events, typed provider failures and the bridge's own request budgets. Text in a reply never changes it.

## What is recorded

Observations are stored in the `provider_usage` table of `runtime_state/discussions.sqlite3`, which every bot process shares. There is one row per bot and limit window. A row holds the status (`allowed`, `warning` or `rejected`), the utilization as a fraction from 0 to 1 when known, the reset time, the failure reason for a rejection, when it was observed, its source (`reply` or `failure`) and a strike count.

| Source | Recorded as |
|---|---|
| Claude `rate_limit_event` during a successful reply | The latest event per window: `allowed`, `allowed_warning` (stored as `warning`) or `rejected`, with `utilization` and `resetsAt` when present |
| A provider failure with reason `usage_limited` or `rate_limited` | A `rejected` row for the failure's limit type (`unknown` when none), with its reset time |
| Any successful provider reply | Clears every `rejected` row for that bot |

The Claude field meanings come from the event schema in the pinned Claude Code CLI 2.1.112: `utilization` is a fraction (the CLI shows it as a percentage), `resetsAt` is in epoch seconds, and `rateLimitType` is `five_hour`, `seven_day`, `seven_day_opus`, `seven_day_sonnet` or `overage`. The CLI emits the event only when limit information changes, so a successful reply is also treated as evidence that the bot is not limited. Gemini failures arrive through the typed reasons described in [failure-reasons.md](failure-reasons.md). Codex reports no usage yet, so it stays `unknown` and remains eligible.

## Merge rules

- A new observation for a window replaces the old one. If it omits utilization, a fresh earlier value with the same status is kept. If it omits the reset time, an earlier reset with the same status is kept while it is still in the future, however old the row is. A reset time that has already passed is discarded, so a repeated rejection falls back to backoff instead of being treated as already reset. Missing fields never erase a known value.
- Several Claude events for the same window in one response are merged the same way before they are stored, so a later event without utilization does not drop the value an earlier one reported. When the response ends in a rejection, the reported failure uses that merged rejection, so a repeated rejection without `resetsAt` keeps the reset time an earlier one gave.
- Numbers that are out of range, including integers too large for a float, are treated as missing and never cause a valid reply to be discarded. A fractional reset time is truncated to whole seconds before its range is checked, so a value below one second counts as missing.
- Repeated rejections of the same window add a strike.
- `allowed` and `warning` rows expire after `usage_ttl_seconds` (default 600). An expired row means `unknown`, never "nothing used".

## Eligibility

A bot's usage state is one of:

| State | When | Handoff effect with phase1 on |
|---|---|---|
| `limited` | A `rejected` row is still held | Skipped |
| `warning` | A fresh `warning` row exists | Skipped while another eligible bot exists |
| `ok` | A fresh `allowed` row exists | Eligible |
| `unknown` | No fresh information | Eligible |

A rejection is held until its reset time. Without a reset time it backs off from the time it was observed: 60 seconds doubling to 15 minutes for `rate_limited`, and 15 minutes doubling to 6 hours for `usage_limited`, per strike. Once the hold ends, the bot becomes eligible again for its next turn, which serves as the recheck; only a successful reply clears the record. Gemini's exhausted prepaid credit (`prepaid_credit`) has no automatic recheck and stays limited until a request to that bot succeeds, for example a direct mention from the owner after credit is restored.

A bot whose own local request budget (`bot_requests_per_minute` or `bot_requests_per_day`) is spent is also skipped, because it would refuse the turn.

## Choosing the next participant

With phase1 on, the bridge walks the roster in order, starting after the bot that just replied:

1. Bots that are offline, have spent their local budget, or are `limited` are skipped.
2. The first bot that is `ok` or `unknown` takes the turn.
3. If every remaining bot is in `warning`, the one with the lowest known utilization takes it; unknown utilization counts as highest, and ties keep roster order.
4. If no bot qualifies, the discussion stops with a notice naming each participant and why, for example: "_(Discussion stopped: CodexBot reached its usage limit (resets in 2 hours); AntigravityBot is offline.)_", with Discord rendering the reset time.

Each skipped participant is logged as `Request <id> next participant <name> skipped: <reason>`, where the reason is `bot_offline`, `admission_limited`, `usage_limited`, `rate_limited` or `usage_warning`. A warning never interrupts a turn already running. Replacing a bot that fails during its own turn is a later Phase 1 change.

## Health

Each health file has a `usage` object for its bot: `state`, `reason` (for `limited`), `until` (the reset or hold end, or null when held until success) and `utilization` (the highest known warning utilization).

## Configuration

`collaboration.usage_ttl_seconds` sets how long `allowed` and `warning` observations stay fresh. It must be an integer from 60 to 86400 and defaults to 600.

## Tests

| Criterion | Tests |
|---|---|
| Missing, null, stale, sparse or malformed data yields unknown and never erases a known restriction | `tests/test_usage.py`: `test_sparse_updates_merge_and_never_erase_a_known_value`, `test_merge_keeps_known_fields_only_for_the_same_status`, `test_sparse_claude_events_in_one_response_keep_the_known_utilization`, `test_huge_integers_are_rejected_without_overflow`, `test_malformed_usage_numbers_never_discard_a_valid_reply`, `test_a_fractional_reset_below_one_second_never_discards_a_valid_reply`, `test_a_fractional_reset_below_one_second_on_a_rejection_is_dropped`, `test_eligibility_states`, `test_claude_observation_maps_the_cli_schema`, `test_observation_rejects_invalid_fields`, `test_fraction_rejects_non_numbers`; `tests/test_failure_reasons.py`: `test_reset_time_accepts_only_bounded_numbers` |
| A reset makes a bot eligible again; rechecks back off; only success clears | `test_a_reset_time_ends_the_hold_and_backoff_covers_missing_resets`, `test_a_rejection_after_an_expired_reset_backs_off`, `test_a_rejection_keeps_an_active_reset_even_when_the_old_row_is_stale`, `test_a_reset_already_in_the_past_is_ignored`, `test_a_repeated_rejection_without_a_reset_keeps_the_earlier_reset`, `test_backoff_doubles_to_a_ceiling`, `test_rejections_count_strikes_and_success_clears_them`, `test_the_latest_hold_wins_and_prepaid_credit_holds_until_success` |
| Warned bots are skipped while another is eligible, with the all-in-warning tie-break | `test_choose_prefers_the_first_eligible_bot_in_order`, `test_phase1_skips_a_warned_bot_while_another_is_eligible`, `test_phase1_picks_the_lowest_utilization_when_all_are_warned` |
| Limited, offline and budget-spent bots are skipped or named in the stop notice | `test_phase1_skips_a_limited_bot_and_hands_to_the_next_eligible`, `test_phase1_stop_names_every_blocked_participant`, `test_phase1_stop_reports_offline_and_local_limits`, `test_local_budget_exhaustion_is_read_without_spending` |
| Provider signals feed the store | `test_claude_reply_returns_the_latest_observation_per_window`, `test_success_records_reply_usage_and_clears_limits`, `test_provider_limits_are_recorded_and_other_failures_are_not` |
| Flag off keeps fixed order | `test_flag_off_ignores_usage_and_keeps_fixed_order` |

The Claude samples are synthetic and follow the CLI 2.1.112 schema. Recorded samples are added with the real-provider probe in a later Phase 1 change.
