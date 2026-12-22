import json
import os
import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import log_config
import pytest
from test_setup import module, release

ROOT = Path(__file__).resolve().parent.parent
manage = module("manage_setup", "scripts/manage.py")


def installation(root, absolute=False):
    for name in (".venv/Scripts/python.exe", "node", "tools/pm2/pm2.js"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic fixture")
    settings = {
        "node_executable": str(root / "node") if absolute else "node",
        "pm2_cli": str(root / "tools/pm2/pm2.js") if absolute else "tools/pm2/pm2.js",
    }
    (root / "local_settings.json").write_text(json.dumps(settings))
    scopes = [root / ".pm2", root / ".pm2/logs", root]
    legacy = {
        "aggregate_limit_bytes": 1_000_000_000,
        "cleanup_trigger_bytes": 900_000_000,
        "cleanup_target_bytes": 750_000_000,
        "max_active_file_bytes": 10_485_760,
        "active_tail_bytes": 5_242_880,
        "interval_seconds": 5,
        "scopes": [{"directory": str(path), "include_transcripts": False} for path in scopes],
    }
    (root / "log_management.config.json").write_text(json.dumps(legacy))


def test_setup_subprocesses_receive_scoped_paths_and_stop_on_failures(tmp_path):
    proc = MagicMock()
    proc.__enter__.return_value = proc
    proc.wait.return_value = 0
    with patch.object(manage.subprocess, "Popen", return_value=proc) as run:
        manage.manage("setup", tmp_path)
        assert run.call_count == 3
        for call in run.call_args_list:
            assert call.kwargs["cwd"] == tmp_path.resolve()
            assert call.kwargs["env"]["PM2_HOME"] == str(tmp_path.resolve() / ".pm2")
            assert call.kwargs["start_new_session"] == (os.name != "nt")
            assert call.kwargs["creationflags"] == (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | manage.creation_flags(background=False, env=call.kwargs["env"])
            )
            assert not call.kwargs.get("shell", False)


@pytest.mark.parametrize("outcome", ["success", "failure", "timeout"])
def test_manage_run_exit_and_deadline_contract(tmp_path, outcome):
    proc = MagicMock()
    proc.__enter__.return_value = proc
    proc.wait.side_effect = (
        subprocess.TimeoutExpired(["synthetic"], 0.1) if outcome == "timeout" else None
    )
    proc.wait.return_value = 1 if outcome == "failure" else 0
    with (
        patch.object(manage.subprocess, "Popen", return_value=proc),
        patch.object(manage, "stop_command") as stop,
    ):
        if outcome == "success":
            assert manage.run(["synthetic"], tmp_path, {}, timeout=0.1).returncode == 0
        else:
            expected = (
                subprocess.TimeoutExpired if outcome == "timeout" else subprocess.CalledProcessError
            )
            with pytest.raises(expected):
                manage.run(["synthetic"], tmp_path, {}, timeout=0.1)
        assert stop.call_count == (1 if outcome == "timeout" else 0)


@pytest.mark.parametrize(
    "mode",
    [
        "already_done",
        "windows_done",
        "windows_fallback",
        "windows_error",
        "windows_timeout",
        "posix_done",
        "posix_race",
    ],
)
def test_manage_cleanup_targets_only_the_owned_live_command(mode):
    proc = MagicMock(pid=42)
    proc.poll.side_effect = (
        [0]
        if mode == "already_done"
        else [None, None if mode in ("windows_fallback", "windows_error", "windows_timeout") else 0]
    )
    platform = "posix" if mode.startswith("posix") else "nt"
    failure = (
        OSError("synthetic")
        if mode == "windows_error"
        else subprocess.TimeoutExpired(["synthetic"], 10)
        if mode == "windows_timeout"
        else None
    )
    with (
        patch.object(
            manage,
            "os",
            SimpleNamespace(
                name=platform,
                environ={},
                killpg=MagicMock(
                    side_effect=ProcessLookupError() if mode == "posix_race" else None
                ),
            ),
        ) as operating,
        patch.object(manage, "signal", SimpleNamespace(SIGKILL=9)),
        patch.object(manage.subprocess, "run", side_effect=failure) as kill,
    ):
        manage.stop_command(proc)
        if mode == "already_done":
            kill.assert_not_called()
            proc.wait.assert_not_called()
        elif platform == "nt":
            assert kill.call_args.args[0][-4:] == ["/PID", "42", "/T", "/F"]
            assert kill.call_args.kwargs["timeout"] == 10
            assert kill.call_args.kwargs["creationflags"] == getattr(
                subprocess, "CREATE_NO_WINDOW", 0
            )
        else:
            operating.killpg.assert_called_once_with(42, manage.signal.SIGKILL)
        assert proc.kill.call_count == (
            1 if mode in ("windows_fallback", "windows_error", "windows_timeout") else 0
        )


@pytest.mark.parametrize(
    "action,index", [("setup", i) for i in range(3)] + [("start", i) for i in range(2)]
)
def test_each_setup_and_start_failure_aborts_before_later_steps(tmp_path, action, index):
    installation(tmp_path)
    attempts = []

    def fail(command, root, env):
        attempts.append(command)
        if len(attempts) == index + 1:
            raise subprocess.CalledProcessError(1, ["synthetic-command"])

    with (
        patch.object(manage, "run", side_effect=fail),
        patch.object(manage.shutil, "which", return_value=None),
    ):
        with pytest.raises(subprocess.CalledProcessError):
            manage.manage(action, tmp_path)
    assert len(attempts) == index + 1
    if action == "start" and index < 1:
        assert not any("ecosystem.config.js" in str(arg) for command in attempts for arg in command)


@pytest.mark.parametrize("absolute", [False, True])
def test_start_complete_order_no_shell_and_no_automatic_save(tmp_path, absolute):
    installation(tmp_path, absolute)
    (tmp_path / ".pm2/modules/pm2-logrotate").mkdir(parents=True)
    with (
        patch.object(manage, "run") as run,
        patch.object(
            manage.shutil, "which", return_value=str(tmp_path / "node") if absolute else None
        ),
    ):
        manage.manage("start", tmp_path)
        commands = [call.args[0] for call in run.call_args_list]
        assert len(commands) == 2
        assert commands[0][-1] == tmp_path / "preflight.py"
        assert commands[-1][-2:] == ["start", tmp_path / "ecosystem.config.js"]
        assert not any("save" in command for command in commands)
        assert all(
            call.args[2]["PM2_HOME"] == str(tmp_path / ".pm2") for call in run.call_args_list
        )


def test_start_retires_pm2_logrotate_and_upgrades_rotation_settings(tmp_path):
    installation(tmp_path)
    retired = tmp_path / ".pm2/modules/pm2-logrotate/node_modules/pm2-logrotate"
    retired.mkdir(parents=True)
    (retired / "package.json").write_text("{}")
    with (
        patch.object(manage, "run") as run,
        patch.object(manage.shutil, "which", return_value=None),
    ):
        manage.manage("start", tmp_path)
    commands = [call.args[0] for call in run.call_args_list]
    assert [command[-2:] for command in commands[1:]] == [
        ["uninstall", "pm2-logrotate"],
        ["start", tmp_path / "ecosystem.config.js"],
    ]
    assert run.call_args_list[1].args[2]["BOTBRIDGE_PM2_METADATA_ONLY"] == "1"
    upgraded = json.loads((tmp_path / "log_management.config.json").read_text())
    assert (upgraded["rotate_bytes"], upgraded["retain_archives"]) == (8_388_608, 5)
    assert [scope["rotate"] for scope in upgraded["scopes"]] == [False, True, False]


def log_settings(root, **changes):
    path = root / "log_management.config.json"
    settings = json.loads(path.read_text())
    settings.update(changes)
    path.write_text(json.dumps(settings))
    return path, settings


def test_rotation_upgrade_keeps_existing_values_and_runs_once(tmp_path):
    installation(tmp_path)
    path, settings = log_settings(tmp_path, retain_archives=3)
    settings["scopes"][1]["rotate"] = False
    settings["scopes"][2]["rotate"] = True
    path.write_text(json.dumps(settings))
    assert manage.upgrade_log_config(tmp_path) is True
    upgraded = json.loads(path.read_text())
    assert (upgraded["rotate_bytes"], upgraded["retain_archives"]) == (8_388_608, 3)
    assert [scope["rotate"] for scope in upgraded["scopes"]] == [False, False, True]
    assert manage.upgrade_log_config(tmp_path) is False
    assert json.loads(path.read_text()) == upgraded


@pytest.mark.parametrize("maximum,expected", [(5_242_880, 4_194_304), (1, 1)])
def test_rotation_upgrade_derives_the_size_from_the_existing_maximum(tmp_path, maximum, expected):
    installation(tmp_path)
    path, _ = log_settings(tmp_path, max_active_file_bytes=maximum, active_tail_bytes=1)
    assert manage.upgrade_log_config(tmp_path) is True
    assert log_config.load(path)["rotate_bytes"] == expected


def test_rotation_upgrade_adds_a_missing_pm2_log_scope(tmp_path):
    installation(tmp_path)
    path, settings = log_settings(tmp_path)
    path, _ = log_settings(tmp_path, scopes=settings["scopes"][2:])
    assert manage.upgrade_log_config(tmp_path) is True
    assert json.loads(path.read_text())["scopes"][-1] == {
        "directory": str(tmp_path / ".pm2/logs"),
        "include_transcripts": False,
        "rotate": True,
    }


def test_start_changes_nothing_when_the_upgraded_settings_are_invalid(tmp_path):
    installation(tmp_path)
    retired = tmp_path / ".pm2/modules/pm2-logrotate/node_modules/pm2-logrotate"
    retired.mkdir(parents=True)
    (retired / "package.json").write_text("{}")
    path, _ = log_settings(tmp_path, max_active_file_bytes=5_242_880, rotate_bytes=10_485_760)
    before = path.read_bytes()
    with (
        patch.object(manage, "run") as run,
        patch.object(manage.shutil, "which", return_value=None),
        pytest.raises(ValueError, match="Invalid rotation size"),
    ):
        manage.manage("start", tmp_path)
    assert [call.args[0][-1] for call in run.call_args_list] == [tmp_path / "preflight.py"]
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "arguments,expected",
    [
        ([], "0"),
        (["list"], "0"),
        (["restart", "synthetic"], "1"),
        (["--silent", "stop", "synthetic"], "1"),
        (["-s", "--no-color", "save"], "1"),
        (["--silent", "list"], "0"),
        (["--namespace", "stop", "list"], "0"),
        (["--namespace=stop", "restart", "synthetic"], "1"),
        (["--watch", "--name", "stop", "list"], "0"),
        (["--watch", "path", "restart", "synthetic"], "1"),
        (["--watch"], "0"),
        (["--name"], "0"),
        (["--unknown", "stop"], "0"),
        (["--", "stop", "synthetic"], "1"),
        (["--"], "0"),
    ],
)
def test_manage_metadata_mode_is_limited_to_operations(tmp_path, arguments, expected):
    installation(tmp_path)
    with (
        patch.dict(os.environ, {"BOTBRIDGE_PM2_METADATA_ONLY": "0"}),
        patch.object(manage, "run") as run,
        patch.object(manage.shutil, "which", return_value=None),
    ):
        manage.manage("pm2", tmp_path, arguments)
    assert run.call_args.args[2]["BOTBRIDGE_PM2_METADATA_ONLY"] == expected
    assert run.call_args.args[0][-len(arguments) :] == arguments if arguments else True


def test_start_requires_python_node_and_pm2(tmp_path):
    with pytest.raises(ValueError):
        manage.manage("unrecognized", tmp_path)
    with pytest.raises(RuntimeError, match="venv"):
        manage.manage("start", tmp_path)
    installation(tmp_path)
    with patch.object(manage, "run"), patch.object(manage.shutil, "which", return_value=None):
        (tmp_path / "node").unlink()
        with pytest.raises(RuntimeError, match="Node"):
            manage.manage("start", tmp_path)
        (tmp_path / "node").write_text("fixture")
        (tmp_path / "tools/pm2/pm2.js").unlink()
        with pytest.raises(RuntimeError, match="Node"):
            manage.manage("start", tmp_path)


def test_manager_cli_dispatch_and_help():
    with (
        patch.object(
            manage.argparse.ArgumentParser,
            "parse_args",
            return_value=SimpleNamespace(action="setup", pm2_args=[]),
        ),
        patch.object(manage, "manage") as call,
    ):
        manage.main()
        call.assert_called_once_with("setup", pm2_args=[])
    with patch.object(sys, "argv", ["manage.py", "--help"]):
        with pytest.raises(SystemExit) as stopped:
            runpy.run_path(str(ROOT / "scripts/manage.py"), run_name="__main__")
        assert stopped.value.code == 0


def test_pm2_commands_always_use_the_namespace_preload(tmp_path):
    installation(tmp_path)
    with (
        patch.object(manage, "run") as run,
        patch.object(manage.shutil, "which", return_value=None),
    ):
        manage.manage("pm2", tmp_path, ["list"])
        assert run.call_count == 1
        command, root, env = run.call_args.args
        assert command[-1] == "list"
        assert env["NODE_OPTIONS"] == "--require=" + json.dumps(
            str(tmp_path / "scripts/pm2_namespace.cjs")
        )


@pytest.mark.parametrize(
    "name,reason",
    [
        ("bridge_config.json", "private/local file"),
        ("auth.json", "private/local file"),
        (".env.production", "credential/process configuration"),
        ("dump.pm2.bak", "credential/process configuration"),
        ("fixture.log.1", "runtime/credential/archive file"),
        ("fixture.zip", "runtime/credential/archive file"),
        ("ordinary.md", None),
        (".env.example", None),
        ("tests/fixtures/bridge_config.json", None),
    ],
)
def test_release_path_classes(name, reason):
    assert release.check_path(Path(name)) == reason


@pytest.mark.parametrize("kind", ["empty", "oversize", "binary", "unicode", "symlink", "clean"])
def test_release_tree_errors_are_findings(tmp_path, kind):
    file = tmp_path / "fixture.txt"
    if kind == "oversize":
        file.write_bytes(b"x" * 2_000_001)
    elif kind == "binary":
        file.write_bytes(b"\0fixture")
    elif kind == "unicode":
        file.write_bytes(b"\xfffixture")
    elif kind != "empty":
        file.write_text("synthetic fixture")
    with patch.object(Path, "is_symlink", return_value=kind == "symlink"):
        count, failures = release.scan(tmp_path)
    assert bool(failures) == (kind != "clean")
    assert count == (0 if kind == "empty" else 1)


B = "\\"
PERSONAL = [
    "C:" + B + "Users" + B + "someone" + B + "project",
    "d:/users/" + "someone",
    '{"root": "C:' + B * 2 + "Users" + B * 2 + 'someone"}',
    "/home/" + "someone/project",
    "/Users/" + "someone/project",
    "file://" + "/home/" + "someone",
    "C:" + B + "PROGRA" + "~1" + B + "tool",
    "C:" + B + "Users" + B + "Public-Smith" + B + "notes",
    "c:/users/" + "Default.Jane/notes",
    "C:" + B + "Users" + B + "Public Smith" + B + "notes",
    "C:/Users/" + "Public!/notes",
    "C:/Users/" + "All Users Backup/notes",
    '"C:/Users/' + 'Public Smith"',
    "'C:/Users/" + "Public!'",
    "C:/Users/" + "Public One Two Three Four/notes",
    "`/home/" + "Default Jane`",
    "/home/" + "public/notes",
    "/home/" + "Default",
    "/Users/" + "Public/notes",
    "C:" + B + "Users" + B + "Public and C:" + B + "Users" + B + "someone",
    "Shared: C:/Users/Public. See /home/" + "someone",
    "C:/Users/" + "Public./notes",
    "file:///C:/Users/" + "someone",
    "/home/" + "\u00e9lodie/project",
    "/Users/" + "\u5f20\u4f1f",
    "/mnt/c/Users/" + "someone/project",
    "/c/Users/" + "someone",
    "c:/progra" + "~1/tool",
    "C:" + B + "PERSO" + "~12" + B + "tool",
    '{"temp": "C:' + B * 2 + "Temp" + B * 2 + "PERSO" + "~1" + B * 2 + 'cache"}',
    "D:" + B + "Work Files" + B + "perso" + "~3",
    "/c/Users/" + "PERSO" + "~12/AppData",
]
PLACEHOLDERS = [
    "C:" + B + "Users" + B + "<you>" + B + "project",
    "C:" + B + "Users" + B + "%USERNAME%",
    "C:" + B + "Users" + B + "Public" + B + "Documents",
    "Shared files live in C:" + B + "Users" + B + "Public.",
    "Shared files live in C:/Users/Public. More in docs/guide.md",
    "/mnt/c/Users/Public/Documents and /c/Users/Default",
    '"C:/Users/Default" and C:/Users/All Users/Desktop',
    "$HOME/project and /home/" + "$USER and ~/project",
    "https://github.com/Users/project",
    "https://example.test/c/Users/guide",
    "C:/BotBridgeNotes and C:/Windows",
    "mask = value & ~1",
    "git reset main~1, about ~10 minutes",
    "git show HEAD" + "~1 and HEAD" + "~12/notes",
    "Shared: C:/Users/Public and C:/Users/Default.",
    "`C:" + B + "Users" + B + 'Public` and "C:/Users/All Users"',
    "C:" + B + "Users" + B + "All Users is shared by everyone",
    "See /home/ for each account",
    "https://example.test/progra" + "~1/guide",
    "https://example.test/releases!/progra" + "~1/guide",
    "https://example.test/?next=/progra" + "~1/guide&u=/home/" + "someone",
    "<https://example.test/C:/Users/" + "someone>",
]


@pytest.mark.parametrize("text", PERSONAL)
def test_release_gate_finds_personal_folder_paths(tmp_path, text):
    (tmp_path / "fixture.md").write_text(text, encoding="utf-8")
    assert release.scan(tmp_path) == (1, [("fixture.md", "personal folder path")])


@pytest.mark.parametrize("text", PLACEHOLDERS)
def test_release_gate_allows_placeholder_and_shared_paths(tmp_path, text):
    (tmp_path / "fixture.md").write_text(text, encoding="utf-8")
    assert release.scan(tmp_path) == (1, [])


def test_release_gate_finds_this_machines_and_configured_private_folders(tmp_path):
    home = Path(B + "srv" + B + "profile-owner")
    deployed = "E:" + B + "Deployed" + B + "Install"
    texts = {
        "home.md": "Notes in /srv/profile-owner/notes",
        "checkout.md": str(tmp_path).upper(),
        "deployed.md": "Runs from e:/deployed/install today",
        "sentence.md": "It runs from E:/Deployed/Install.",
        "similar.md": "E:" + B + "Deployed" + B + "InstallerCache and E:/Deployed/Install.d",
        "url.md": "https://example.test/srv/profile-owner/guide and "
        "https://example.test/e/Deployed/Install",
    }
    for name, text in texts.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    extra = os.pathsep.join(["", deployed, "E:" + B, "  "])
    with (
        patch.object(Path, "home", return_value=home),
        patch.dict(os.environ, {"BOTBRIDGE_PRIVATE_PATHS": extra}),
    ):
        count, failures = release.scan(tmp_path)
    assert count == 6
    assert sorted(failures) == [
        ("checkout.md", "personal folder path"),
        ("deployed.md", "personal folder path"),
        ("home.md", "personal folder path"),
        ("sentence.md", "personal folder path"),
    ]
    with (
        patch.object(Path, "home", return_value=Path(B)),
        patch.dict(os.environ, {"BOTBRIDGE_PRIVATE_PATHS": ""}),
    ):
        assert release.private_folders("E:" + B) == []
        (drive,) = release.private_folders(deployed)
    assert drive.search("/mnt/e/deployed/install/logs")
    assert drive.search("See /e/Deployed/Install.")
    assert not drive.search("https://example.test/e/Deployed/Install")
    assert not drive.search("/mnt/e/Deployed/Install.d")


def test_release_gate_reports_credentials_before_folder_paths(tmp_path):
    (tmp_path / "fixture.md").write_text("sk-ant-" + "x" * 32 + " " + PERSONAL[0])
    assert release.scan(tmp_path) == (1, [("fixture.md", "credential-like content")])


def test_release_git_file_list_and_skipped_cache_directories(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "fixture.txt").write_text("fixture")
    with patch.object(
        release.subprocess, "run", return_value=SimpleNamespace(stdout=b"fixture.txt\0\0")
    ):
        assert release.scan(tmp_path) == (1, [])
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__/fixture.pyc").write_text("fixture")
    (tmp_path / "fixture.pyc").write_text("fixture")
    original_exists = Path.exists
    with patch.object(
        Path, "exists", lambda path: False if path.name == ".git" else original_exists(path)
    ):
        assert release.scan(tmp_path) == (1, [])


@pytest.mark.parametrize(
    "names,code", [(b"README.md\0", 0), (b"bridge_config.json\0", 1), (b"", 1)]
)
def test_release_cli_exit_contract(names, code):
    original_exists = Path.exists
    with (
        patch.object(
            Path, "exists", lambda path: True if path.name == ".git" else original_exists(path)
        ),
        patch.object(subprocess, "run", return_value=SimpleNamespace(stdout=names)),
    ):
        with pytest.raises(SystemExit) as stopped:
            runpy.run_path(str(ROOT / "scripts/check_release.py"), run_name="__main__")
        assert stopped.value.code == code
