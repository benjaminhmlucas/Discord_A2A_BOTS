import asyncio
import json
import time
import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import test_bridge as fixtures
from test_bridge import Channel, Message, A, C

import bridge_health
import bridge_providers as providers
import bridge_runtime as runtime
from bridge_contracts import ProviderError, reset_time
from bridge_http import CapabilityError
from bridge_settings import validate_runtime_config


def ts(*parts):
    return int(datetime(*parts, tzinfo=UTC).timestamp())


class Content:
    def __init__(self, body):
        self.body = body

    async def iter_chunked(self, size):
        for start in range(0, len(self.body), size):
            yield self.body[start : start + size]


class Response:
    def __init__(self, status=200, body=b"", result=None):
        self.status = status
        self.content = Content(body)
        self.result = result or {"candidates": [{"content": {"parts": [{"text": "visible"}]}}]}
        self.read = AsyncMock()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        return self.result


class Session:
    def __init__(self, replies):
        self.post = MagicMock(side_effect=replies)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def quota_body(*quota_ids, delay=None):
    details = [
        {
            "@type": providers.QUOTA_FAILURE,
            "violations": [{"quotaId": quota} for quota in quota_ids],
        }
    ]
    if delay is not None:
        details.append({"@type": providers.RETRY_INFO, "retryDelay": delay})
    return json.dumps({"error": {"code": 429, "details": details}}).encode()


def run_gemini(replies, now=1784116800.0):
    session = Session(replies)
    sleep = AsyncMock()
    with (
        patch.object(providers, "secret", return_value="synthetic-key"),
        patch.object(providers.aiohttp, "ClientSession", return_value=session),
        patch.object(providers.asyncio, "sleep", sleep),
        patch.object(providers.JITTER, "uniform", return_value=0.5),
        patch.object(providers.time, "time", return_value=now),
    ):
        try:
            return asyncio.run(providers.Gemini("synthetic-model")("fixture")), session, sleep
        except ProviderError as error:
            return error, session, sleep


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1784116800, 1784116800),
        (1784116800.9, 1784116800),
        (True, None),
        ("1784116800", None),
        (float("inf"), None),
        (float("nan"), None),
        (0, None),
        (0.5, None),
        (0.999, None),
        (1.5, 1),
        (-5, None),
        (2**37, None),
    ],
)
def test_reset_time_accepts_only_bounded_numbers(value, expected):
    assert reset_time(value) == expected


def test_provider_error_validates_reason_limit_and_reset():
    error = ProviderError("GeminiHTTP429", "usage_limited", "per_day", 1784185200)
    assert (error.code, error.reason, error.limit_type, error.resets_at) == (
        "GeminiHTTP429",
        "usage_limited",
        "per_day",
        1784185200,
    )
    assert ProviderError("ClaudeOutputInvalid").reason == "provider_error"
    for kwargs in (
        {"reason": "quota_low"},
        {"limit_type": "per_hour"},
    ):
        with pytest.raises(ValueError, match="Invalid provider failure reason"):
            ProviderError("GeminiHTTP429", **kwargs)
    for resets_at in (1784185200.0, True, 0, 2**37):
        with pytest.raises(ValueError, match="Invalid provider reset time"):
            ProviderError("GeminiHTTP429", "rate_limited", "unknown", resets_at)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (ts(2026, 7, 15, 12), ts(2026, 7, 16, 7)),
        (ts(2026, 1, 15, 12), ts(2026, 1, 16, 8)),
        (ts(2026, 7, 16, 6, 30), ts(2026, 7, 16, 7)),
        (ts(2026, 3, 8, 4), ts(2026, 3, 8, 8)),
        (ts(2026, 3, 8, 9, 30), ts(2026, 3, 9, 7)),
        (ts(2026, 11, 1, 8, 30), ts(2026, 11, 2, 8)),
    ],
)
def test_gemini_daily_reset_is_next_pacific_midnight(now, expected):
    assert providers.pacific_midnight(now) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b"not json", ("unknown", None)),
        (b"\xff\xfe", ("unknown", None)),
        (b"[]", ("unknown", None)),
        (b'{"error": []}', ("unknown", None)),
        (b'{"error": {}}', ("unknown", None)),
        (b'{"error": {"details": {}}}', ("unknown", None)),
        (b'{"error": {"details": ["text", 5]}}', ("unknown", None)),
        (quota_body("GenerateRequestsPerDayPerProjectPerModel-FreeTier"), ("per_day", None)),
        (quota_body("GenerateRequestsPerMinutePerProjectPerModel"), ("per_minute", None)),
        (quota_body("RequestsPerMinute", "RequestsPerDay"), ("per_day", None)),
        (quota_body("RequestsPerDay", "RequestsPerMinute"), ("per_day", None)),
        (quota_body("SpendPerTenMinutes"), ("unknown", None)),
        (quota_body("RequestsPerMinute", delay="39s"), ("per_minute", 39)),
        (quota_body(delay="1.5s"), ("unknown", 2)),
        (quota_body(delay="soon"), ("unknown", None)),
        (quota_body(delay=7), ("unknown", None)),
        (
            json.dumps(
                {
                    "error": {
                        "details": [
                            {"@type": providers.QUOTA_FAILURE, "violations": "RequestsPerDay"},
                            {"@type": providers.QUOTA_FAILURE, "violations": ["x", {"quotaId": 3}]},
                            {"@type": "type.googleapis.com/google.rpc.Help"},
                        ]
                    }
                }
            ).encode(),
            ("unknown", None),
        ),
    ],
)
def test_gemini_quota_parsing_is_structured_and_fails_to_unknown(body, expected):
    assert providers.gemini_quota(body) == expected


def test_oversized_gemini_error_body_is_discarded():
    body = b"x" * (providers.GEMINI_BODY_LIMIT + 1)
    assert asyncio.run(providers.bounded_body(Response(body=body))) == b""
    assert asyncio.run(providers.bounded_body(Response(body=b"short"))) == b"short"


def test_gemini_prepaid_credit_is_usage_limited_and_never_retried():
    error, session, sleep = run_gemini([Response(402), Response()])
    assert (error.code, error.reason, error.limit_type, error.resets_at) == (
        "GeminiHTTP402",
        "usage_limited",
        "prepaid_credit",
        None,
    )
    assert session.post.call_count == 1
    sleep.assert_not_awaited()


def test_gemini_daily_quota_is_usage_limited_until_pacific_midnight():
    body = quota_body("GenerateRequestsPerDayPerProjectPerModel-FreeTier", delay="20s")
    error, session, sleep = run_gemini([Response(429, body), Response()])
    assert (error.reason, error.limit_type, error.resets_at) == (
        "usage_limited",
        "per_day",
        ts(2026, 7, 16, 7),
    )
    assert session.post.call_count == 1
    sleep.assert_not_awaited()


def test_gemini_minute_quota_waits_at_least_the_retry_delay():
    body = quota_body("GenerateRequestsPerMinutePerProjectPerModel", delay="5s")
    reply, session, sleep = run_gemini([Response(429, body), Response()])
    assert reply == "visible"
    assert session.post.call_count == 2
    sleep.assert_awaited_once_with(5)


def test_gemini_unknown_quota_uses_jittered_backoff():
    reply, session, sleep = run_gemini([Response(429), Response(429), Response()])
    assert reply == "visible"
    assert [call.args[0] for call in sleep.await_args_list] == [1.5, 2.5]


def test_gemini_long_retry_delay_fails_rate_limited_without_waiting():
    body = quota_body("GenerateRequestsPerMinutePerProjectPerModel", delay="60s")
    error, session, sleep = run_gemini([Response(429, body)], now=1784116800.0)
    assert (error.reason, error.limit_type, error.resets_at) == (
        "rate_limited",
        "per_minute",
        1784116860,
    )
    assert session.post.call_count == 1
    sleep.assert_not_awaited()


def test_gemini_exhausted_unknown_quota_is_rate_limited_without_reset():
    error, session, _ = run_gemini([Response(429)] * 3)
    assert (error.code, error.reason, error.limit_type, error.resets_at) == (
        "GeminiHTTP429",
        "rate_limited",
        "unknown",
        None,
    )
    assert session.post.call_count == 3


def test_gemini_server_errors_stay_provider_errors():
    error, session, _ = run_gemini([Response(503)] * 3)
    assert (error.code, error.reason) == ("GeminiHTTP503", "provider_error")
    error, _, _ = run_gemini([Response(400)])
    assert (error.code, error.reason) == ("GeminiHTTP400", "provider_error")


def stream(*events, raw=()):
    lines = [json.dumps(event) for event in events] + list(raw)
    return "\n".join(lines).encode()


def limit_event(status="rejected", **info):
    return {
        "type": "rate_limit_event",
        "rate_limit_info": {"status": status, **info},
        "uuid": "synthetic",
        "session_id": "synthetic",
    }


def result_event(text="synthetic reply", is_error=False, **extra):
    return {"type": "result", "subtype": "success", "is_error": is_error, "result": text, **extra}


def claude_error(stdout, returncode=0):
    with pytest.raises(ProviderError) as caught:
        providers.claude_reply(stdout, returncode)
    error = caught.value
    return error.code, error.reason, error.limit_type, error.resets_at


def test_claude_stream_success_ignores_other_and_malformed_lines():
    stdout = stream(
        {"type": "system", "subtype": "init"},
        limit_event("allowed", rateLimitType="five_hour", utilization=0.2),
        result_event("  synthetic reply  "),
        raw=["not json", "[1, 2]", ""],
    )
    assert providers.claude_reply(stdout, 0) == "synthetic reply"


def test_claude_rejected_limit_with_failed_result_is_usage_limited():
    stdout = stream(
        limit_event(rateLimitType="seven_day", resetsAt=1784185200.0),
        result_event("limit text is never parsed", True, api_error_status=429),
    )
    assert claude_error(stdout, 1) == (
        "ClaudeBackendError",
        "usage_limited",
        "seven_day",
        1784185200,
    )


def test_claude_rejected_limit_without_result_is_usage_limited():
    stdout = stream(limit_event(rateLimitType=["bad"], resetsAt="soon"))
    assert claude_error(stdout, 0) == ("ClaudeBackendError", "usage_limited", "unknown", None)
    stdout = stream(limit_event(rateLimitType="weekly"))
    assert claude_error(stdout, 3)[1:3] == ("usage_limited", "unknown")


def test_claude_rejection_cleared_or_served_by_overage_still_replies():
    cleared = stream(limit_event(), limit_event("allowed"), result_event())
    assert providers.claude_reply(cleared, 0) == "synthetic reply"
    overage = stream(limit_event(isUsingOverage=True), result_event())
    assert providers.claude_reply(overage, 0) == "synthetic reply"
    malformed = stream({"type": "rate_limit_event", "rate_limit_info": "rejected"}, result_event())
    assert providers.claude_reply(malformed, 0) == "synthetic reply"


def test_claude_api_retry_events_do_not_end_the_attempt():
    stdout = stream(
        {"type": "system", "subtype": "api_retry", "error": "rate_limit", "error_status": 429},
        result_event(),
    )
    assert providers.claude_reply(stdout, 0) == "synthetic reply"


@pytest.mark.parametrize(
    ("stdout", "returncode", "expected"),
    [
        (stream(result_event()), 2, ("ClaudeExit2", "provider_error", None, None)),
        (stream({"type": "system"}), 0, ("ClaudeOutputInvalid", "provider_error", None, None)),
        (
            stream(result_event(is_error=True, api_error_status=429)),
            0,
            ("ClaudeBackendError", "rate_limited", "unknown", None),
        ),
        (
            stream(result_event(is_error=True, api_error_status=429)),
            1,
            ("ClaudeBackendError", "rate_limited", "unknown", None),
        ),
        (
            stream(result_event(is_error=False, api_error_status=429)),
            1,
            ("ClaudeExit1", "provider_error", None, None),
        ),
        (
            stream(result_event(is_error=True, api_error_status=500)),
            1,
            ("ClaudeExit1", "provider_error", None, None),
        ),
        (
            stream(result_event(is_error=True, api_error_status=500)),
            0,
            ("ClaudeBackendError", "provider_error", None, None),
        ),
        (stream(result_event("   ")), 0, ("EmptyClaudeResponse", "provider_error", None, None)),
        (stream(result_event(None)), 0, ("EmptyClaudeResponse", "provider_error", None, None)),
        (
            b"x" * (providers.CLAUDE_OUTPUT_LIMIT + 1),
            0,
            ("ClaudeOutputInvalid", "provider_error", None, None),
        ),
    ],
)
def test_claude_failures_map_to_reasons(stdout, returncode, expected):
    assert claude_error(stdout, returncode) == expected


def test_classify_separates_outcomes_by_type_and_stage():
    limited = ProviderError("GeminiHTTP429", "rate_limited", "per_minute", 1784116860)
    assert runtime.classify(limited, "provider") == (
        "GeminiHTTP429",
        "rate_limited",
        "per_minute",
        1784116860,
    )
    expired = runtime.ReservationExpired("Provider reservation expired")
    assert runtime.classify(expired, "provider")[:2] == ("ReservationExpired", "admission_limited")
    assert runtime.classify(CapabilityError("denied"), "prepare")[:2] == (
        "CapabilityError",
        "denied",
    )
    assert runtime.classify(TimeoutError(), "provider")[:2] == ("TimeoutError", "timeout")
    assert runtime.classify(RuntimeError(), "provider")[:2] == ("RuntimeError", "provider_error")
    assert runtime.classify(TimeoutError(), "prepare")[1] == "bridge_error"
    assert runtime.classify(RuntimeError(), "privacy")[1] == "privacy_refused"
    assert runtime.classify(RuntimeError(), "deliver")[1] == "delivery_unknown"


def test_failure_notices_name_the_reason_without_internals():
    assert runtime.failure_notice("CodexBot", "usage_limited", 1784185200) == (
        "Bridge: CodexBot reached its provider usage limit. It resets <t:1784185200:R>. "
        "Please try again later."
    )
    assert runtime.failure_notice("ClaudeBot", "usage_limited", None) == (
        "Bridge: ClaudeBot reached its provider usage limit. Please try again later."
    )
    assert runtime.failure_notice("AntigravityBot", "rate_limited", None) == (
        "Bridge: AntigravityBot is rate limited by its provider. Please try again shortly."
    )
    assert runtime.failure_notice("X", "timeout", None) == (
        "Bridge: request timed out; please try again."
    )
    assert runtime.failure_notice("X", "admission_limited", None) == (
        "Bridge: request limit reached; wait before trying again."
    )
    assert runtime.failure_notice("X", "provider_error", None) == (
        "Bridge: X could not complete the request (provider_error); "
        "details are recorded locally. Please try again."
    )


def test_collaboration_flag_defaults_off_and_rejects_other_shapes():
    config = json.loads(
        (fixtures.Path(fixtures.__file__).parent / "fixtures/bridge_config.json").read_text()
    )
    config.pop("collaboration", None)
    assert validate_runtime_config(config)["collaboration"] == {
        "phase1": False,
        "usage_ttl_seconds": 600,
        "delivery_window_seconds": 120,
    }
    for value in ({"phase1": 1}, {"phase1": True, "phase2": True}, [], {"enabled": True}):
        with pytest.raises(ValueError, match="collaboration must contain the Boolean phase1"):
            validate_runtime_config({**config, "collaboration": value})
    assert validate_runtime_config({**config, "collaboration": {"phase1": True}})[
        "collaboration"
    ] == {"phase1": True, "usage_ttl_seconds": 600, "delivery_window_seconds": 120}
    for window in (29, 301, True, 120.0, "120"):
        with pytest.raises(ValueError, match="delivery_window_seconds must be an integer"):
            validate_runtime_config(
                {**config, "collaboration": {"phase1": True, "delivery_window_seconds": window}}
            )
    for ttl in (59, 86401, True, 600.0, "600"):
        with pytest.raises(ValueError, match="usage_ttl_seconds must be an integer"):
            validate_runtime_config(
                {**config, "collaboration": {"phase1": True, "usage_ttl_seconds": ttl}}
            )
    original = {"phase1": False, "usage_ttl_seconds": 60, "delivery_window_seconds": 30}
    assert validate_runtime_config({**config, "collaboration": original})["collaboration"] == (
        original
    )
    assert (
        validate_runtime_config({**config, "collaboration": {"phase1": False}})["collaboration"][
            "usage_ttl_seconds"
        ]
        == 600
    )


def test_health_monitor_reports_reason_with_the_error(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge_health, "load_config", lambda root: {"enabled_bots": [C, A, 103]})
    state = tmp_path / "runtime_state"
    state.mkdir()
    base = {"timestamp": time.time(), "ready": True, "last_error": "GeminiHTTP429"}
    outcomes = {
        C: {"outcome": "usage_limited", "code": "GeminiHTTP429"},
        A: "usage_limited",
        103: {"outcome": 5},
    }
    for identity, outcome in outcomes.items():
        (state / f"health_{identity}.json").write_text(
            json.dumps({**base, "last_outcome": outcome})
        )
    failures = bridge_health.inspect(tmp_path)["failures"]
    assert f"bot {C} last request failed: GeminiHTTP429 (usage_limited)" in failures
    assert f"bot {A} last request failed: GeminiHTTP429" in failures
    assert "bot 103 last request failed: GeminiHTTP429" in failures


class RuntimeOutcomes(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.Tests.setUp
    tearDown = fixtures.Tests.tearDown

    def enable(self, *bridges):
        for bridge in bridges or (self.c,):
            bridge.config["collaboration"] = {"phase1": True}

    def outcome(self, bridge=None):
        return (bridge or self.c).health["last_outcome"]

    async def fail_with(self, error, phase1, identity=1):
        if phase1:
            self.enable()
        self.c.provider = AsyncMock(side_effect=error)
        logs = []
        self.c.log = logs.append
        await self.c.handle(Message(identity, f"<@{C}> hello", self.channel))
        return self.channel.sent[-1][0].content, logs

    async def test_usage_limit_notice_is_specific_only_with_phase1(self):
        error = ProviderError("ClaudeBackendError", "usage_limited", "five_hour", 1784185200)
        notice, logs = await self.fail_with(error, phase1=False)
        self.assertEqual(
            notice, "Bridge: request failed; details are recorded locally. Please try again."
        )
        self.assertIn("Request 1 failed: ClaudeBackendError (usage_limited)", logs)
        self.assertEqual(
            {k: v for k, v in self.outcome().items() if k != "at"},
            {
                "outcome": "usage_limited",
                "code": "ClaudeBackendError",
                "limit_type": "five_hour",
                "resets_at": 1784185200,
            },
        )
        self.assertEqual(self.c.health["last_error"], "ClaudeBackendError")
        self.channel = Channel()
        notice, _ = await self.fail_with(error, phase1=True, identity=2)
        self.assertEqual(notice, runtime.failure_notice("CodexBot", "usage_limited", 1784185200))

    async def test_timeout_notice_is_unchanged_and_reason_is_timeout(self):
        for identity, phase1 in ((1, False), (2, True)):
            self.channel = Channel()
            notice, logs = await self.fail_with(asyncio.TimeoutError(), phase1, identity)
            self.assertEqual(notice, "Bridge: request timed out; please try again.")
            self.assertEqual(self.outcome()["outcome"], "timeout")
            self.assertIn(f"Request {identity} failed: TimeoutError (timeout)", logs)

    async def test_reservation_expiry_is_an_admission_limit_not_a_provider_failure(self):
        self.c.state.start_request = MagicMock(return_value=False)
        self.c.provider = AsyncMock()
        await self.c.handle(Message(1, f"<@{C}> hello", self.channel))
        self.assertEqual(
            self.channel.sent[-1][0].content, "Bridge: request timed out; please try again."
        )
        self.assertEqual(self.outcome()["outcome"], "admission_limited")
        self.c.provider.assert_not_awaited()
        self.enable()
        self.channel = Channel()
        await self.c.handle(Message(2, f"<@{C}> hello", self.channel))
        self.assertEqual(
            self.channel.sent[-1][0].content,
            "Bridge: request limit reached; wait before trying again.",
        )

    async def test_privacy_and_delivery_failures_are_separate_outcomes(self):
        self.c.privacy.filter_many = MagicMock(side_effect=RuntimeError("Malformed private text"))
        await self.c.handle(Message(1, f"<@{C}> hello", self.channel))
        self.assertEqual(self.outcome()["outcome"], "privacy_refused")
        self.c.privacy.filter_many = MagicMock(side_effect=lambda *texts: texts)
        self.c.privacy.filter = MagicMock(side_effect=RuntimeError("Malformed private text"))
        await self.c.handle(Message(2, f"<@{C}> hello", self.channel))
        self.assertEqual(self.outcome()["outcome"], "privacy_refused")
        self.c.privacy.filter = MagicMock(side_effect=lambda text: text)
        self.c.capabilities.redact = MagicMock(side_effect=lambda text: text)
        original = self.c.send
        sends = []

        async def flaky_send(destination, text, reference=None, next_bot=None, **kwargs):
            sends.append(text)
            if len(sends) == 2:
                raise ConnectionError("synthetic")
            return await original(destination, text, reference, next_bot, **kwargs)

        self.c.send = flaky_send
        await self.c.handle(Message(3, f"<@{C}> hello", self.channel))
        self.assertEqual(self.outcome()["outcome"], "delivery_unknown")

    async def test_prepare_failures_are_bridge_errors(self):
        self.c.capture = AsyncMock(side_effect=OSError("synthetic"))
        await self.c.handle(Message(1, f"<@{C}> hello", self.channel))
        self.assertEqual(self.outcome()["outcome"], "bridge_error")

    async def test_rejections_record_outcomes_without_counting_failures(self):
        logs = []
        self.c.log = logs.append
        self.c.pending = self.c.config["queue_capacity"]
        await self.c.handle(Message(1, f"<@{C}> hello", self.channel))
        self.assertEqual(self.outcome()["outcome"], "admission_limited")
        self.assertIn("Request 1 rejected: admission_limited", logs)
        self.c.pending = 0
        self.c.state.reserve_request = MagicMock(return_value=None)
        await self.c.handle(Message(2, f"<@{C}> hello", self.channel))
        self.assertEqual(self.outcome()["outcome"], "admission_limited")
        self.c.capabilities.authorize = MagicMock(side_effect=CapabilityError("denied"))
        await self.c.handle(Message(3, f"<@{C}> /mcp nothing", self.channel))
        self.assertEqual(self.outcome()["outcome"], "denied")
        self.assertEqual(self.c.health["requests_failed"], 0)

    async def test_work_denial_records_denied(self):
        await self.a.handle(Message(1, f"<@{A}> /work do something", self.channel))
        self.assertEqual(self.outcome(self.a)["outcome"], "denied")

    async def test_success_and_invalid_control_outcomes(self):
        await self.c.handle(Message(1, f"<@{C}> hello", self.channel))
        self.assertEqual(self.outcome()["outcome"], "completed")
        self.c.provider = AsyncMock(return_value="plain text, not an envelope")
        await self.c.handle(Message(2, f"<@{C}> /discuss 3 topic", self.channel))
        self.assertEqual(self.outcome()["outcome"], "invalid_control")

    async def test_cancel_and_total_deadline_outcomes(self):
        started = asyncio.Event()

        async def slow(prompt, work=False):
            started.set()
            await asyncio.Event().wait()

        self.c.provider = slow
        self.c.config["total_request_seconds"] = 0.05
        await self.c.handle(Message(1, f"<@{C}> hello", self.channel))
        self.assertEqual(
            {k: v for k, v in self.outcome().items() if k in ("outcome", "code")},
            {"outcome": "timeout", "code": "TotalDeadline"},
        )
        self.c.config["total_request_seconds"] = 430
        started.clear()
        task = asyncio.create_task(self.c._handle(Message(2, f"<@{C}> hi", self.channel), 1e12))
        await asyncio.wait_for(started.wait(), 10)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.outcome()["outcome"], "cancelled")

    async def test_total_deadline_after_delivery_began_is_not_a_provider_timeout(self):
        original = self.c.send
        self.c.config["total_request_seconds"] = 1
        cases = (
            (1, False, "Bridge: total request deadline reached; please try again."),
            (
                2,
                True,
                "Bridge: total request deadline reached while posting the reply; "
                "check the channel before trying again.",
            ),
        )
        for identity, phase1, notice in cases:
            if phase1:
                self.enable()
            posted = asyncio.Event()

            async def stalled_send(destination, text, reference=None, next_bot=None, **kwargs):
                result = await original(destination, text, reference, next_bot, **kwargs)
                if text.startswith("A reply"):
                    posted.set()
                    await asyncio.Event().wait()
                return result

            self.c.send = stalled_send
            logs = []
            self.c.log = logs.append
            await self.c.handle(Message(identity, f"<@{C}> hello", self.channel))
            self.assertTrue(posted.is_set())
            self.assertEqual(
                (self.outcome()["code"], self.outcome()["outcome"]),
                ("TotalDeadline", "delivery_unknown"),
            )
            self.assertIn(f"Request {identity} exceeded total deadline (delivery_unknown)", logs)
            self.assertEqual(self.channel.sent[-1][0].content, notice)

    async def test_offline_next_participant_is_named_only_with_phase1(self):
        (self.root / "runtime_state" / f"health_{A}.json").unlink()
        logs = []
        self.c.log = logs.append
        await self.c.handle(Message(1, f"<@{C}> /discuss 3 topic", self.channel))
        self.assertTrue(
            self.channel.sent[-1][0].content.endswith(
                "_(Discussion stopped: next participant is unavailable.)_"
            )
        )
        self.assertIn(
            f"Request 1 next participant {runtime.NAMES.get(A, A)} skipped: bot_offline", logs
        )
        self.enable()
        await self.c.handle(Message(2, f"<@{C}> /discuss 3 topic", self.channel))
        name = runtime.NAMES.get(A, "the next participant")
        self.assertTrue(
            self.channel.sent[-1][0].content.endswith(f"_(Discussion stopped: {name} is offline.)_")
        )

    async def test_single_participant_roster_keeps_the_generic_stop(self):
        self.enable()
        self.c.config["enabled_bots"] = [C]
        logs = []
        self.c.log = logs.append
        await self.c.handle(Message(1, f"<@{C}> /discuss 3 topic", self.channel))
        self.assertTrue(
            self.channel.sent[-1][0].content.endswith(
                "_(Discussion stopped: next participant is unavailable.)_"
            )
        )
        self.assertFalse(any("bot_offline" in line for line in logs))

    async def test_phase1_flag_requires_a_true_boolean(self):
        self.assertFalse(self.c.phase1())
        self.c.config.pop("collaboration")
        self.assertFalse(self.c.phase1())
        self.c.config["collaboration"] = {"phase1": 1}
        self.assertFalse(self.c.phase1())
        self.enable()
        self.assertTrue(self.c.phase1())
