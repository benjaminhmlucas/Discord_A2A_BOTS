import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from test_setup import module

ROOT = Path(__file__).resolve().parent.parent
comments = module("factory_comment_gate", "scripts/check_comments.py")
manifest = module("factory_manifest_gate", "scripts/check_manifest.py")
policy = module("factory_policy_gate", "scripts/check_ci_policy.py")
GIT = shutil.which("git.exe" if os.name == "nt" else "git") or "git"


def git(root, *args):
    subprocess.run([GIT, "-C", str(root), *args], check=True, capture_output=True)


def listing(entries):
    return json.dumps({"format": 1, "files": entries})


def repository(root, files, baseline=None, allowlist=None):
    git(root, "init", "-q")
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)
    debt = root / comments.BASELINE
    debt.parent.mkdir(parents=True, exist_ok=True)
    debt.write_text(listing(baseline or {}), encoding="utf-8")
    original = baseline if allowlist is None else allowlist
    (root / comments.ALLOWLIST).write_text(listing(original or {}), encoding="utf-8")
    git(root, "add", "-A")
    return root


def pin(root):
    return comments.digest((root / comments.ALLOWLIST).read_bytes())


def check(root):
    return comments.findings(root, pin(root))


def recorded(source):
    return comments.digest(source.encode("utf-8"))


LEGACY = "def run():\n    # explains a workaround\n    return 1\n"


@pytest.mark.parametrize(
    "source,expected",
    [
        ("x = 1\n", (0, 0)),
        ("x = '# not a comment'\n", (0, 0)),
        ("x = 1  # trailing\n", (1, 0)),
        ("import os  # noqa: F401\n", (1, 0)),
        ('"""Module."""\n', (0, 1)),
        ('class A:\n    """Class."""\n', (0, 1)),
        ('def f():\n    """Function."""\n', (0, 1)),
        ('async def f():\n    """Coroutine."""\n', (0, 1)),
        ('x = """data, not a docstring"""\n', (0, 0)),
        ("def f():\n    return 1\n# closing\n", (1, 0)),
    ],
)
def test_counts_comments_and_docstrings_by_syntax(source, expected):
    assert comments.debt(source) == expected


def test_clean_and_recorded_unchanged_files_pass(tmp_path):
    root = repository(
        tmp_path,
        {"clean.py": "x = 1\n", "legacy.py": LEGACY, "notes.md": "# heading\n"},
        {"legacy.py": recorded(LEGACY)},
    )
    assert check(root) == (2, [])


def test_recorded_digest_ignores_windows_line_endings(tmp_path):
    root = repository(
        tmp_path,
        {"legacy.py": LEGACY.replace("\n", "\r\n").encode()},
        {"legacy.py": recorded(LEGACY)},
    )
    assert check(root) == (1, [])


@pytest.mark.parametrize(
    "files,baseline,message",
    [
        ({"new.py": "x = 1  # why\n"}, {}, "new.py: 1 comments and 0 docstrings"),
        ({"new.py": '"""Module."""\n'}, {}, "new.py: 0 comments and 1 docstrings"),
        (
            {"legacy.py": LEGACY + "y = 2\n"},
            {"legacy.py": recorded(LEGACY)},
            "legacy.py: 1 comments and 0 docstrings. New and changed files must have none",
        ),
        (
            {"legacy.py": "def run():\n    return 1\n"},
            {"legacy.py": recorded(LEGACY)},
            "legacy.py: has no comments left; delete its entry",
        ),
        ({}, {"gone.py": recorded(LEGACY)}, "gone.py: no longer tracked; delete its entry"),
        ({"broken.py": "def (:\n"}, {}, "broken.py: not valid UTF-8 Python source"),
        ({"binary.py": b"\xff\xfe"}, {}, "binary.py: not valid UTF-8 Python source"),
    ],
)
def test_debt_on_new_or_changed_files_fails_with_fix(tmp_path, files, baseline, message):
    count, problems = check(repository(tmp_path, files, baseline))
    assert count == len(files)
    assert len(problems) == 1 and problems[0].startswith(message)


def test_comment_gate_command_reports_and_exits(tmp_path, capsys):
    root = repository(tmp_path, {"new.py": "x = 1  # why\n"})
    assert comments.main(root, pin(root)) == 1
    output = capsys.readouterr().out
    assert "FAIL new.py" in output and "1 findings" in output


def test_refreshed_exemption_for_a_changed_legacy_file_fails(tmp_path):
    changed = LEGACY + "y = 2\n"
    root = repository(
        tmp_path,
        {"legacy.py": changed},
        {"legacy.py": recorded(changed)},
        {"legacy.py": recorded(LEGACY)},
    )
    assert check(root) == (
        1,
        [
            "legacy.py: exemption is not in scripts/comment_debt_allowlist.json; "
            "scripts/comment_debt.json only allows deleting entries.",
            "legacy.py: 1 comments and 0 docstrings. New and changed files must have none: "
            "remove them and fix whatever they were explaining.",
        ],
    )


def test_new_file_with_a_matching_exemption_fails(tmp_path):
    root = repository(tmp_path, {"new.py": LEGACY}, {"new.py": recorded(LEGACY)}, {})
    count, problems = check(root)
    assert count == 1 and len(problems) == 2
    assert problems[0].startswith("new.py: exemption is not in scripts/comment_debt_allowlist")
    assert problems[1].startswith("new.py: 1 comments and 0 docstrings")


def test_deleting_exemptions_passes(tmp_path):
    root = repository(
        tmp_path,
        {"legacy.py": LEGACY, "cleaned.py": "x = 1\n"},
        {"legacy.py": recorded(LEGACY)},
        {"legacy.py": recorded(LEGACY), "cleaned.py": recorded("# old\nx = 1\n")},
    )
    assert check(root) == (2, [])


def test_edited_allowlist_fails_alone(tmp_path):
    root = repository(tmp_path, {"new.py": LEGACY}, {}, {})
    pinned = pin(root)
    (root / comments.ALLOWLIST).write_text(listing({"new.py": recorded(LEGACY)}), encoding="utf-8")
    assert comments.findings(root, pinned) == (
        1,
        [
            "scripts/comment_debt_allowlist.json: changed; "
            "the original allowlist is fixed and never edited."
        ],
    )


def test_pinned_allowlist_matches_this_repository():
    assert pin(ROOT) == comments.ALLOWLIST_DIGEST


def test_comment_gate_passes_on_this_repository():
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(ROOT / "scripts/check_comments.py"), run_name="__main__")
    assert result.value.code == 0


def write_manifest(root, files):
    (root / manifest.MANIFEST).write_text(manifest.render(files), encoding="utf-8")


def sha(text):
    return manifest.hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_manifest_digests_match_staged_git_bytes(tmp_path):
    root = repository(tmp_path, {"a.txt": "alpha\n", "b/c.txt": "same\n", "d.txt": "same\n"})
    write_manifest(root, {})
    git(root, "add", "-A")
    expected = {
        "a.txt": sha("alpha\n"),
        "b/c.txt": sha("same\n"),
        "d.txt": sha("same\n"),
        comments.BASELINE: sha(listing({})),
        comments.ALLOWLIST: sha(listing({})),
    }
    assert manifest.digests(root) == dict(sorted(expected.items()))


def test_manifest_write_then_check_round_trips(tmp_path, capsys):
    root = repository(tmp_path, {"a.txt": "alpha\n"})
    assert manifest.main(["--write", str(root)]) == 0
    assert manifest.main([str(root)]) == 0
    assert "0 findings" in capsys.readouterr().out


@pytest.mark.parametrize(
    "change,message",
    [
        ("dependency_bump", "requirements-dev.txt: stale digest in SOURCE_MANIFEST.json"),
        ("missing", "requirements-dev.txt: missing from SOURCE_MANIFEST.json"),
        ("unexpected", "ghost.txt: listed in SOURCE_MANIFEST.json but not tracked"),
    ],
)
def test_manifest_drift_fails_with_regeneration_command(tmp_path, capsys, change, message):
    root = repository(tmp_path, {"requirements-dev.txt": "pytest==9.0.0\n"})
    files = manifest.digests(root)
    if change == "dependency_bump":
        (root / "requirements-dev.txt").write_text("pytest==9.1.0\n", encoding="utf-8")
        git(root, "add", "-A")
    elif change == "missing":
        files.pop("requirements-dev.txt")
    else:
        files["ghost.txt"] = sha("ghost\n")
    write_manifest(root, files)
    assert manifest.main([str(root)]) == 1
    output = capsys.readouterr().out
    assert "FAIL " + message in output
    assert manifest.REGENERATE in output


def test_manifest_gate_passes_on_this_repository(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["check_manifest.py"])
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(ROOT / "scripts/check_manifest.py"), run_name="__main__")
    assert result.value.code == 0


@pytest.fixture
def workflows(tmp_path):
    shutil.copytree(ROOT / ".github/workflows", tmp_path / ".github/workflows")
    return tmp_path


@pytest.mark.parametrize(
    "command,code",
    [
        ("python scripts/check_comments.py", "comment_gate_required"),
        ("python scripts/check_manifest.py", "manifest_gate_required"),
    ],
)
@pytest.mark.parametrize("fault", ["removed", "duplicated", "nonblocking"])
def test_factory_gates_cannot_be_removed_from_ci(workflows, command, code, fault):
    path = workflows / ".github/workflows/ci.yml"
    data = yaml.load(path.read_text(), Loader=policy.UniqueLoader)
    steps = data["jobs"]["quality"]["steps"]
    step = next(item for item in steps if item.get("run") == command)
    if fault == "removed":
        steps.remove(step)
    elif fault == "duplicated":
        steps.append(dict(step))
    else:
        step["run"] += " || true"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    with pytest.raises(policy.PolicyError, match=f"^{code}$"):
        policy.validate_directory(workflows)


def test_factory_gate_steps_cannot_carry_extra_keys(workflows):
    path = workflows / ".github/workflows/ci.yml"
    data = yaml.load(path.read_text(), Loader=policy.UniqueLoader)
    step = next(
        item
        for item in data["jobs"]["quality"]["steps"]
        if item.get("run") == "python scripts/check_manifest.py"
    )
    step["env"] = {"SKIP": "1"}
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    with pytest.raises(policy.PolicyError, match="^policy_gate_execution$"):
        policy.validate_directory(workflows)
