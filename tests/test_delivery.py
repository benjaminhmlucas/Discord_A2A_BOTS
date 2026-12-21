import asyncio
import json
import sqlite3
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import test_bridge as fixtures
from test_bridge import Author, Channel, Message, A, C

from bridge_runtime import digest, nonce_for
from bridge_state import MARKER, State


def config():
    return json.loads((Path(__file__).parent / "fixtures/bridge_config.json").read_text())


def rows(path, sql, *args):
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(sql, args)]


def execute(path, sql, *args):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(sql, args)


class Discord(Channel):
    def __init__(self, failures=(), identity=301):
        super().__init__(identity)
        self.failures, self.calls, self.by_nonce, self.windows = list(failures), [], {}, []

    async def send(self, text, **kwargs):
        nonce = kwargs.get("nonce")
        self.calls.append((text, nonce))
        if nonce in self.by_nonce:
            return self.by_nonce[nonce]
        failure = self.failures.pop(0) if self.failures else None
        if isinstance(failure, tuple):
            self.by_nonce[nonce] = await super().send(text, **kwargs)
            raise failure[1]
        if failure is not None:
            raise failure
        result = await super().send(text, **kwargs)
        result.reference = kwargs.get("reference")
        if nonce is not None:
            self.by_nonce[nonce] = result
        return result

    async def history(self, limit, before=None, after=None):
        self.windows.append((limit, before, after))
        for message in sorted(self.messages, key=lambda m: m.id)[:limit]:
            yield message


def test_old_discussion_tables_gain_pending_columns_and_keep_rows(tmp_path):
    path = tmp_path / "state.sqlite3"
    execute(
        path,
        "CREATE TABLE discussions(id TEXT PRIMARY KEY, channel INTEGER, origin INTEGER, "
        "remaining INTEGER, target INTEGER, sender INTEGER, token TEXT, busy INTEGER, "
        "expires REAL, status TEXT)",
    )
    execute(
        path,
        "INSERT INTO discussions VALUES ('a' || hex(randomblob(15)),301,1,3,?,0,'',1,?,'active')",
        C,
        time.time() + 600,
    )
    database = State(path, config())
    State(path, config())
    columns = {row["name"] for row in rows(path, "PRAGMA table_info(discussions)")}
    assert {"pending_token", "pending_target", "pending_remaining"} <= columns
    [row] = rows(path, "SELECT * FROM discussions")
    assert (row["remaining"], row["pending_token"], row["pending_target"]) == (3, "", None)
    assert database.prepare(row["id"], C, A).endswith(":2]`")


def test_a_prepared_handoff_is_claimable_only_from_the_posted_message(tmp_path):
    database = State(tmp_path / "state.sqlite3", config())
    channel = Channel()
    sid, _ = database.start(Message(1, "topic", channel), C, 3)
    marker = database.prepare(sid, C, A)
    assert database.claim(Message(2, marker, channel, Author(A, True)), A) is None
    posted = Message(3, f"<@{A}> {marker}", channel, Author(C, True))
    assert database.claim(posted, A) == (sid, 2)
    assert database.claim(posted, A) is None
    assert database.commit(sid, C, 3) is False
    [row] = rows(database.path, "SELECT * FROM discussions")
    assert (row["target"], row["sender"], row["busy"], row["remaining"]) == (A, C, 1, 2)
    assert (row["token"], row["pending_token"], row["pending_target"]) == ("", "", None)


def test_commit_publishes_the_handoff_and_completion(tmp_path):
    database = State(tmp_path / "state.sqlite3", config())
    channel = Channel()
    sid, _ = database.start(Message(1, "topic", channel), C, 2)
    marker = database.prepare(sid, C, A)
    assert database.commit(sid, C, 2) is True
    assert database.claim(Message(2, marker, channel, Author(C, True)), A) == (sid, 1)
    assert database.prepare(sid, A, C) is None
    assert database.commit(sid, A, 1) is True
    assert database.commit(sid, A, 1) is False
    [row] = rows(database.path, "SELECT status, busy FROM discussions")
    assert row == {"status": "complete", "busy": 0}


def test_fail_only_touches_the_current_holder(tmp_path):
    database = State(tmp_path / "state.sqlite3", config())
    sid, _ = database.start(Message(1, "topic", Channel()), C, 3)
    database.fail(sid, A, 3)
    assert rows(database.path, "SELECT status FROM discussions") == [{"status": "active"}]
    database.fail(sid, C, 3)
    assert rows(database.path, "SELECT status FROM discussions") == [{"status": "failed"}]


def test_delivery_records_commit_the_final_chunk_atomically(tmp_path):
    database = State(tmp_path / "state.sqlite3", config())
    sid, _ = database.start(Message(1, "topic", Channel()), C, 3)
    database.prepare(sid, C, A)
    database.intend("first", C, 301, sid, 3, None, "one", False)
    database.intend("last", C, 301, sid, 3, None, "two", True)
    database.intend("last", C, 301, sid, 3, None, "changed", True)
    assert database.delivered("first", 11) is False
    [row] = rows(database.path, "SELECT busy, token FROM discussions")
    assert row == {"busy": 1, "token": ""}
    assert database.delivered("last", 12) is True
    assert database.delivered("absent", 13) is False
    [row] = rows(database.path, "SELECT busy, target, token, pending_token FROM discussions")
    assert (row["busy"], row["target"], row["pending_token"]) == (0, A, "")
    assert len(row["token"]) == 32
    assert rows(database.path, "SELECT nonce, status, message, digest FROM deliveries") == [
        {"nonce": "first", "status": "sent", "message": 11, "digest": "one"},
        {"nonce": "last", "status": "sent", "message": 12, "digest": "two"},
    ]


def test_undelivered_fails_only_the_chain_held_by_the_sender(tmp_path):
    database = State(tmp_path / "state.sqlite3", config())
    sid, _ = database.start(Message(1, "topic", Channel()), C, 3)
    database.prepare(sid, C, A)
    database.intend("last", C, 301, sid, 3, None, "two", True)
    database.intend("solo", C, 301, None, None, None, "three", True)
    assert database.undelivered("solo") is False
    assert rows(database.path, "SELECT status FROM discussions") == [{"status": "active"}]
    assert database.undelivered("last") is True
    assert database.undelivered("last") is False
    assert database.undelivered("absent") is False
    assert rows(database.path, "SELECT status FROM discussions") == [{"status": "failed"}]
    assert rows(database.path, "SELECT status FROM deliveries ORDER BY nonce") == [
        {"status": "missing"},
        {"status": "missing"},
    ]


def test_unresolved_waits_for_the_window_and_backs_off(tmp_path):
    database = State(tmp_path / "state.sqlite3", config())
    database.intend("last", C, 301, None, None, None, "two", True)
    assert database.unresolved(C, 120) == []
    execute(database.path, "UPDATE deliveries SET at=?", time.time() - 200)
    assert [row["nonce"] for row in database.unresolved(C, 120)] == ["last"]
    assert database.unresolved(A, 120) == []
    database.postpone("last", 60)
    assert database.unresolved(C, 120) == []
    assert rows(database.path, "SELECT checks FROM deliveries") == [{"checks": 1}]


def test_expiry_waits_for_an_unresolved_final_delivery(tmp_path):
    database = State(tmp_path / "state.sqlite3", config())
    held, _ = database.start(Message(1, "topic", Channel()), C, 3)
    plain, _ = database.start(Message(2, "topic", Channel()), C, 3)
    database.prepare(held, C, A)
    database.intend("last", C, 301, held, 3, None, "two", True)
    execute(database.path, "UPDATE discussions SET expires=?", time.time() - 1)
    assert [row["id"] for row in database.expired()] == [plain]
    execute(database.path, "UPDATE deliveries SET status='sent'")
    assert [row["id"] for row in database.expired()] == [held]


def test_old_delivery_records_are_cleaned_up(tmp_path):
    database = State(tmp_path / "state.sqlite3", config())
    database.intend("old", C, 301, None, None, None, "one", True)
    execute(database.path, "UPDATE deliveries SET at=?", time.time() - 90000)
    database.seen(C, 5)
    assert rows(database.path, "SELECT * FROM deliveries") == []


def test_nonces_are_stable_short_and_distinct():
    assert nonce_for(C, "1:reply:0") == nonce_for(C, "1:reply:0")
    assert len(nonce_for(C, "1:reply:0")) == 25
    assert (
        len({nonce_for(C, "1:reply:0"), nonce_for(C, "1:reply:1"), nonce_for(A, "1:reply:0")}) == 3
    )
    assert digest("  text \n") == digest("text")
    assert digest(None) == digest("")


def test_a_late_delivery_record_only_moves_the_turn_it_was_sent_for(tmp_path):
    database = State(tmp_path / "state.sqlite3", config())
    channel = Channel()
    sid, _ = database.start(Message(1, "topic", channel), C, 3)
    database.intend("old", C, 301, sid, 5, None, "one", True)
    database.intend("lost", C, 301, sid, 4, None, "two", True)
    assert database.delivered("old", 11) is False
    assert database.undelivered("lost") is False
    row = rows(database.path, "SELECT status, busy, remaining FROM discussions")
    assert row == [{"status": "active", "busy": 1, "remaining": 3}]


def test_claiming_from_the_post_records_the_senders_final_delivery(tmp_path):
    database = State(tmp_path / "state.sqlite3", config())
    channel = Channel()
    sid, _ = database.start(Message(1, "topic", channel), C, 3)
    marker = database.prepare(sid, C, A)
    database.intend("middle", C, 301, sid, 3, None, "one", False)
    database.intend("last", C, 301, sid, 3, None, "two", True)
    database.intend("other", C, 301, "other-chain", 3, None, "three", True)
    posted = Message(7, f"<@{A}> {marker}", channel, Author(C, True))
    assert database.claim(posted, A) == (sid, 2)
    assert rows(database.path, "SELECT nonce, status, message FROM deliveries ORDER BY nonce") == [
        {"nonce": "last", "status": "sent", "message": 7},
        {"nonce": "middle", "status": "pending", "message": None},
        {"nonce": "other", "status": "pending", "message": None},
    ]
    assert database.recorded(C, 301) == {7}
    assert database.recorded(C, 302) == set()


def test_a_stale_failure_cannot_stop_a_newer_turn(tmp_path):
    database = State(tmp_path / "state.sqlite3", config())
    channel = Channel()
    sid, _ = database.start(Message(1, "topic", channel), C, 3)
    forward = database.prepare(sid, C, A)
    assert database.commit(sid, C, 3) is True
    assert database.claim(Message(2, forward, channel, Author(C, True)), A) == (sid, 2)
    back = database.prepare(sid, A, C)
    assert database.commit(sid, A, 2) is True
    assert database.claim(Message(3, back, channel, Author(A, True)), C) == (sid, 1)
    database.fail(sid, C, 3)
    assert rows(database.path, "SELECT status FROM discussions") == [{"status": "active"}]
    database.fail(sid, C, 1)
    assert rows(database.path, "SELECT status FROM discussions") == [{"status": "failed"}]


class Delivery(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.Tests.setUp
    tearDown = fixtures.Tests.tearDown

    def enable(self):
        self.c.config["collaboration"] = {"phase1": True}

    def discussion(self):
        [row] = rows(self.c.state.path, "SELECT * FROM discussions")
        return row

    def deliveries(self):
        return rows(self.c.state.path, "SELECT * FROM deliveries ORDER BY at, nonce")

    async def test_every_reply_chunk_carries_a_stable_nonce_and_record(self):
        await self.c.handle(Message(1, f"<@{C}> hello", self.channel))
        nonces = [kwargs["nonce"] for _, kwargs in self.channel.sent]
        self.assertEqual(nonces, [nonce_for(C, "1:queued"), nonce_for(C, "1:reply:0")])
        [record] = self.deliveries()
        reply = self.channel.sent[-1][0]
        self.assertEqual(
            (record["nonce"], record["status"], record["message"], record["chain"]),
            (nonce_for(C, "1:reply:0"), "sent", reply.id, None),
        )
        self.assertEqual(record["digest"], digest(reply.content))

    async def test_a_resend_inside_the_window_reuses_the_nonce_without_a_duplicate(self):
        channel = Discord([None, ("accepted", asyncio.TimeoutError())])
        logs = []
        self.c.log = logs.append
        await self.c.handle(Message(1, f"<@{C}> hello", channel))
        attempts = [nonce for text, nonce in channel.calls if text.startswith("A reply")]
        self.assertEqual(attempts, [nonce_for(C, "1:reply:0")] * 2)
        posted = [m for m, _ in channel.sent if m.content.startswith("A reply")]
        self.assertEqual(len(posted), 1)
        self.assertIn("Send retry 1 with the same nonce after TimeoutError", logs)
        self.assertEqual(self.c.health["last_outcome"]["outcome"], "completed")
        self.assertEqual(self.deliveries()[0]["message"], posted[0].id)

    async def test_exhausted_retries_leave_the_final_handoff_waiting(self):
        self.enable()
        channel = Discord([None] + [asyncio.TimeoutError()] * 3)
        await self.c.handle(Message(1, f"<@{C}> /discuss 3 topic", channel))
        row = self.discussion()
        self.assertEqual((row["status"], row["busy"], row["target"]), ("active", 1, C))
        self.assertEqual(len(row["pending_token"]), 32)
        [record] = self.deliveries()
        self.assertEqual((record["final"], record["status"]), (1, "pending"))
        self.assertEqual(self.c.health["last_outcome"]["outcome"], "delivery_unknown")
        self.assertEqual(
            channel.sent[-1][0].content,
            "Bridge: CodexBot could not confirm its reply was posted; "
            "check the channel before trying again.",
        )
        execute(self.c.state.path, "UPDATE discussions SET expires=?", time.time() - 1)
        self.assertEqual(self.c.state.expired(), [])

    async def test_a_send_never_retries_past_the_window(self):
        self.c.config["send_seconds"] = 40
        self.c.config["collaboration"] = {"phase1": False, "delivery_window_seconds": 30}
        channel = Discord([None, asyncio.TimeoutError()])
        await self.c.handle(Message(1, f"<@{C}> hello", channel))
        attempts = [text for text, _ in channel.calls if text.startswith("A reply")]
        self.assertEqual(len(attempts), 1)
        self.assertEqual(
            channel.sent[-1][0].content, "Bridge: request timed out; please try again."
        )

    async def test_a_refused_final_send_is_not_retried_and_stops_the_chain(self):
        refused = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "denied")
        channel = Discord([None, refused])
        await self.c.handle(Message(1, f"<@{C}> /discuss 3 topic", channel))
        attempts = [text for text, _ in channel.calls if MARKER.search(text)]
        self.assertEqual(len(attempts), 1)
        self.assertEqual(self.discussion()["status"], "failed")

    async def test_state_advances_only_after_discord_confirms(self):
        snapshots = []
        test = self

        class Watching(Channel):
            async def send(self, text, **kwargs):
                if MARKER.search(text):
                    snapshots.append(test.discussion())
                return await super().send(text, **kwargs)

        channel = Watching()
        await self.c.handle(Message(1, f"<@{C}> /discuss 3 topic", channel))
        [during] = snapshots
        token = MARKER.search(channel.sent[-1][0].content).group(2)
        self.assertEqual((during["busy"], during["token"], during["pending_token"]), (1, "", token))
        after = self.discussion()
        self.assertEqual((after["busy"], after["token"], after["pending_token"]), (0, token, ""))
        self.assertEqual((after["target"], after["sender"], after["remaining"]), (A, C, 2))

    async def test_the_next_bot_can_claim_before_the_sender_commits(self):
        test = self

        class Racing(Channel):
            async def send(self, text, **kwargs):
                result = await super().send(text, **kwargs)
                if MARKER.search(text):
                    test.claimed = test.a.state.claim(result, A)
                return result

        await self.c.handle(Message(1, f"<@{C}> /discuss 3 topic", Racing()))
        row = self.discussion()
        self.assertEqual(self.claimed, (row["id"], 2))
        self.assertEqual((row["target"], row["busy"], row["status"]), (A, 1, "active"))

    async def test_an_unknown_middle_chunk_stops_the_chain_without_a_handoff(self):
        async def long(prompt, work=False):
            return json.dumps({"decision": "continue", "reply": "x" * 4000})

        self.c.provider = long
        channel = Discord([None, None] + [asyncio.TimeoutError()] * 3)
        await self.c.handle(Message(1, f"<@{C}> /discuss 3 topic", channel))
        self.assertEqual(self.discussion()["status"], "failed")
        self.assertFalse(any(MARKER.search(m.content) for m, _ in channel.sent))
        self.assertEqual(
            [(r["final"], r["status"]) for r in self.deliveries()], [(0, "sent"), (0, "pending")]
        )

    async def test_cancellation_before_the_final_send_stops_the_chain(self):
        async def stalled(prompt, work=False):
            await asyncio.Event().wait()

        self.c.provider = stalled
        self.c.config["total_request_seconds"] = 1
        await self.c.handle(Message(1, f"<@{C}> /discuss 3 topic", self.channel))
        self.assertEqual(self.discussion()["status"], "failed")

    async def test_cancellation_during_the_final_send_leaves_the_chain_waiting(self):
        class Stalled(Channel):
            async def send(self, text, **kwargs):
                if MARKER.search(text):
                    await asyncio.Event().wait()
                return await super().send(text, **kwargs)

        self.c.config["total_request_seconds"] = 1
        await self.c.handle(Message(1, f"<@{C}> /discuss 3 topic", Stalled()))
        row = self.discussion()
        self.assertEqual((row["status"], row["busy"]), ("active", 1))
        self.assertEqual([r["status"] for r in self.deliveries()], ["pending"])

    def waiting(self, text, origin=1):
        self.channel = Discord()
        sid, _ = self.c.state.start(Message(origin, "topic", self.channel), C, 3)
        self.c.state.prepare(sid, C, A)
        nonce = nonce_for(C, f"{sid}:3:0")
        self.c.state.intend(nonce, C, self.channel.id, sid, 3, None, digest(text), True)
        execute(self.c.state.path, "UPDATE deliveries SET at=?", time.time() - 200)
        return sid, nonce

    async def test_history_confirms_an_unresolved_final_delivery(self):
        sid, nonce = self.waiting("turn text")
        Message(50, "turn text", self.channel, Author(A, True))
        posted = Message(51, " turn text\n", self.channel, Author(C, True))
        self.c.client.get_channel = lambda identity: self.channel
        logs = []
        self.c.log = logs.append
        await self.c.resolve_deliveries()
        [record] = self.deliveries()
        self.assertEqual((record["status"], record["message"]), ("sent", posted.id))
        row = self.discussion()
        self.assertEqual((row["busy"], row["target"], row["pending_token"]), (0, A, ""))
        self.assertIn(f"Delivery confirmed from channel history as message {posted.id}", logs)

    async def test_history_without_the_post_stops_the_chain_with_a_notice(self):
        sid, nonce = self.waiting("turn text")
        self.c.client.get_channel = lambda identity: self.channel
        await self.c.resolve_deliveries()
        self.assertEqual(self.discussion()["status"], "failed")
        self.assertEqual(self.deliveries()[0]["status"], "missing")
        notice, kwargs = self.channel.sent[-1]
        self.assertTrue(notice.content.startswith("Discussion stopped: a reply could not be"))
        self.assertEqual(kwargs["nonce"], nonce_for(C, f"{sid}:undelivered"))

    async def test_a_missing_post_in_an_uncached_channel_is_resolved_without_a_notice(self):
        self.waiting("turn text")
        self.c.client.get_channel = lambda identity: None
        self.c.client.fetch_channel = AsyncMock(return_value=self.channel)
        await self.c.resolve_deliveries()
        self.assertEqual(self.discussion()["status"], "failed")
        self.assertEqual(self.channel.sent, [])

    async def test_a_missing_reply_outside_a_discussion_is_recorded_without_a_notice(self):
        self.channel = Discord()
        self.c.state.intend("solo", C, self.channel.id, None, None, None, digest("reply"), True)
        execute(self.c.state.path, "UPDATE deliveries SET at=?", time.time() - 200)
        self.c.client.get_channel = lambda identity: self.channel
        await self.c.resolve_deliveries()
        self.assertEqual(self.deliveries()[0]["status"], "missing")
        self.assertEqual(self.channel.sent, [])

    async def test_an_unreachable_check_backs_off_and_resumes_on_its_own(self):
        sid, nonce = self.waiting("turn text")
        Message(51, "turn text", self.channel, Author(C, True))
        unreachable = AsyncMock(
            side_effect=discord.DiscordServerError(
                SimpleNamespace(status=503, reason="Unavailable"), "down"
            )
        )
        self.c.client.get_channel = lambda identity: None
        self.c.client.fetch_channel = unreachable
        logs = []
        self.c.log = logs.append
        await self.c.resolve_deliveries()
        self.assertIn("Delivery check failed: DiscordServerError; retrying in 15 seconds", logs)
        self.assertEqual(self.deliveries()[0]["checks"], 1)
        self.assertEqual(self.discussion()["status"], "active")
        await self.c.resolve_deliveries()
        self.assertEqual(unreachable.await_count, 1)
        execute(self.c.state.path, "UPDATE deliveries SET next_check=0")
        await self.c.resolve_deliveries()
        self.assertIn("retrying in 30 seconds", logs[-1])
        self.c.client.fetch_channel = AsyncMock(return_value=self.channel)
        execute(self.c.state.path, "UPDATE deliveries SET next_check=0")
        await self.c.resolve_deliveries()
        self.assertEqual(self.deliveries()[0]["status"], "sent")
        self.assertEqual(self.discussion()["busy"], 0)

    async def test_a_late_confirmation_cannot_end_a_newer_turn(self):
        sid, nonce = self.waiting("turn text")
        state = self.c.state
        token = self.discussion()["pending_token"]
        handoff = Message(
            60, f"turn text <@{A}> `[bridge:{sid}:{token}:2]`", self.channel, Author(C, True)
        )
        self.assertEqual(state.claim(handoff, A), (sid, 2))
        marker = state.prepare(sid, A, C)
        self.assertTrue(state.commit(sid, A, 2))
        back = Message(61, f"reply {marker}", self.channel, Author(A, True))
        self.assertEqual(state.claim(back, C), (sid, 1))
        execute(state.path, "UPDATE deliveries SET status='pending', message=NULL")
        Message(62, "turn text", self.channel, Author(C, True))
        self.c.client.get_channel = lambda identity: self.channel
        await self.c.resolve_deliveries()
        row = self.discussion()
        self.assertEqual((row["status"], row["busy"], row["target"]), ("active", 1, C))
        self.assertEqual(row["remaining"], 1)
        self.assertEqual(self.deliveries()[0]["status"], "sent")

    async def test_a_busy_channel_is_scanned_across_the_whole_delivery_window(self):
        self.c.config["send_seconds"] = 40
        sid, nonce = self.waiting("turn text")
        at = self.deliveries()[0]["at"]
        for identity in range(100, 200):
            Message(identity, "chatter", self.channel, Author(A, True))
        posted = Message(300, "turn text", self.channel, Author(C, True))
        self.c.client.get_channel = lambda identity: self.channel
        await self.c.resolve_deliveries()
        self.assertEqual(
            (self.deliveries()[0]["status"], self.deliveries()[0]["message"]), ("sent", posted.id)
        )
        [(limit, before, after)] = self.channel.windows
        self.assertIsNone(limit)
        self.assertAlmostEqual(after.timestamp(), at - 60, places=3)
        self.assertAlmostEqual(before.timestamp(), at + 120 + 40 + 60, places=3)

    async def test_an_identical_earlier_reply_does_not_confirm_a_missing_post(self):
        self.channel = Discord()
        earlier = Message(40, "summary", self.channel, Author(C, True))
        self.c.state.intend(
            "earlier", C, self.channel.id, None, None, None, digest("summary"), True
        )
        self.c.state.delivered("earlier", earlier.id)
        self.c.state.intend("later", C, self.channel.id, None, None, None, digest("summary"), True)
        execute(self.c.state.path, "UPDATE deliveries SET at=?", time.time() - 200)
        self.c.client.get_channel = lambda identity: self.channel
        await self.c.resolve_deliveries()
        statuses = {r["nonce"]: (r["status"], r["message"]) for r in self.deliveries()}
        self.assertEqual(statuses, {"earlier": ("sent", 40), "later": ("missing", None)})

    async def test_history_matches_must_answer_the_same_request_with_the_same_nonce(self):
        self.channel = Discord()
        text = digest("summary")
        self.c.state.intend("ours", C, self.channel.id, None, None, 7, text, True)
        execute(self.c.state.path, "UPDATE deliveries SET at=?", time.time() - 200)
        unlinked = Message(41, "summary", self.channel, Author(C, True))
        unlinked.reference = None
        other = Message(42, "summary", self.channel, Author(C, True))
        other.reference = SimpleNamespace(message_id=8)
        resent = Message(43, "summary", self.channel, Author(C, True))
        resent.reference, resent.nonce = SimpleNamespace(message_id=7), "another"
        ours = Message(44, "summary", self.channel, Author(C, True))
        ours.reference, ours.nonce = SimpleNamespace(message_id=7), "ours"
        self.c.client.get_channel = lambda identity: self.channel
        await self.c.resolve_deliveries()
        [record] = self.deliveries()
        self.assertEqual((record["status"], record["message"]), ("sent", ours.id))

    async def test_reply_records_keep_the_turn_and_request_they_answer(self):
        channel = Discord()
        await self.c.handle(Message(1, f"<@{C}> /discuss 3 topic", channel))
        [record] = self.deliveries()
        self.assertEqual((record["turn"], record["request"], record["final"]), (3, 1, 1))
        posted = channel.sent[-1][0]
        self.assertEqual(posted.reference.message_id, 1)

    async def test_a_lost_receipt_after_discord_accepts_leaves_the_handoff_claimable(self):
        original = self.c.state.delivered

        def locked(nonce, message):
            raise sqlite3.OperationalError("database is locked")

        self.c.state.delivered = locked
        logs = []
        self.c.log = logs.append
        channel = Discord()
        await self.c.handle(Message(1, f"<@{C}> /discuss 3 topic", channel))
        self.c.state.delivered = original
        self.assertIn(
            "Delivery receipt not recorded after OperationalError; "
            "the channel history check will confirm it",
            logs,
        )
        posted = next(m for m, _ in channel.sent if MARKER.search(m.content))
        row = self.discussion()
        self.assertEqual((row["status"], row["busy"]), ("active", 1))
        self.assertEqual(self.a.state.claim(posted, A), (row["id"], 2))
        self.assertEqual(self.deliveries()[0]["status"], "sent")
        self.assertIs(channel.sent[-1][0], posted)
        self.assertEqual(self.c.health["requests_failed"], 0)

    async def test_the_history_check_skips_a_send_still_in_flight(self):
        release = asyncio.Event()

        class Slow(Discord):
            async def send(self, text, **kwargs):
                if MARKER.search(text):
                    await release.wait()
                return await super().send(text, **kwargs)

        channel = Slow()
        self.c.config["send_seconds"] = 60
        self.c.config["collaboration"] = {"phase1": False, "delivery_window_seconds": 30}
        self.c.client.get_channel = lambda identity: channel
        task = asyncio.create_task(self.c.handle(Message(1, f"<@{C}> /discuss 3 topic", channel)))
        while not self.deliveries():
            await asyncio.sleep(0)
        execute(self.c.state.path, "UPDATE deliveries SET at=?", time.time() - 40)
        reads = len(channel.windows)
        await self.c.resolve_deliveries()
        self.assertEqual(len(channel.windows), reads)
        self.assertEqual(self.discussion()["status"], "active")
        release.set()
        await task
        row = self.discussion()
        self.assertEqual((row["status"], row["target"], row["busy"]), ("active", A, 0))
        self.assertEqual(self.deliveries()[0]["status"], "sent")
        self.assertEqual(self.c.sending, set())

    def refusing(self, between=None):
        refused = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "denied")
        posted = []

        class Refusing(Discord):
            async def send(self, text, **kwargs):
                if not MARKER.search(text):
                    return await super().send(text, **kwargs)
                self.calls.append((text, kwargs.get("nonce")))
                if not posted:
                    posted.append(await Channel.send(self, text, **kwargs))
                    raise asyncio.TimeoutError()
                if between is not None:
                    between(posted[0])
                raise refused

        return Refusing(), posted

    async def test_a_refused_retry_after_a_timeout_leaves_the_handoff_claimable(self):
        self.enable()
        channel, posted = self.refusing()
        await self.c.handle(Message(1, f"<@{C}> /discuss 3 topic", channel))
        self.assertEqual(len([t for t, _ in channel.calls if MARKER.search(t)]), 2)
        row = self.discussion()
        self.assertEqual((row["status"], row["busy"], row["target"]), ("active", 1, C))
        [record] = self.deliveries()
        self.assertEqual((record["final"], record["status"]), (1, "pending"))
        self.assertEqual(self.c.health["last_outcome"]["outcome"], "delivery_unknown")
        self.assertEqual(self.a.state.claim(posted[0], A), (row["id"], 2))
        self.assertEqual(self.deliveries()[0]["status"], "sent")

    async def test_a_refused_retry_cannot_stop_the_turn_that_followed(self):
        self.enable()
        state = self.c.state

        def round_trip(message):
            sid = self.discussion()["id"]
            self.assertEqual(state.claim(message, A), (sid, 2))
            back = state.prepare(sid, A, C)
            self.assertTrue(state.commit(sid, A, 2))
            self.assertEqual(
                state.claim(Message(90, back, message.channel, Author(A, True)), C), (sid, 1)
            )

        channel, _ = self.refusing(round_trip)
        await self.c.handle(Message(1, f"<@{C}> /discuss 3 topic", channel))
        row = self.discussion()
        self.assertEqual((row["status"], row["busy"], row["target"]), ("active", 1, C))
        self.assertEqual(row["remaining"], 1)
