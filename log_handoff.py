import json
import subprocess
import time
from pathlib import Path

from scripts.console_windows import creation_flags
from scripts.manage import node_path

ROOT = Path(__file__).resolve().parent
RETRY_SECONDS = 60
UNMANAGED_SECONDS = 3600
TIMEOUT_SECONDS = 60


UNMANAGED = "unmanaged"


def unavailable(requests):
    return dict.fromkeys((request["path"] for request in requests), "No PM2 log handoff")


def request_rotation(root, requests):
    try:
        settings = json.loads((root / "local_settings.json").read_text(encoding="utf-8"))
        result = subprocess.run(
            [
                str(node_path(root, settings)),
                str(root / "scripts/recover_pm2.cjs"),
                "--rotate-logs",
                json.dumps(requests),
            ],
            cwd=root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=TIMEOUT_SECONDS,
            creationflags=creation_flags(),
        )
        report = json.loads(result.stdout.decode("utf-8"))
        if "error" in report:
            return dict.fromkeys((request["path"] for request in requests), report["error"])
        rows = {row["path"]: row for row in report["rotated"]}
        return {
            request["path"]: UNMANAGED
            if rows[request["path"]].get("unmanaged")
            else rows[request["path"]].get("error")
            for request in requests
        }
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        return dict.fromkeys(
            (request["path"] for request in requests),
            f"PM2 log handoff failed: {type(exc).__name__}",
        )


class Pm2Handoff:
    def __init__(self, root=ROOT):
        self.root = Path(root)
        self.held = {}

    def __call__(self, requests):
        now = time.monotonic()
        self.held = {path: entry for path, entry in self.held.items() if entry[0] > now}
        due = [request for request in requests if request["path"] not in self.held]
        outcomes = request_rotation(self.root, due) if due else {}
        for path, outcome in outcomes.items():
            if outcome:
                wait = UNMANAGED_SECONDS if outcome == UNMANAGED else RETRY_SECONDS
                self.held[path] = (now + wait, outcome)
        return {
            request["path"]: self.held[request["path"]][1]
            if request["path"] in self.held
            else outcomes[request["path"]]
            for request in requests
        }
