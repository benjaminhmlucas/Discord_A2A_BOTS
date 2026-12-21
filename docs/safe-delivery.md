# Safe Discord delivery

A bot's reply is posted at most once, and a discussion moves to the next participant only after Discord confirms the post that hands it over. This applies with `collaboration.phase1` on or off.

## Nonces

Every message a bot posts while handling a request carries a stable nonce, and discord.py sends it with `enforce_nonce`. Discord then returns the existing message, instead of posting a second copy, when the same author resends the same nonce within a few minutes.

A nonce is the first 25 hex characters of a SHA-256 hash of the bot ID and a key:

| Post | Key |
|---|---|
| Discussion reply chunk | chain ID, turn number and chunk index |
| Other reply chunk | request message ID and chunk index |
| Bridge notices for a request (queued, private request accepted, refused, command usage, queue full, request limit, private result delivered, failure, total deadline) | request message ID and the notice kind |
| "Discussion stopped: a reply could not be delivered" | chain ID |

The heartbeat's expiry notice is unchanged and still gets a random nonce from discord.py.

## Retrying a send

A send that times out, loses its connection or gets a Discord server error is sent again with the same nonce, up to three attempts, waiting 1 and then 2 seconds. A retry happens only while the whole send, including the next attempt's full `send_seconds`, still fits inside `collaboration.delivery_window_seconds` (default 120) from the first attempt. Discord describes its de-duplication window only as "the past few minutes", so the default stays well inside it.

Other errors, such as a permission refusal, are not retried. When retries run out, the outcome is `delivery_unknown`. A refusal on a retry also counts as `delivery_unknown`, because an earlier attempt that timed out may already have been posted.

## Recording intent

Before each reply chunk is sent, the bridge records the intent in the `deliveries` table of `runtime_state/discussions.sqlite3`: nonce, bot, channel, discussion chain and turn, the request message it replies to, whether it is the final chunk, and a SHA-256 digest of the chunk text. The table never stores message text. When Discord confirms, the row is marked `sent` with the message ID. If the confirmation arrives but cannot be written to the database, the row stays pending: the post is already in the channel, the next participant can still claim it, and the history check confirms it later. Rows older than a day are removed.

## Send first, then advance

A discussion turn now changes state in this order:

1. The bot prepares the handoff. The next participant and a fresh single-use token are stored as pending. The current turn stays held, so nothing can claim the old token.
2. The reply chunks are sent. The handoff marker is in the final chunk.
3. When Discord confirms the final chunk, the pending handoff becomes the live handoff in the same database transaction that marks the chunk `sent`. A final turn is marked complete the same way.

The next participant may see the post before the sender records the confirmation. Its claim accepts the pending token, but only from a message by the bot that holds the turn, in the right channel, for the right turn and target. The post itself is proof that Discord accepted it, so the claim also marks the sender's final chunk `sent` with that message ID. A later confirmation by the sender then changes nothing.

Failure handling depends on where delivery stopped:

| Where | Result |
|---|---|
| Before the final chunk is sent, including an unknown or refused earlier chunk | The discussion stops. No handoff marker was posted. |
| The final chunk is refused on its first attempt | The discussion stops. |
| The final chunk's outcome is unknown, including a refusal after an attempt timed out, or the request is cancelled while it is being sent | The discussion waits. Expiry leaves it alone while the final chunk is unresolved. |

A bot can only fail the discussion turn it is working on: the failure names the bot and the turn number, so a late failure cannot undo a turn the next participant has already claimed, or a later turn the same bot holds again. Each delivery record is also tied to the turn it was sent for: a confirmation or a "not found" result for an earlier turn never commits, completes or stops a later turn, even when the same bot holds the discussion again.

## Resolving an unknown delivery

The heartbeat, every 10 seconds, looks for this bot's unresolved deliveries older than the delivery window. That covers both a send whose retries ran out and a process that stopped before Discord confirmed, because the intent rows survive a restart. A delivery whose send is still in progress in this process is skipped until the send finishes, so a slow send is never declared missing.

For each delivery the check reads every message in the channel from 60 seconds before the intent to 60 seconds after the latest moment the send could have finished (the intent time plus the delivery window plus `send_seconds`). It reads the whole range, however busy the channel is, so a post is never declared missing because it fell past a fixed message count. A reading that cannot finish within `send_seconds` counts as a check that could not run. A message matches only if all of these hold:

- this bot posted it;
- it is not already recorded as the message of another delivery;
- if Discord returns a nonce on the message, it equals the delivery's nonce;
- for a reply in a channel, it replies to the same request message;
- its text has the same digest.

Discord does not document a nonce on fetched messages, so the check does not depend on one.

- **Found:** the row is marked `sent` with that message ID, and a final chunk's handoff is committed.
- **Not found:** the row is marked `missing`. If the chunk belongs to a discussion this bot still holds, final or not, the discussion stops and the bot posts "Discussion stopped: a reply could not be delivered." A missing reply outside a discussion is only recorded.
- **The check cannot run** (Discord unreachable): the check is retried after 15 seconds, doubling to at most 5 minutes, and resumes on its own when Discord answers.

A turn that was never confirmed is not resent after a restart, because the reply text is not stored. Recovering the turn with another participant is Phase 1 Step 5.

## Configuration

`collaboration.delivery_window_seconds` is an integer from 30 to 300, default 120. Keep it below Discord's de-duplication window, because a retry after that window could post a duplicate.

## Tests

| Criterion | Tests |
|---|---|
| Every post carries a stable nonce, and reply chunks are recorded before sending | `tests/test_delivery.py`: `test_every_reply_chunk_carries_a_stable_nonce_and_record`, `test_nonces_are_stable_short_and_distinct`, `test_delivery_records_commit_the_final_chunk_atomically` |
| A resend inside the window reuses the nonce and creates no duplicate | `test_a_resend_inside_the_window_reuses_the_nonce_without_a_duplicate`, `test_a_send_never_retries_past_the_window`, `test_a_refused_final_send_is_not_retried_and_stops_the_chain`, `test_a_refused_retry_after_a_timeout_leaves_the_handoff_claimable` |
| State advances only after Discord confirms, and the next participant can claim from the post | `test_state_advances_only_after_discord_confirms`, `test_the_next_bot_can_claim_before_the_sender_commits`, `test_a_prepared_handoff_is_claimable_only_from_the_posted_message`, `test_commit_publishes_the_handoff_and_completion`, `test_fail_only_touches_the_current_holder` |
| Crash windows: before dispatch, during multi-chunk publication, after remote acceptance and before the local receipt | `test_cancellation_before_the_final_send_stops_the_chain`, `test_an_unknown_middle_chunk_stops_the_chain_without_a_handoff`, `test_exhausted_retries_leave_the_final_handoff_waiting`, `test_cancellation_during_the_final_send_leaves_the_chain_waiting`, `test_expiry_waits_for_an_unresolved_final_delivery` |
| After the window, history is checked before anything else happens | `test_history_confirms_an_unresolved_final_delivery`, `test_a_missing_reply_outside_a_discussion_is_recorded_without_a_notice`, `test_history_without_the_post_stops_the_chain_with_a_notice`, `test_a_missing_post_in_an_uncached_channel_is_resolved_without_a_notice`, `test_undelivered_fails_only_the_chain_held_by_the_sender`, `test_unresolved_waits_for_the_window_and_backs_off` |
| An unreachable check waits, retries with backoff and resumes on its own | `test_an_unreachable_check_backs_off_and_resumes_on_its_own` |
| A late confirmation or "not found" result only affects the turn it was sent for | `test_a_late_confirmation_cannot_end_a_newer_turn`, `test_a_late_delivery_record_only_moves_the_turn_it_was_sent_for`, `test_claiming_from_the_post_records_the_senders_final_delivery`, `test_reply_records_keep_the_turn_and_request_they_answer`, `test_a_stale_failure_cannot_stop_a_newer_turn`, `test_a_refused_retry_cannot_stop_the_turn_that_followed` |
| A busy channel cannot make a delivered post look missing | `test_a_busy_channel_is_scanned_across_the_whole_delivery_window` |
| An identical or unrelated post cannot confirm a missing one | `test_an_identical_earlier_reply_does_not_confirm_a_missing_post`, `test_history_matches_must_answer_the_same_request_with_the_same_nonce` |
| A database error after Discord accepts the post keeps the delivery recoverable | `test_a_lost_receipt_after_discord_accepts_leaves_the_handoff_claimable` |
| The history check never runs against a send still in progress | `test_the_history_check_skips_a_send_still_in_flight` |
| Existing databases upgrade in place | `test_old_discussion_tables_gain_pending_columns_and_keep_rows`, `test_old_delivery_records_are_cleaned_up` |
