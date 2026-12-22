import json
import os
from pathlib import Path
from typing import Any
from collections.abc import Iterable

ROOT = Path(__file__).resolve().parent
IMPORT_FILES = ("bridge_config.json", "local_settings.json", "public_context.md")
IMPORT_JOURNAL = ".botbridge-memory/control-import.json"


def recover_interrupted_import(root: str | Path = ROOT) -> None:
    if (Path(root) / IMPORT_JOURNAL).exists():
        from bridge_control_journal import recover

        recover(Path(root))


def config_path(root: str | Path = ROOT) -> Path:
    root = Path(root)
    override = os.environ.get("BOTBRIDGE_CONFIG_FILE") if root.resolve() == ROOT else None
    return Path(override) if override else root / "bridge_config.json"


def read_identity_config() -> Any:
    recover_interrupted_import()
    path = config_path()
    if not path.is_file():
        raise RuntimeError(
            "Run initialize.py to create ignored local configuration before launching bots"
        )
    config = json.loads(path.read_text(encoding="utf-8"))
    identity_ids(config)
    return config


def local_settings() -> Any:
    recover_interrupted_import()
    path = ROOT / "local_settings.json"
    if not path.is_file():
        path = ROOT / "local_settings.example.json"
    return json.loads(path.read_text(encoding="utf-8"))


def local_path(key: str) -> Path:
    path = Path(local_settings()[key]).expanduser()
    return path if path.is_absolute() else ROOT / path


def identity_ids(config: dict[str, Any]) -> list[int]:
    ids = [config["bot_ids"][key] for key in ("codex", "antigravity", "claude")]
    if len(set(ids)) != 3 or any(type(i) is not int or i <= 0 for i in ids):
        raise ValueError("Configure three distinct numeric bot IDs")
    return ids


def validate_runtime_config(
    config: dict[str, Any], launch_ids: Iterable[int] | None = None
) -> dict[str, Any]:
    config = dict(config)
    ids = identity_ids(config)
    identities = set(ids) if launch_ids is None else set(launch_ids)
    for key, default in {
        "user_requests_per_minute": 6,
        "bot_requests_per_minute": 30,
        "bot_requests_per_day": 200,
    }.items():
        config.setdefault(key, default)
        if type(config[key]) is not int or not 1 <= config[key] <= 10000:
            raise ValueError(f"Invalid request limit: {key}")
    if type(config.get("allow_work", False)) is not bool:
        raise ValueError("allow_work must be a Boolean")
    collaboration = config.get("collaboration", {"phase1": False})
    if (
        not isinstance(collaboration, dict)
        or not {"phase1"}
        <= set(collaboration)
        <= {"phase1", "usage_ttl_seconds", "delivery_window_seconds"}
        or type(collaboration["phase1"]) is not bool
    ):
        raise ValueError(
            "collaboration must contain the Boolean phase1 and optionally usage_ttl_seconds "
            "and delivery_window_seconds"
        )
    collaboration = {"usage_ttl_seconds": 600, "delivery_window_seconds": 120, **collaboration}
    if (
        type(collaboration["usage_ttl_seconds"]) is not int
        or not 60 <= collaboration["usage_ttl_seconds"] <= 86400
    ):
        raise ValueError("usage_ttl_seconds must be an integer from 60 to 86400")
    if (
        type(collaboration["delivery_window_seconds"]) is not int
        or not 30 <= collaboration["delivery_window_seconds"] <= 300
    ):
        raise ValueError("delivery_window_seconds must be an integer from 30 to 300")
    config["collaboration"] = collaboration
    if set(ids) != identities:
        raise ValueError(
            "Bot identities differ from the launch configuration; restart after changes"
        )
    if not isinstance(config["owner_id"], int) or config["owner_id"] <= 0:
        raise ValueError("Configure a numeric owner ID")
    if not isinstance(config["channel_id"], int) or config["channel_id"] <= 0:
        raise ValueError("Configure a numeric channel ID")
    if not config.get("allowed_user_ids") or any(
        not isinstance(i, int) or i <= 0 for i in config["allowed_user_ids"]
    ):
        raise ValueError("Configure a nonempty trusted-user allowlist")
    ids = config["enabled_bots"]
    if len(ids) != len(set(ids)) or not ids or any(i not in identities for i in ids):
        raise ValueError("Invalid enabled roster")
    for key in (
        "queue_capacity",
        "queue_wait_seconds",
        "request_seconds",
        "total_request_seconds",
        "send_seconds",
        "handoff_seconds",
        "history_messages",
        "history_chars",
    ):
        if not isinstance(config[key], int) or config[key] <= 0:
            raise ValueError(f"Invalid setting: {key}")
    if not 1 <= config["max_turns"] <= 15:
        raise ValueError("Invalid maximum turns")
    return config
