import gzip
import json
import os
import runpy
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import log_manager as manager


def config(root):
    return {
        "aggregate_limit_bytes": 1000,
        "cleanup_trigger_bytes": 800,
        "cleanup_target_bytes": 600,
        "max_active_file_bytes": 400,
        "active_tail_bytes": 100,
        "archive_max_age_days": 14,
        "interval_seconds": 1,
        "rotate_bytes": 200,
        "retain_archives": 2,
        "state_file": str(root / "state.json"),
        "scopes": [{"directory": str(root), "include_transcripts": True}],
    }


def log(root, name, size, old=False):
    path = root / name
    path.write_bytes(b"x\n" * (size // 2) + b"x" * (size % 2))
    if old:
        os.utime(path, (time.time() - 15 * 86400,) * 2)
    return path


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"cleanup_target_bytes": 900},
        {"active_tail_bytes": 0},
        {"active_tail_bytes": 401},
        {"max_active_file_bytes": 600},
        {"interval_seconds": 0},
        {"interval_seconds": 61},
        {"rotate_bytes": 0},
        {"rotate_bytes": 401},
        {"retain_archives": 0},
        {"retain_archives": 101},
    ],
)
def test_config_limits(tmp_path, change):
    data = config(tmp_path)
    data.update(change)
    path = tmp_path / "config.json"
    path.write_text(json.dumps(data))
    if change:
        with pytest.raises(ValueError):
            manager.load_config(path)
    else:
        assert manager.load_config(path) == data


def test_scoped_inventory_preserves_unrelated_files_and_deduplicates(tmp_path):
    for name in (
        "a.log",
        "a.log.1",
        "a.log.gz",
        "incoming.md",
        "incoming.md.1",
        "codex_incoming.md",
        "codex_discord_log.md",
        "source.py",
        "secret.json",
    ):
        log(tmp_path, name, 20)
    (tmp_path / "subdirectory").mkdir()
    log(tmp_path / "subdirectory", "unrelated.log", 20)
    data = config(tmp_path)
    data["scopes"].append(data["scopes"][0])
    items = manager.inventory(data)
    assert len(items) == 7
    assert len({i["path"] for i in items}) == 7
    assert not any("source.py" in i["path"] or "subdirectory" in i["path"] for i in items)
    data["scopes"] = [{"directory": str(tmp_path), "include_transcripts": False}]
    assert len(manager.inventory(data)) == 3


def test_inventory_concurrent_missing_symlink_reparse_and_bad_parent(tmp_path):
    entry = MagicMock()
    entry.name = "fixture.log"
    with patch.object(Path, "iterdir", return_value=[entry]):
        entry.lstat.side_effect = FileNotFoundError()
        assert manager.inventory(config(tmp_path)) == []
        entry.lstat.side_effect = None
        entry.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0x400)
        entry.is_symlink.return_value = False
        assert manager.inventory(config(tmp_path)) == []
        entry.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0)
        entry.is_symlink.return_value = True
        assert manager.inventory(config(tmp_path)) == []
        entry.is_symlink.return_value = False
        entry.name = "fixture.log"
        entry.parent.resolve.return_value = tmp_path / "outside"
        with pytest.raises(ValueError, match="Unexpected"):
            manager.inventory(config(tmp_path))
        errors = []
        assert manager.inventory(config(tmp_path), errors) == []
        assert errors[0]["error"] == "ValueError"


def test_inventory_denied_entry_does_not_block_other_cleanup(tmp_path):
    denied = log(tmp_path, "denied.log", 20)
    good = log(tmp_path, "good.log", 500)
    original = Path.lstat

    def lstat(path):
        if path == denied:
            raise PermissionError("synthetic metadata denial")
        return original(path)

    with patch.object(Path, "lstat", lstat):
        with pytest.raises(PermissionError):
            manager.inventory(config(tmp_path))
        state = manager.enforce(config(tmp_path))
    assert good.stat().st_size <= 100
    assert denied.stat().st_size == 20
    assert state["status"] == "error" and state["inventory_complete"] is False
    assert all(error["path"] == str(denied) for error in state["errors"])
    assert manager.enforce(config(tmp_path))["inventory_complete"] is True


def test_inventory_denied_or_missing_scope_continues_other_scopes(tmp_path):
    good = log(tmp_path, "good.log", 500)
    data = config(tmp_path)
    data["scopes"].insert(0, {"directory": str(tmp_path / "missing")})
    with pytest.raises(FileNotFoundError):
        manager.inventory(data)
    state = manager.enforce(data)
    assert good.stat().st_size <= 100
    assert state["status"] == "error" and not state["inventory_complete"]


def test_checked_path_rejects_changed_identity(tmp_path):
    path = log(tmp_path, "a.log", 20)
    item = {"path": str(path), "scope": str(tmp_path)}
    assert manager._checked_path(item) == path
    with pytest.raises(ValueError):
        manager._checked_path({"path": str(path), "scope": str(tmp_path / "other")})
    with patch.object(Path, "is_symlink", return_value=True):
        with pytest.raises(ValueError):
            manager._checked_path(item)
    with pytest.raises(ValueError):
        manager._checked_path({"path": str(tmp_path), "scope": str(tmp_path.parent)})


def test_trim_tail_line_boundaries_empty_and_no_newline(tmp_path):
    path = log(tmp_path, "a.log", 20)
    item = manager.inventory(config(tmp_path))[0]
    assert manager.trim_tail(item, 40) == 0
    assert manager.trim_tail(item, 9) >= 11
    assert path.stat().st_size <= 9
    path.write_bytes(b"x" * 20)
    assert manager.trim_tail(item, 10) == 10
    assert path.read_bytes() == b"x" * 10
    assert manager.trim_tail(item, 0) == 10
    assert path.stat().st_size == 0


def test_age_and_oversize_cleanup(tmp_path):
    log(tmp_path, "large.log", 500)
    old = log(tmp_path, "old.log.1", 20, old=True)
    protected = log(tmp_path, "source.py", 2000)
    state = manager.enforce(config(tmp_path))
    assert state["status"] == "ok" and state["current_bytes"] <= 100
    assert not old.exists() and protected.stat().st_size == 2000
    assert {a["action"] for a in state["actions"]} == {"trim_oversize", "expire_archive"}


@pytest.mark.parametrize("archives", [True, False])
def test_aggregate_cleanup(tmp_path, archives):
    for n in range(3):
        log(tmp_path, f"{n}.log" + (".1" if archives else ""), 380)
    state = manager.enforce(config(tmp_path))
    assert state["status"] == "ok" and state["current_bytes"] <= 600
    assert state["cleanup_required"]
    assert any(
        a["action"] == ("prune_archive" if archives else "trim_budget") for a in state["actions"]
    )


@pytest.mark.parametrize(
    "exception", [OSError("synthetic failure"), FileNotFoundError("concurrent removal")]
)
def test_oversize_and_expiry_races(tmp_path, exception):
    log(tmp_path, "oversize.log", 500)
    log(tmp_path, "old.log.1", 20, old=True)
    with (
        patch.object(manager, "trim_tail", side_effect=exception),
        patch.object(Path, "unlink", side_effect=exception),
    ):
        state = manager.enforce(config(tmp_path))
    assert bool(state["errors"]) == (type(exception) is OSError)


@pytest.mark.parametrize(
    "exception", [OSError("synthetic failure"), FileNotFoundError("concurrent removal")]
)
def test_budget_archive_races(tmp_path, exception):
    for n in range(3):
        log(tmp_path, f"{n}.log.1", 400)
    with patch.object(Path, "unlink", side_effect=exception):
        state = manager.enforce(config(tmp_path))
    assert state["status"] == "error"
    assert bool(state["errors"]) == (type(exception) is OSError)


@pytest.mark.parametrize(
    "exception", [OSError("synthetic failure"), FileNotFoundError("concurrent removal")]
)
def test_budget_active_races(tmp_path, exception):
    for n in range(3):
        log(tmp_path, f"{n}.log", 380)
    with patch.object(manager, "trim_tail", side_effect=exception):
        state = manager.enforce(config(tmp_path))
    assert state["status"] == "error"
    assert bool(state["errors"]) == (type(exception) is OSError)


def test_state_write_bounded_and_atomic(tmp_path):
    data = config(tmp_path)
    manager.save_state(data, {"status": "ok"})
    assert json.loads((tmp_path / "state.json").read_text()) == {"status": "ok"}
    assert not (tmp_path / "state.json.tmp").exists()
    with pytest.raises(ValueError, match="size bound"):
        manager.save_state(data, {"huge": "x" * 140000})


@pytest.mark.parametrize("error", [False, True])
def test_main_once_exit_contract(tmp_path, error):
    if error:
        for n in range(3):
            log(tmp_path, f"{n}.log.1", 400)
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config(tmp_path)))
    args = ["log_manager.py", "--config", str(path), "--once"]
    with patch.object(sys, "argv", args):
        if error:
            with patch.object(Path, "unlink", side_effect=OSError("synthetic failure")):
                assert manager.main() == 1
        else:
            assert manager.main() == 0
            with pytest.raises(SystemExit) as stopped:
                runpy.run_path(str(Path(manager.__file__)), run_name="__main__")
            assert stopped.value.code == 0


def test_manager_loop_change_only_errors_and_recovery(tmp_path):
    clock, calls = [0], [0]

    def enforce(_, handoff):
        n = calls[0]
        calls[0] += 1
        clock[0] = [0, 1, 2, 3, 4, 70, 140, 141][n]
        if n in (3, 4, 5):
            raise OSError("synthetic scan failure")
        errors = [{"path": "fixture.log", "error": "OSError"}] if n in (1, 2, 6) else []
        return {
            "errors": errors,
            "action_count": int(n == 0),
            "status": "error" if errors else "ok",
            "current_bytes": 0,
        }

    def sleep(_):
        if calls[0] >= 8:
            raise KeyboardInterrupt()

    with (
        patch.object(sys, "argv", ["log_manager.py", "--config", "synthetic"]),
        patch.object(manager, "load_config", return_value=config(tmp_path)),
        patch.object(manager, "enforce", side_effect=enforce),
        patch.object(manager, "save_state") as save,
        patch.object(manager.time, "sleep", side_effect=sleep),
        patch.object(manager.time, "monotonic", side_effect=lambda: clock[0]),
    ):
        with pytest.raises(KeyboardInterrupt):
            manager.main()
        assert save.call_count == 5


def rotating(root):
    data = config(root)
    data["scopes"][0]["rotate"] = True
    return data


def archives(root, stem="pm2-out"):
    return sorted(root.glob(stem + "__*.log.gz"))


def release(requests):
    for request in requests:
        path = Path(request["path"])
        path.rename(path.with_name(request["archive"] + ".log"))
        path.touch()
    return {request["path"]: None for request in requests}


def actions(state, name):
    return [action for action in state["actions"] if action["action"] == name]


def test_rotation_compresses_released_logs_and_keeps_the_newest(tmp_path):
    data = rotating(tmp_path)
    active = tmp_path / "pm2-out.log"
    kept = log(tmp_path, "small.log", 50)
    for second, marker in enumerate((b"first", b"second", b"third")):
        active.write_bytes(marker + b"\n" * 200)
        os.utime(active, (1_700_000_000 + second * 60,) * 2)
        with patch.object(manager.time, "time", return_value=1_700_000_000 + second * 60):
            state = manager.enforce(data, release)
        assert state["status"] == "ok"
        assert active.read_bytes() == b""
        assert [(a["path"], a["bytes"]) for a in actions(state, "rotate")] == [
            (str(active), 200 + len(marker))
        ]
        assert len(actions(state, "compress_archive")) == 1
    contents = [gzip.decompress(path.read_bytes()) for path in archives(tmp_path)]
    assert [body.split(b"\n")[0] for body in contents] == [b"second", b"third"]
    assert len(actions(state, "retain_archives")) == 1
    assert kept.stat().st_size == 50
    assert not list(tmp_path.glob("*__*.log"))


def test_rotation_never_rewrites_the_file_pm2_is_writing(tmp_path):
    data = rotating(tmp_path)
    active = log(tmp_path, "pm2-out.log", 300)

    def releasing(requests):
        outcomes = release(requests)
        with active.open("ab") as writer:
            writer.write(b"written during the handoff\n")
        return outcomes

    with patch.object(manager, "trim_tail") as trim:
        state = manager.enforce(data, releasing)
    trim.assert_not_called()
    assert state["status"] == "ok"
    assert active.read_bytes() == b"written during the handoff\n"
    assert gzip.decompress(archives(tmp_path)[0].read_bytes()) == b"x\n" * 150


def test_rotation_in_the_same_second_gets_a_distinct_archive(tmp_path):
    data = rotating(tmp_path)
    data["retain_archives"] = 5
    active = tmp_path / "pm2-out.log"
    for _ in range(3):
        active.write_bytes(b"x\n" * 150)
        with patch.object(manager.time, "time", return_value=1_700_000_000):
            manager.enforce(data, release)
    names = [path.name for path in archives(tmp_path)]
    assert len(names) == 3
    assert sum(name.endswith(("-1.log.gz", "-2.log.gz")) for name in names) == 2


@pytest.mark.parametrize(
    "size,remaining,discarded", [(300, 300, []), (700, 98, [602])], ids=["below", "above"]
)
def test_a_failed_handoff_still_bounds_the_log_and_reports_discards(
    tmp_path, size, remaining, discarded
):
    data = rotating(tmp_path)
    active = log(tmp_path, "pm2-out.log", size)
    state = manager.enforce(data)
    assert state["status"] == "error"
    assert state["errors"] == [
        {"path": str(active), "error": "HandoffError", "detail": "No PM2 log handoff"}
    ]
    assert active.stat().st_size == remaining
    trims = actions(state, "trim_oversize")
    assert [(trim["removed_bytes"], trim["reason"]) for trim in trims] == [
        (count, "rotation_failed") for count in discarded
    ]


def test_logs_pm2_does_not_manage_are_only_bounded(tmp_path):
    data = rotating(tmp_path)
    small, large = log(tmp_path, "old-app.log", 250), log(tmp_path, "older-app.log", 500)
    state = manager.enforce(
        data, lambda requests: {request["path"]: "unmanaged" for request in requests}
    )
    assert state["status"] == "ok"
    assert small.stat().st_size == 250 and large.stat().st_size == 98
    assert [trim["reason"] for trim in actions(state, "trim_oversize")] == ["size_limit"]


def test_a_failed_compression_keeps_the_released_log_for_the_next_pass(tmp_path):
    data = rotating(tmp_path)
    log(tmp_path, "pm2-out.log", 300)
    with patch.object(manager.shutil, "copyfileobj", side_effect=OSError("disk full")):
        state = manager.enforce(data, release)
    assert [error["error"] for error in state["errors"]] == ["OSError"]
    pending = list(tmp_path.glob("pm2-out__*"))
    assert [path.suffix for path in pending] == [".log"] and pending[0].stat().st_size == 300
    state = manager.enforce(data, release)
    assert state["status"] == "ok" and not pending[0].exists()
    assert gzip.decompress(archives(tmp_path)[0].read_bytes()) == b"x\n" * 150


def test_retention_skips_unrelated_open_and_vanished_archives(tmp_path):
    data = rotating(tmp_path)
    stem = "pm2-out__2020-01-01_00-00-0"
    unrelated = log(tmp_path, "pm2-out__notes.log.gz", 10)
    other = log(tmp_path, "other__2020-01-01_00-00-00.log.gz", 10)
    writing = log(tmp_path, f"{stem}9.open.log", 10)
    real = [log(tmp_path, f"{stem}{n}.log.gz", 10) for n in range(3)]
    for index, path in enumerate([*real, writing]):
        os.utime(path, (time.time() - 100 + index,) * 2)
    original = manager._checked_path

    def checked(item):
        if item["path"] == str(real[0]):
            raise FileNotFoundError()
        return original(item)

    with patch.object(manager, "_checked_path", side_effect=checked):
        state = manager.enforce(data)
    assert state["status"] == "ok"
    assert writing.exists() and unrelated.exists() and other.exists()
    assert [path.exists() for path in real] == [True, False, True]
