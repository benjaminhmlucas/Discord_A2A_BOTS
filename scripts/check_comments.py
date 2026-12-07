import ast
import hashlib
import io
import json
import os
import shutil
import subprocess
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = "scripts/comment_debt.json"
ALLOWLIST = "scripts/comment_debt_allowlist.json"
ALLOWLIST_DIGEST = "ee78cb337bce9e3027ca7815344c84338a733d97093c2cc720803ef36982a7f9"
DEFINITIONS = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def python_files(root):
    executable = "git.exe" if os.name == "nt" else "git"
    result = subprocess.run(
        [shutil.which(executable) or executable, "-C", str(root), "ls-files", "-z", "--", "*.py"],
        check=True,
        capture_output=True,
    )
    return sorted(name for name in result.stdout.decode("utf-8").split("\0") if name)


def digest(data):
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def debt(source):
    tree = ast.parse(source)
    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    comments = sum(1 for token in tokens if token.type == tokenize.COMMENT)
    docstrings = sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, DEFINITIONS) and ast.get_docstring(node, clean=False) is not None
    )
    return comments, docstrings


def exemptions(root, pinned):
    allowlist = (root / ALLOWLIST).read_bytes()
    if digest(allowlist) != pinned:
        return None, [f"{ALLOWLIST}: changed; the original allowlist is fixed and never edited."]
    original = json.loads(allowlist.decode("utf-8"))["files"]
    recorded = json.loads((root / BASELINE).read_text(encoding="utf-8"))["files"]
    problems = [
        f"{name}: exemption is not in {ALLOWLIST}; {BASELINE} only allows deleting entries."
        for name, value in sorted(recorded.items())
        if original.get(name) != value
    ]
    return {
        name: value for name, value in recorded.items() if original.get(name) == value
    }, problems


def findings(root=ROOT, pinned=ALLOWLIST_DIGEST):
    root = Path(root)
    recorded, problems = exemptions(root, pinned)
    names = python_files(root)
    if recorded is None:
        return len(names), problems
    for name in names:
        data = (root / name).read_bytes()
        try:
            comments, docstrings = debt(data.decode("utf-8"))
        except (UnicodeDecodeError, SyntaxError):
            problems.append(f"{name}: not valid UTF-8 Python source")
            continue
        unchanged = recorded.get(name) == digest(data)
        if comments or docstrings:
            if not unchanged:
                problems.append(
                    f"{name}: {comments} comments and {docstrings} docstrings. New and changed "
                    "files must have none: remove them and fix whatever they were explaining."
                )
        elif name in recorded:
            problems.append(f"{name}: has no comments left; delete its entry from {BASELINE}.")
    for name in sorted(set(recorded) - set(names)):
        problems.append(f"{name}: no longer tracked; delete its entry from {BASELINE}.")
    return len(names), problems


def main(root=ROOT, pinned=ALLOWLIST_DIGEST):
    count, problems = findings(root, pinned)
    for problem in problems:
        print("FAIL " + problem)
    print(f"Checked {count} Python files for comments and docstrings; {len(problems)} findings.")
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
