import json
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import log_handoff
import pytest

REQUESTS = [{"path": "a.log", "archive": "a__1"}, {"path": "b.log", "archive": "b__1"}]


@pytest.fixture
def root(tmp_path):
    (tmp_path / "local_settings.json").write_text(json.dumps({"node_executable": "node-fixture"}))
    return tmp_path


def reply(value):
    return SimpleNamespace(stdout=json.dumps(value).encode())


def test_request_runs_the_scoped_entry_hidden_and_maps_each_outcome(root):
    rows = [{"path": "a.log"}, {"path": "b.log", "error": "EPERM"}]
    with patch.object(log_handoff.subprocess, "run", return_value=reply({"rotated": rows})) as run:
        assert log_handoff.request_rotation(root, REQUESTS) == {"a.log": None, "b.log": "EPERM"}
    command = run.call_args.args[0]
    assert command[:3] == [
        str(root / "node-fixture"),
        str(root / "scripts/recover_pm2.cjs"),
        "--rotate-logs",
    ]
    assert json.loads(command[3]) == REQUESTS
    assert run.call_args.kwargs["creationflags"] == log_handoff.creation_flags()
    assert run.call_args.kwargs["timeout"] == log_handoff.TIMEOUT_SECONDS


@pytest.mark.parametrize(
    "result,expected",
    [
        (reply({"error": "The PM2 daemon is not running"}), "The PM2 daemon is not running"),
        (reply({"rotated": []}), "PM2 log handoff failed: KeyError"),
        (reply([]), "PM2 log handoff failed: TypeError"),
        (SimpleNamespace(stdout=b""), "PM2 log handoff failed: JSONDecodeError"),
        (OSError("missing"), "PM2 log handoff failed: OSError"),
        (subprocess.TimeoutExpired("node", 60), "PM2 log handoff failed: TimeoutExpired"),
    ],
)
def test_every_failure_is_reported_for_every_log(root, result, expected):
    with patch.object(log_handoff.subprocess, "run", side_effect=[result]):
        outcomes = log_handoff.request_rotation(root, REQUESTS)
    assert outcomes == {"a.log": expected, "b.log": expected}


def test_failures_and_unmanaged_logs_are_not_retried_every_pass(tmp_path):
    handoff, clock, sent = log_handoff.Pm2Handoff(tmp_path), [1000.0], []

    def request(root, requests):
        sent.append([request["path"] for request in requests])
        known = {"a.log": None, "b.log": "EPERM", "c.log": log_handoff.UNMANAGED}
        return {request["path"]: known[request["path"]] for request in requests}

    requests = [*REQUESTS, {"path": "c.log", "archive": "c__1"}]
    expected = {"a.log": None, "b.log": "EPERM", "c.log": log_handoff.UNMANAGED}
    with (
        patch.object(log_handoff, "request_rotation", side_effect=request),
        patch.object(log_handoff.time, "monotonic", side_effect=lambda: clock[0]),
    ):
        assert handoff(requests) == expected
        assert handoff(requests) == expected
        assert handoff(requests[1:]) == {"b.log": "EPERM", "c.log": log_handoff.UNMANAGED}
        clock[0] += log_handoff.RETRY_SECONDS
        handoff(requests[1:])
        clock[0] += log_handoff.UNMANAGED_SECONDS
        handoff(requests[2:])
    assert sent == [["a.log", "b.log", "c.log"], ["a.log"], ["b.log"], ["c.log"]]
