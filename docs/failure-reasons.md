# Failure reasons and request outcomes

Every request a bot accepts ends with one recorded outcome. Provider failures carry exactly one reason. The outcome is written to the bot's health file as `last_outcome`, appended to the request's log line, and, when `collaboration.phase1` is enabled, used for the Discord notice. With the flag off, Discord notices are the same as before.

## Provider failure reasons

| Reason | Meaning | Sources |
|---|---|---|
| `usage_limited` | Subscription window, daily quota or prepaid credit exhausted. | Claude `rate_limit_event` with status `rejected` on a failed attempt; Gemini 429 with a per-day `QuotaFailure`; Gemini 402. |
| `rate_limited` | Too many requests in a short window. | Claude result with `is_error` and `api_error_status` 429 and no rejection event, whatever the CLI exit code; Gemini 429 without a per-day quota. |
| `timeout` | No answer within the provider deadline. | Provider call exceeded `request_seconds`, or the total request deadline passed before the reply started posting. |
| `provider_error` | Crash, unexpected exit or unrecognized error. | Any other provider failure, including every Codex failure until Codex usage reading is added. |
| `bot_offline` | The next discussion participant is disconnected or its heartbeat is stale. | Bridge health files. Logged by the handing-off bot. |

A reason comes only from structured provider signals or bridge observations, never from reply text. Each failure also records a sanitized limit type (`five_hour`, `seven_day`, `seven_day_opus`, `seven_day_sonnet`, `overage`, `per_minute`, `per_day`, `prepaid_credit` or `unknown`) and a reset time in epoch seconds when the provider supplies one. Raw provider output, error bodies, paths and ports are never stored or posted.

## Other outcomes

| Outcome | Meaning |
|---|---|
| `completed` | The reply was delivered. |
| `invalid_control` | The reply was delivered, but its discussion control envelope was invalid, so the discussion stopped. |
| `admission_limited` | The local queue was full, the local request budget was exhausted, or a reservation expired. This is not provider exhaustion. |
| `denied` | Authorization or capability validation refused the request. |
| `privacy_refused` | The privacy filter could not process the context or the reply. |
| `delivery_unknown` | A failure or the total request deadline after the provider answered, while posting the result. Part of the reply may already be in the channel, so this is never treated as a retryable provider failure. Sends are first retried with the same nonce, and a discussion whose final post is unconfirmed waits for a channel history check ([safe delivery](safe-delivery.md)). |
| `bridge_error` | Any other failure while preparing the request. |
| `cancelled` | The request task was cancelled. |

Rejections before a request starts (`admission_limited`, `denied`) do not count as failed requests.

## Provider details

**Claude** runs with `--output-format stream-json --verbose`. The bridge reads the final `result` event for the reply and the last `rate_limit_event` for limits. `api_retry` events are retries inside the CLI and never end an attempt. A `rejected` status that the CLI recovers from, for example through overage, still returns the reply. Output larger than 4 MB is rejected without parsing.

**Gemini** reads at most 64 KB of a 429 body and parses the structured `QuotaFailure` and `RetryInfo` details. A per-day quota fails immediately with a reset at the next midnight in America/Los_Angeles, daylight saving included. Other 429s retry up to twice with jittered backoff, waiting at least the provider's `retryDelay`. A required wait longer than 30 seconds fails at once as `rate_limited`. HTTP 402 means prepaid credit is exhausted; it is never retried. Server errors keep their existing retries.

**Codex** failures stay `provider_error` for now.

## Configuration

`collaboration.phase1` must be a Boolean and defaults to off. With it on, failure notices name the bot and reason, for example "CodexBot reached its provider usage limit. It resets in 2 hours." (rendered by Discord from the reset time), a stopped discussion names each participant that could not take the next turn and why, and a total deadline reached while posting asks the user to check the channel before trying again. Usage limits also feed handoff eligibility; see [usage-eligibility.md](usage-eligibility.md).

## Tests

| Criterion | Tests |
|---|---|
| Each reason and outcome is produced deliberately and shown in the notice, health file and log | `tests/test_failure_reasons.py`: `RuntimeOutcomes`, `test_classify_separates_outcomes_by_type_and_stage`, `test_failure_notices_name_the_reason_without_internals`, `test_health_monitor_reports_reason_with_the_error` |
| Local admission limits and denials never count as provider failures | `test_rejections_record_outcomes_without_counting_failures`, `test_reservation_expiry_is_an_admission_limit_not_a_provider_failure`, `test_work_denial_records_denied` |
| Retry events never end an attempt; a successful retry posts no failure | `test_claude_api_retry_events_do_not_end_the_attempt`, `test_claude_rejection_cleared_or_served_by_overage_still_replies`, `test_gemini_minute_quota_waits_at_least_the_retry_delay`, `test_gemini_unknown_quota_uses_jittered_backoff` |
| Gemini per-minute, per-day, missing `QuotaFailure` and 402 | `test_gemini_quota_parsing_is_structured_and_fails_to_unknown`, `test_gemini_daily_quota_is_usage_limited_until_pacific_midnight`, `test_gemini_daily_reset_is_next_pacific_midnight`, `test_gemini_prepaid_credit_is_usage_limited_and_never_retried`, `test_gemini_long_retry_delay_fails_rate_limited_without_waiting`, `test_gemini_exhausted_unknown_quota_is_rate_limited_without_reset` |
| Claude stream-json limits, malformed and oversized output | `test_claude_rejected_limit_with_failed_result_is_usage_limited`, `test_claude_rejected_limit_without_result_is_usage_limited`, `test_claude_failures_map_to_reasons` (including a structured 429 with a nonzero exit), `test_claude_stream_success_ignores_other_and_malformed_lines` |
| No raw provider data or unbounded values reach health or logs | `test_reset_time_accepts_only_bounded_numbers`, `test_provider_error_validates_reason_limit_and_reset`, `test_oversized_gemini_error_body_is_discarded` |
| A deadline during delivery is not a provider timeout | `test_total_deadline_after_delivery_began_is_not_a_provider_timeout` |
| Flag off keeps existing notices | `test_usage_limit_notice_is_specific_only_with_phase1`, `test_timeout_notice_is_unchanged_and_reason_is_timeout`, `test_offline_next_participant_is_named_only_with_phase1`, `test_collaboration_flag_defaults_off_and_rejects_other_shapes` |

All Claude and Gemini limit samples in these tests are synthetic. They follow the event schema shipped in Claude Code CLI 2.1.112 and the standard `google.rpc` error details that Gemini returns. Recorded samples from real provider output are added with the real-provider probe in a later Phase 1 change.
