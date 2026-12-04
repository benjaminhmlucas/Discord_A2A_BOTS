import argparse
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = "SOURCE_MANIFEST.json"
REGENERATE = "python scripts/check_manifest.py --write"


def git(root, *args, data=None):
    executable = "git.exe" if os.name == "nt" else "git"
    return subprocess.run(
        [shutil.which(executable) or executable, "-C", str(root), *args],
        input=data,
        check=True,
        capture_output=True,
    ).stdout


def staged_blobs(root):
    blobs = {}
    for record in git(root, "ls-files", "--stage", "-z").split(b"\0"):
        if record:
            details, path = record.split(b"\t", 1)
            blobs[path.decode("utf-8")] = details.split()[1].decode("ascii")
    blobs.pop(MANIFEST, None)
    return blobs


def digests(root):
    blobs = staged_blobs(root)
    output = git(
        root, "cat-file", "--batch", data="".join(f"{b}\n" for b in blobs.values()).encode()
    )
    result, offset = {}, 0
    for path in blobs:
        header_end = output.index(b"\n", offset)
        size = int(output[offset:header_end].split()[2])
        start = header_end + 1
        result[path] = hashlib.sha256(output[start : start + size]).hexdigest()
        offset = start + size + 1
    return dict(sorted(result.items()))


def render(files):
    return json.dumps({"format": 1, "files": files}, indent=2) + "\n"


def problems(root=ROOT):
    root = Path(root)
    expected = digests(root)
    recorded = json.loads((root / MANIFEST).read_text(encoding="utf-8"))["files"]
    found = []
    for path in sorted(set(expected) | set(recorded)):
        if path not in recorded:
            found.append(f"{path}: missing from {MANIFEST}")
        elif path not in expected:
            found.append(f"{path}: listed in {MANIFEST} but not tracked")
        elif recorded[path] != expected[path]:
            found.append(f"{path}: stale digest in {MANIFEST}")
    return len(expected), found


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=f"Check {MANIFEST} against staged Git content, or rewrite it with --write."
    )
    parser.add_argument("--write", action="store_true")
    parser.add_argument("root", nargs="?", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    if args.write:
        files = digests(args.root)
        (args.root / MANIFEST).write_text(render(files), encoding="utf-8", newline="\n")
        print(f"Wrote {len(files)} digests to {MANIFEST}.")
        return 0
    count, found = problems(args.root)
    for item in found:
        print("FAIL " + item)
    if found:
        print(f"Stage your changes, then run: {REGENERATE}")
    print(f"Checked {count} tracked files against {MANIFEST}; {len(found)} findings.")
    return int(bool(found))


if __name__ == "__main__":
    raise SystemExit(main())
