import copy
import json
from pathlib import Path

RETAIN_ARCHIVES = 5


def rotation_defaults(maximum):
    return {"rotate_bytes": max(1, maximum * 4 // 5), "retain_archives": RETAIN_ARCHIVES}


def validate(config):
    limits = [
        config[k]
        for k in ("cleanup_target_bytes", "cleanup_trigger_bytes", "aggregate_limit_bytes")
    ]
    if not (0 < limits[0] < limits[1] < limits[2]):
        raise ValueError("Require target < trigger < total budget")
    if not (0 < config["active_tail_bytes"] <= config["max_active_file_bytes"] < limits[0]):
        raise ValueError("Invalid active-file limits")
    if not 1 <= config["interval_seconds"] <= 60:
        raise ValueError("Invalid polling interval")
    if not 0 < config["rotate_bytes"] <= config["max_active_file_bytes"]:
        raise ValueError("Invalid rotation size")
    if not 1 <= config["retain_archives"] <= 100:
        raise ValueError("Invalid archive retention")
    return config


def load(path):
    return validate(json.loads(Path(path).read_text(encoding="utf-8-sig")))


def upgrade(root):
    root = Path(root).resolve()
    path = root / "log_management.config.json"
    current = json.loads(path.read_text(encoding="utf-8-sig"))
    upgraded = copy.deepcopy(current)
    for key, value in rotation_defaults(upgraded["max_active_file_bytes"]).items():
        upgraded.setdefault(key, value)
    pm2_logs = (root / ".pm2/logs").resolve()
    covered = False
    for scope in upgraded["scopes"]:
        matches = (root / scope["directory"]).resolve() == pm2_logs
        covered = covered or matches
        scope.setdefault("rotate", matches)
    if not covered:
        upgraded["scopes"].append(
            {"directory": str(pm2_logs), "include_transcripts": False, "rotate": True}
        )
    validate(upgraded)
    if upgraded == current:
        return False
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(upgraded, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    return True
