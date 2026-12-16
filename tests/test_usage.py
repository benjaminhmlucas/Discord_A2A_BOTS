import json
import sqlite3
import time
import unittest
from contextlib import closing
from unittest.mock import AsyncMock

import pytest
import test_bridge as fixtures
from test_bridge import Bridge, Client, Message, A, C

import bridge_runtime as runtime
from bridge_contracts import ProviderError, reset_time
from bridge_providers import claude_reply
from bridge_state import State
from bridge_usage import (
    Eligibility,
    Observation,
    Reply,
    Usage,
    backoff,
    choose,
    claude_observation,
    fraction,
    merge,
)

NOW = 1_800_000_000.0
THIRD = 103


def usage(tmp_path, ttl=600):
    return Usage(str(tmp_path / "usage.sqlite3"), ttl)


def rows(store):
    with closing(sqlite3.connect(store.path)) as db:
        return db.execute(
            "SELECT bot, window, status, utilization, resets_at, reason, source, strikes "
            "FROM provider_usage ORDER BY bot, window"
        ).fetchall()


@pytest.mark.parametrize(
    "fields",
    [
        ("hourly", "allowed"),
        ("five_hour", "denied"),
        ("five_hour", "warning", 1.5),
        ("five_hour", "warning", 1),
        ("five_hour", "warning", None, 2**40),
        ("five_hour", "warning", None, True),
        ("five_hour", "rejected"),
        ("five_hour", "rejected", None, None, "timeout"),
        ("five_hour", "allowed", None, None, "usage_limited"),
    ],
)
def test_observation_rejects_invalid_fields(fields):
    with pytest.raises(ValueError):
        Observation(*fields)


def test_observation_accepts_valid_fields():
    item = Observation("seven_day", "rejected", 0.5, 1_800_000_100, "usage_limited")
    assert (item.window, item.utilization, item.resets_at) == ("seven_day", 0.5, 1_800_000_100)
    assert Observation("per_minute", "rejected", reason="rate_limited").reason == "rate_limited"


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, 0.0), (1, 1.0), (0.42, 0.42), (-0.1, None), (1.01, None), (True, None)],
)
def test_fraction_accepts_only_finite_unit_numbers(value, expected):
    assert fraction(value) == expected


@pytest.mark.parametrize("value", [float("nan"), float("inf"), "0.5", None])
def test_fraction_rejects_non_numbers(value):
    assert fraction(value) is None


def test_claude_observation_maps_the_cli_schema():
    info = {
        "status": "allowed_warning",
        "rateLimitType": "seven_day",
        "utilization": 0.81,
        "resetsAt": 1_800_000_500,
    }
    assert claude_observation(info) == Observation("seven_day", "warning", 0.81, 1_800_000_500)
    assert claude_observation({"status": "rejected", "rateLimitType": "five_hour"}) == (
        Observation("five_hour", "rejected", reason="usage_limited")
    )
    assert claude_observation({"status": "allowed", "rateLimitType": "weekly"}) == (
        Observation("unknown", "allowed")
    )
    assert claude_observation({"status": "allowed", "utilization": 75, "resetsAt": "x"}) == (
        Observation("unknown", "allowed")
    )
    for info in (None, [], {}, {"status": 1}, {"status": "blocked"}):
        assert claude_observation(info) is None


def test_backoff_doubles_to_a_ceiling():
    assert [backoff("rate_limited", n) for n in (0, 1, 2, 5, 99)] == [60, 60, 120, 900, 900]
    assert [backoff("usage_limited", n) for n in (1, 2, 3, 5, 99)] == [
        900,
        1800,
        3600,
        14400,
        21600,
    ]


def test_reply_is_text_with_usage():
    item = Observation("five_hour", "allowed")
    reply = Reply("hello", (item,))
    assert reply == "hello" and reply.usage == (item,)
    assert Reply("x").usage == ()


def test_sparse_updates_merge_and_never_erase_a_known_value(tmp_path):
    store = usage(tmp_path)
    store.record(C, [Observation("five_hour", "warning", 0.8, 1_800_000_900)], "reply", NOW)
    store.record(C, [Observation("five_hour", "warning")], "reply", NOW + 10)
    assert rows(store) == [(C, "five_hour", "warning", 0.8, 1_800_000_900, None, "reply", 1)]
    store.record(C, [Observation("five_hour", "warning")], "reply", NOW + 1000)
    assert rows(store)[0][3:5] == (None, None)
    store.record(C, [Observation("five_hour", "allowed", 0.1)], "reply", NOW + 1001)
    store.record(C, [Observation("five_hour", "warning")], "reply", NOW + 1002)
    assert rows(store)[0][2:5] == ("warning", None, None)


def test_rejections_count_strikes_and_success_clears_them(tmp_path):
    store = usage(tmp_path)
    limit = Observation("per_minute", "rejected", reason="rate_limited")
    store.record(A, [limit], "failure", NOW)
    store.record(A, [limit], "failure", NOW + 1)
    store.record(A, [Observation("per_day", "warning", 0.5)], "reply", NOW + 2)
    assert [(row[1], row[7]) for row in rows(store)] == [("per_day", 1), ("per_minute", 2)]
    store.succeeded(
        A,
        [
            Observation("per_day", "allowed"),
            Observation("five_hour", "rejected", reason="usage_limited"),
        ],
        "reply",
        NOW + 3,
    )
    assert [(row[1], row[2]) for row in rows(store)] == [("per_day", "allowed")]


def test_eligibility_states(tmp_path):
    store = usage(tmp_path, ttl=600)
    assert store.eligibility(C, NOW) == Eligibility("unknown")
    store.record(C, [Observation("five_hour", "allowed")], "reply", NOW)
    assert store.eligibility(C, NOW + 600) == Eligibility("ok")
    assert store.eligibility(C, NOW + 601) == Eligibility("unknown")
    store.record(C, [Observation("seven_day", "warning")], "reply", NOW)
    assert store.eligibility(C, NOW) == Eligibility("warning")
    store.record(C, [Observation("five_hour", "warning", 0.6)], "reply", NOW)
    store.record(C, [Observation("seven_day_opus", "warning", 0.9)], "reply", NOW)
    assert store.eligibility(C, NOW) == Eligibility("warning", utilization=0.9)
    assert store.eligibility(C, NOW + 601) == Eligibility("unknown")
    assert store.eligibility(A, NOW).summary() == {
        "state": "unknown",
        "reason": None,
        "until": None,
        "utilization": None,
    }


def test_a_reset_time_ends_the_hold_and_backoff_covers_missing_resets(tmp_path):
    store = usage(tmp_path)
    store.record(
        C,
        [Observation("five_hour", "rejected", resets_at=int(NOW) + 300, reason="usage_limited")],
        "failure",
        NOW,
    )
    assert store.eligibility(C, NOW + 299) == Eligibility(
        "limited", "usage_limited", int(NOW) + 300
    )
    assert store.eligibility(C, NOW + 300) == Eligibility("unknown")
    minute = Observation("per_minute", "rejected", reason="rate_limited")
    store.record(A, [minute], "failure", NOW)
    assert store.eligibility(A, NOW + 59).until == int(NOW) + 60
    assert store.eligibility(A, NOW + 60).state == "unknown"
    store.record(A, [minute], "failure", NOW + 60)
    assert store.eligibility(A, NOW + 179) == Eligibility("limited", "rate_limited", int(NOW) + 180)


def test_the_latest_hold_wins_and_prepaid_credit_holds_until_success(tmp_path):
    store = usage(tmp_path)
    store.record(
        A,
        [
            Observation("per_minute", "rejected", resets_at=int(NOW) + 30, reason="rate_limited"),
            Observation("per_day", "rejected", resets_at=int(NOW) + 900, reason="usage_limited"),
        ],
        "failure",
        NOW,
    )
    assert store.eligibility(A, NOW) == Eligibility("limited", "usage_limited", int(NOW) + 900)
    store.record(
        A, [Observation("prepaid_credit", "rejected", reason="usage_limited")], "failure", NOW
    )
    assert store.eligibility(A, NOW + 10**6) == Eligibility("limited", "usage_limited", None)
    store.succeeded(A, (), "reply", NOW + 10**6)
    assert store.eligibility(A, NOW + 10**6) == Eligibility("unknown")


def test_choose_prefers_the_first_eligible_bot_in_order():
    states = {
        1: Eligibility("unknown"),
        2: Eligibility("limited", "usage_limited", 123),
        3: Eligibility("warning", utilization=0.9),
        4: Eligibility("warning", utilization=0.5),
        5: Eligibility("warning"),
        6: Eligibility("ok"),
        7: Eligibility("unknown"),
    }
    online = {2, 3, 4, 5, 6, 7}
    spent = {7}

    def pick(order):
        return choose(order, online.__contains__, states.__getitem__, spent.__contains__)

    assert pick([1, 2, 3, 6]) == (
        6,
        [(1, "bot_offline", None), (2, "usage_limited", 123), (3, "usage_warning", None)],
    )
    assert pick([3, 5, 4]) == (4, [(3, "usage_warning", None), (5, "usage_warning", None)])
    assert pick([5, 3]) == (3, [(5, "usage_warning", None)])
    assert pick([5]) == (5, [])
    assert pick([7, 2]) == (None, [(7, "admission_limited", None), (2, "usage_limited", 123)])
    assert pick([]) == (None, [])


def stream(*events):
    return "\n".join(json.dumps(event) for event in events)


def test_claude_reply_returns_the_latest_observation_per_window():
    stdout = stream(
        {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}},
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed_warning",
                "rateLimitType": "five_hour",
                "utilization": 0.7,
            },
        },
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed_warning",
                "rateLimitType": "five_hour",
                "utilization": 0.92,
            },
        },
        {"type": "rate_limit_event", "rate_limit_info": "bad"},
        {"type": "result", "subtype": "success", "is_error": False, "result": " done "},
    )
    reply = claude_reply(stdout, 0)
    assert reply == "done"
    assert reply.usage == (
        Observation("unknown", "allowed"),
        Observation("five_hour", "warning", 0.92),
    )
    plain = claude_reply(stream({"type": "result", "is_error": False, "result": "ok"}), 0)
    assert plain.usage == ()


def test_local_budget_exhaustion_is_read_without_spending(tmp_path):
    config = {
        "bot_requests_per_minute": 2,
        "bot_requests_per_day": 3,
        "user_requests_per_minute": 9,
    }
    state = State(tmp_path / "state.sqlite3", config)
    assert not state.exhausted(C)
    first = state.reserve_request(C, 1)
    assert not state.exhausted(C)
    state.reserve_request(C, 1)
    assert state.exhausted(C)
    with state.connect() as db:
        db.execute("UPDATE request_budget SET at=at-120")
    assert not state.exhausted(C)
    state.start_request(first)
    state.reserve_request(C, 1)
    assert state.exhausted(C)
    with state.connect() as db:
        db.execute("UPDATE provider_budget SET expires=0 WHERE started=0")
    assert not state.exhausted(C)
    with state.connect() as db:
        db.execute("UPDATE provider_budget SET at=at-90000 WHERE started=1")
    assert not state.exhausted(C)
    assert not state.exhausted(A)


class RuntimeUsage(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.Tests.setUp
    tearDown = fixtures.Tests.tearDown

    def enable(self, *bridges):
        for bridge in bridges or (self.c,):
            bridge.config["collaboration"] = {"phase1": True}

    def three(self):
        for bridge in (self.c, self.a):
            bridge.config["enabled_bots"] = [C, A, THIRD]
        self.t = Bridge(Client(THIRD), THIRD, self.provider, lambda _: None, self.root, self.memory)
        self.t.config["enabled_bots"] = [C, A, THIRD]
        self.t.write_health()

    async def discuss(self, bridge=None, identity=1):
        logs = []
        bridge = bridge or self.c
        bridge.log = logs.append
        await bridge.handle(Message(identity, f"<@{bridge.bot_id}> /discuss 3 topic", self.channel))
        return self.channel.sent[-1], logs

    def limit(self, bot, reason="usage_limited", window="five_hour", until=None):
        self.c.usage.record(
            bot, [Observation(window, "rejected", resets_at=until, reason=reason)], "failure"
        )

    async def test_flag_off_ignores_usage_and_keeps_fixed_order(self):
        self.three()
        self.limit(A)
        (result, opts), logs = await self.discuss()
        self.assertEqual([user.id for user in opts["allowed_mentions"].users], [A])
        self.assertFalse(any("skipped" in line for line in logs))

    async def test_phase1_skips_a_limited_bot_and_hands_to_the_next_eligible(self):
        self.three()
        self.enable()
        until = int(time.time()) + 3600
        self.limit(A, until=until)
        (result, opts), logs = await self.discuss()
        self.assertEqual([user.id for user in opts["allowed_mentions"].users], [THIRD])
        self.assertIn(
            f"Request 1 next participant {runtime.NAMES.get(A, A)} skipped: usage_limited", logs
        )

    async def test_phase1_skips_a_warned_bot_while_another_is_eligible(self):
        self.three()
        self.enable()
        self.c.usage.record(A, [Observation("five_hour", "warning", 0.95)], "reply")
        (result, opts), logs = await self.discuss()
        self.assertEqual([user.id for user in opts["allowed_mentions"].users], [THIRD])
        self.assertIn(
            f"Request 1 next participant {runtime.NAMES.get(A, A)} skipped: usage_warning", logs
        )

    async def test_phase1_picks_the_lowest_utilization_when_all_are_warned(self):
        self.three()
        self.enable()
        self.c.usage.record(A, [Observation("five_hour", "warning", 0.95)], "reply")
        self.c.usage.record(THIRD, [Observation("seven_day", "warning", 0.4)], "reply")
        (result, opts), _ = await self.discuss()
        self.assertEqual([user.id for user in opts["allowed_mentions"].users], [THIRD])

    async def test_phase1_stop_names_every_blocked_participant(self):
        self.three()
        self.enable()
        until = int(time.time()) + 600
        self.limit(A, until=until)
        self.limit(THIRD, reason="rate_limited", window="per_minute", until=until)
        (result, opts), logs = await self.discuss()
        names = runtime.NAMES
        self.assertTrue(
            result.content.endswith(
                f"_(Discussion stopped: {names.get(A, 'A participant')} reached its usage limit "
                f"(resets <t:{until}:R>); {names.get(THIRD, 'A participant')} is rate limited "
                f"(resets <t:{until}:R>).)_"
            )
        )
        self.assertFalse(opts["allowed_mentions"].users)

    async def test_phase1_stop_reports_offline_and_local_limits(self):
        self.three()
        self.enable()
        (self.root / "runtime_state" / f"health_{THIRD}.json").unlink()
        self.c.state.exhausted = lambda bot: bot == A
        (result, _), _ = await self.discuss()
        self.assertTrue(
            result.content.endswith(
                f"_(Discussion stopped: {runtime.NAMES.get(A, 'A participant')} reached its "
                f"local request limit; {runtime.NAMES.get(THIRD, 'A participant')} is offline.)_"
            )
        )

    def test_blocked_text_names_unknown_bots_and_omits_missing_reset_times(self):
        self.assertEqual(
            runtime.blocked_text([(999, "usage_limited", None), (998, "rate_limited", None)]),
            "A participant reached its usage limit; A participant is rate limited",
        )

    async def test_success_records_reply_usage_and_clears_limits(self):
        self.limit(C, reason="rate_limited", window="per_minute")
        warning = Observation("five_hour", "warning", 0.8)
        self.c.provider = AsyncMock(return_value=Reply("plain reply", (warning,)))
        await self.c.handle(Message(1, f"<@{C}> hello", self.channel))
        self.assertEqual(
            rows(self.c.usage), [(C, "five_hour", "warning", 0.8, None, None, "reply", 1)]
        )
        self.assertEqual(
            self.c.health["usage"],
            {"state": "warning", "reason": None, "until": None, "utilization": 0.8},
        )
        written = json.loads(
            (self.root / "runtime_state" / f"health_{C}.json").read_text(encoding="utf-8")
        )
        self.assertEqual(written["usage"]["state"], "warning")

    async def test_provider_limits_are_recorded_and_other_failures_are_not(self):
        reset = int(time.time()) + 900
        self.c.provider = AsyncMock(
            side_effect=ProviderError("GeminiHTTP429", "usage_limited", "per_day", reset)
        )
        await self.c.handle(Message(1, f"<@{C}> hello", self.channel))
        self.c.provider = AsyncMock(side_effect=ProviderError("GeminiHTTP429", "rate_limited"))
        await self.c.handle(Message(2, f"<@{C}> hello", self.channel))
        self.c.provider = AsyncMock(side_effect=ProviderError("ClaudeExit1"))
        await self.c.handle(Message(3, f"<@{C}> hello", self.channel))
        self.assertEqual(
            rows(self.c.usage),
            [
                (C, "per_day", "rejected", None, reset, "usage_limited", "failure", 1),
                (C, "unknown", "rejected", None, None, "rate_limited", "failure", 1),
            ],
        )
        self.assertEqual(self.c.health["usage"]["until"], reset)

    async def test_usage_ttl_comes_from_configuration(self):
        self.assertEqual(self.c.usage.ttl, 600)
        bridge = Bridge(
            Client(C),
            C,
            self.provider,
            lambda _: None,
            self.root,
            self.memory,
            config={**self.c.config, "collaboration": {"phase1": True, "usage_ttl_seconds": 60}},
        )
        self.assertEqual(bridge.usage.ttl, 60)
        self.assertEqual(bridge.usage.path, bridge.state.path)

    async def test_single_participant_has_no_next_participant(self):
        self.enable()
        self.c.config["enabled_bots"] = [C]
        self.assertEqual(self.c.next_participant(), (None, []))

    async def test_a_final_turn_does_not_look_for_a_next_participant(self):
        self.enable()
        (self.root / "runtime_state" / f"health_{A}.json").unlink()
        logs = []
        self.c.log = logs.append
        await self.c.handle(Message(1, f"<@{C}> /discuss 1 topic", self.channel))
        self.assertTrue(self.channel.sent[-1][0].content.endswith("_(Discussion complete.)_"))
        self.assertFalse(any("skipped" in line for line in logs))


def test_a_rejection_after_an_expired_reset_backs_off(tmp_path):
    store = usage(tmp_path)
    reset = int(NOW) + 60
    limit = Observation("per_minute", "rejected", resets_at=reset, reason="rate_limited")
    store.record(A, [limit], "failure", NOW)
    again = Observation("per_minute", "rejected", reason="rate_limited")
    store.record(A, [again], "failure", reset + 1)
    assert store.eligibility(A, reset + 2) == Eligibility("limited", "rate_limited", reset + 121)
    assert rows(store)[0][4] is None


def test_a_rejection_keeps_an_active_reset_even_when_the_old_row_is_stale(tmp_path):
    store = usage(tmp_path, ttl=600)
    midnight = int(NOW) + 5 * 3600
    daily = Observation("per_day", "rejected", resets_at=midnight, reason="usage_limited")
    store.record(A, [daily], "failure", NOW)
    again = Observation("per_day", "rejected", reason="usage_limited")
    store.record(A, [again], "failure", NOW + 1200)
    assert store.eligibility(A, NOW + 1201) == Eligibility("limited", "usage_limited", midnight)


def test_a_reset_already_in_the_past_is_ignored(tmp_path):
    store = usage(tmp_path)
    past = Observation("five_hour", "rejected", resets_at=int(NOW) - 5, reason="usage_limited")
    store.record(C, [past], "failure", NOW)
    assert store.eligibility(C, NOW + 1) == Eligibility("limited", "usage_limited", int(NOW) + 900)


def test_merge_keeps_known_fields_only_for_the_same_status():
    warning = Observation("five_hour", "warning", 0.95, 1_800_000_900)
    sparse = Observation("five_hour", "warning")
    assert merge(None, sparse) == sparse
    assert merge(warning, sparse) == warning
    newer = Observation("five_hour", "warning", 0.97, 1_800_001_000)
    assert merge(warning, newer) == newer
    allowed = Observation("five_hour", "allowed")
    assert merge(warning, allowed) == allowed


def test_sparse_claude_events_in_one_response_keep_the_known_utilization():
    stdout = stream(
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed_warning",
                "rateLimitType": "five_hour",
                "utilization": 0.95,
                "resetsAt": 1_800_000_900,
            },
        },
        {
            "type": "rate_limit_event",
            "rate_limit_info": {"status": "allowed_warning", "rateLimitType": "five_hour"},
        },
        {"type": "result", "is_error": False, "result": "ok"},
    )
    assert claude_reply(stdout, 0).usage == (
        Observation("five_hour", "warning", 0.95, 1_800_000_900),
    )


def test_a_repeated_rejection_without_a_reset_keeps_the_earlier_reset():
    stdout = stream(
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "rejected",
                "rateLimitType": "five_hour",
                "resetsAt": 1_800_000_900,
            },
        },
        {
            "type": "rate_limit_event",
            "rate_limit_info": {"status": "rejected", "rateLimitType": "five_hour"},
        },
    )
    with pytest.raises(ProviderError) as caught:
        claude_reply(stdout, 1)
    error = caught.value
    assert (error.reason, error.limit_type, error.resets_at) == (
        "usage_limited",
        "five_hour",
        1_800_000_900,
    )


def test_a_fractional_reset_below_one_second_never_discards_a_valid_reply():
    stdout = stream(
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed_warning",
                "rateLimitType": "five_hour",
                "utilization": 0.9,
                "resetsAt": 0.5,
            },
        },
        {"type": "result", "is_error": False, "result": "still here"},
    )
    reply = claude_reply(stdout, 0)
    assert reply == "still here"
    assert reply.usage == (Observation("five_hour", "warning", 0.9),)


def test_a_fractional_reset_below_one_second_on_a_rejection_is_dropped():
    stdout = stream(
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "rejected",
                "rateLimitType": "seven_day",
                "resetsAt": 0.5,
            },
        },
    )
    with pytest.raises(ProviderError) as caught:
        claude_reply(stdout, 1)
    assert (caught.value.limit_type, caught.value.resets_at) == ("seven_day", None)


@pytest.mark.parametrize("value", [10**400, -(10**400)])
def test_huge_integers_are_rejected_without_overflow(value):
    assert fraction(value) is None
    assert reset_time(value) is None


def test_malformed_usage_numbers_never_discard_a_valid_reply():
    stdout = stream(
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed_warning",
                "rateLimitType": "seven_day",
                "utilization": 10**400,
                "resetsAt": 10**400,
            },
        },
        {"type": "result", "is_error": False, "result": "still here"},
    )
    reply = claude_reply(stdout, 0)
    assert reply == "still here"
    assert reply.usage == (Observation("seven_day", "warning"),)
