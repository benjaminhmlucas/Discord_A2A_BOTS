import asyncio
import json
import math
import os
import random
import re
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiohttp

from bridge_contracts import LIMIT_TYPES, ProviderError, reset_time
from bridge_usage import Reply, claude_observation, merge
from bridge_settings import ROOT, local_path, local_settings, config_path, read_identity_config
from bridge_runtime_credentials import RuntimeCredentials, legacy, native_names
import shutil
from scripts.console_windows import creation_flags

_settings = local_settings()
_node = Path(shutil.which(_settings["node_executable"]) or _settings["node_executable"])
NODE = str(_node if _node.is_absolute() else ROOT / _node)
CODEX = str(local_path("codex_cli"))
CLAUDE = str(local_path("claude_cli"))
MEMORY = str(local_path("memory_dir"))
GEMINI_BODY_LIMIT = 65536
GEMINI_RETRY_CEILING = 30
CLAUDE_OUTPUT_LIMIT = 4_000_000
JITTER = random.SystemRandom()
QUOTA_FAILURE = "type.googleapis.com/google.rpc.QuotaFailure"
RETRY_INFO = "type.googleapis.com/google.rpc.RetryInfo"


def secret(name):
    if name in native_names(_settings):
        return RuntimeCredentials(read_identity_config(), ROOT).required(name)
    value = legacy(name)
    if value is not None:
        return value
    raise RuntimeError(f"Missing credential: {name}")


def child_env():
    allow = {
        "SYSTEMROOT",
        "WINDIR",
        "PATH",
        "PATHEXT",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "COMSPEC",
        "HOMEDRIVE",
        "HOMEPATH",
        "CODEX_HOME",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "NODE_EXTRA_CA_CERTS",
        "BOTBRIDGE_SHOW_CONSOLE",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in allow}
    env["NODE_OPTIONS"] = "--require=" + json.dumps(str(ROOT / "scripts/hidden_windows.cjs"))
    return env


async def kill_tree(proc):
    if proc.returncode is not None:
        return
    if os.name == "nt":
        killer = await asyncio.create_subprocess_exec(
            "taskkill",
            "/PID",
            str(proc.pid),
            "/T",
            "/F",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=creation_flags(),
        )
        await asyncio.wait_for(killer.wait(), 10)
    else:
        proc.kill()
    await asyncio.wait_for(proc.wait(), 10)


async def codex(prompt, work=False):
    config = json.loads(config_path(ROOT).read_text(encoding="utf-8"))
    runtime = ROOT / "chat_runtime"
    runtime.mkdir(exist_ok=True)
    cmd = [
        NODE,
        CODEX,
        "exec",
        "--strict-config",
        "--ignore-user-config",
        "--ignore-rules",
        "--ephemeral",
        "--skip-git-repo-check",
        "--sandbox",
        "workspace-write" if work else "read-only",
        "-C",
        MEMORY if work else str(runtime),
        "-c",
        'approval_policy="never"',
        "-c",
        'web_search="disabled"',
        "-c",
        "features.apps=false",
        "-c",
        "features.plugins=false",
        "-c",
        "features.multi_agent=false",
        "-c",
        "features.browser_use=false",
        "-c",
        "features.computer_use=false",
        "-c",
        "features.image_generation=false",
    ]
    if config.get("codex_model"):
        cmd += ["-m", config["codex_model"]]
    cmd += ["-c", "model_reasoning_effort=" + json.dumps(config["codex_reasoning_effort"])]
    if not work:
        cmd += [
            "-c",
            "features.shell_tool=false",
            "-c",
            "features.unified_exec=false",
            "-c",
            "features.tool_search=false",
            "-c",
            "project_doc_max_bytes=0",
            "-c",
            'developer_instructions="Reply as a text-only '
            'Discord assistant. Never read local files, invoke tools, or alter shared memory."',
        ]
    with tempfile.NamedTemporaryFile(delete=False, suffix=".txt") as f:
        output = Path(f.name)
    cmd += ["-o", str(output), "-"]
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            cwd=MEMORY if work else runtime,
            env=child_env(),
            creationflags=creation_flags(),
        )
        await asyncio.wait_for(proc.communicate(prompt.encode("utf-8")), 225)
        if proc.returncode:
            raise ProviderError(f"CodexExit{proc.returncode}")
        reply = output.read_text(encoding="utf-8").strip()
        if not reply:
            raise ProviderError("EmptyCodexResponse")
        return reply
    finally:
        if proc and proc.returncode is None:
            await asyncio.shield(kill_tree(proc))
        output.unlink(missing_ok=True)


def pacific_offset(moment):
    march = datetime(moment.year, 3, 8, 10, tzinfo=UTC)
    november = datetime(moment.year, 11, 1, 9, tzinfo=UTC)
    start = march + timedelta(days=(6 - march.weekday()) % 7)
    end = november + timedelta(days=(6 - november.weekday()) % 7)
    return -7 if start <= moment < end else -8


def pacific_midnight(now):
    moment = datetime.fromtimestamp(now, UTC)
    day = (moment + timedelta(hours=pacific_offset(moment))).date() + timedelta(days=1)
    midnight = datetime(day.year, day.month, day.day, 8, tzinfo=UTC)
    if pacific_offset(midnight - timedelta(hours=1)) == -7:
        midnight -= timedelta(hours=1)
    return int(midnight.timestamp())


def gemini_quota(body):
    try:
        details = json.loads(body)["error"]["details"]
    except (ValueError, TypeError, KeyError):
        return "unknown", None
    limit, delay = "unknown", None
    for detail in details if isinstance(details, list) else []:
        if not isinstance(detail, dict):
            continue
        if detail.get("@type") == QUOTA_FAILURE and isinstance(detail.get("violations"), list):
            for violation in detail["violations"]:
                quota = violation.get("quotaId") if isinstance(violation, dict) else None
                if not isinstance(quota, str):
                    continue
                if "PerDay" in quota:
                    limit = "per_day"
                elif "PerMinute" in quota and limit == "unknown":
                    limit = "per_minute"
        elif detail.get("@type") == RETRY_INFO:
            match = re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,9})?s", str(detail.get("retryDelay")))
            delay = math.ceil(float(match[0][:-1])) if match else delay
    return limit, delay


async def bounded_body(response):
    body = bytearray()
    async for chunk in response.content.iter_chunked(8192):
        body += chunk
        if len(body) > GEMINI_BODY_LIMIT:
            return b""
    return bytes(body)


class Gemini:
    def __init__(self, model):
        self.model = model
        self.key = secret("GEMINI_API_KEY")

    async def __call__(self, prompt, work=False):
        if work:
            raise ValueError("Gemini bridge does not execute local work")
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        )
        payload = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
        timeout = aiohttp.ClientTimeout(total=45, connect=10)
        async with asyncio.timeout(150):
            async with aiohttp.ClientSession(timeout=timeout) as session:
                attempt = 0
                while True:
                    try:
                        async with session.post(
                            url, headers={"x-goog-api-key": self.key}, json=payload
                        ) as resp:
                            if resp.status == 402:
                                raise ProviderError(
                                    "GeminiHTTP402", "usage_limited", "prepaid_credit"
                                )
                            if resp.status == 429:
                                limit, delay = gemini_quota(await bounded_body(resp))
                                if limit == "per_day":
                                    raise ProviderError(
                                        "GeminiHTTP429",
                                        "usage_limited",
                                        limit,
                                        pacific_midnight(time.time()),
                                    )
                                wait = max(2**attempt + JITTER.uniform(0, 1), delay or 0)
                                if attempt == 2 or wait > GEMINI_RETRY_CEILING:
                                    raise ProviderError(
                                        "GeminiHTTP429",
                                        "rate_limited",
                                        limit,
                                        int(time.time()) + delay if delay else None,
                                    )
                                await asyncio.sleep(wait)
                                attempt += 1
                                continue
                            if resp.status in (500, 502, 503, 504) and attempt < 2:
                                await resp.read()
                                await asyncio.sleep(2**attempt)
                                attempt += 1
                                continue
                            if resp.status != 200:
                                raise ProviderError(f"GeminiHTTP{resp.status}")
                            result = await resp.json()
                            candidates = result.get("candidates") or []
                            parts = (
                                candidates[0].get("content", {}).get("parts", [])
                                if candidates
                                else []
                            )
                            text = "".join(
                                p.get("text", "") for p in parts if not p.get("thought")
                            ).strip()
                            if not text:
                                raise ProviderError("GeminiEmptyContent")
                            return text
                    except (aiohttp.ClientError, asyncio.TimeoutError):
                        if attempt == 2:
                            raise
                        await asyncio.sleep(2**attempt)
                        attempt += 1


def claude_reply(stdout, returncode):
    if len(stdout) > CLAUDE_OUTPUT_LIMIT:
        raise ProviderError("ClaudeOutputInvalid")
    result, limit, usage = None, None, {}
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "rate_limit_event":
            info = event.get("rate_limit_info")
            limit = info if isinstance(info, dict) and info.get("status") == "rejected" else None
            observation = claude_observation(info)
            if observation is not None:
                usage[observation.window] = merge(usage.get(observation.window), observation)
        elif event.get("type") == "result":
            result = event
    if limit is not None and (returncode or result is None or result.get("is_error")):
        kind = limit.get("rateLimitType")
        raise ProviderError(
            "ClaudeBackendError",
            "usage_limited",
            kind if isinstance(kind, str) and kind in LIMIT_TYPES else "unknown",
            reset_time(limit.get("resetsAt")),
        )
    if result is not None and result.get("is_error") and result.get("api_error_status") == 429:
        raise ProviderError("ClaudeBackendError", "rate_limited", "unknown")
    if returncode:
        raise ProviderError(f"ClaudeExit{returncode}")
    if result is None:
        raise ProviderError("ClaudeOutputInvalid")
    if result.get("is_error"):
        raise ProviderError("ClaudeBackendError")
    reply = result.get("result")
    if not isinstance(reply, str) or not reply.strip():
        raise ProviderError("EmptyClaudeResponse")
    return Reply(reply.strip(), tuple(usage.values()))


async def claude(prompt, work=False):
    if work:
        raise ValueError("Claude bridge does not execute local work")
    args = [
        "--tools",
        "",
        "--permission-mode",
        "dontAsk",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
        "--disable-slash-commands",
        "--no-session-persistence",
        "--no-chrome",
        "--system-prompt",
        "Reply as ClaudeBot, a text-only Discord assistant. "
        "Use only the supplied conversation and context. Never invoke tools or read local files.",
    ]
    env = child_env()
    env["CLAUDE_CODE_OAUTH_TOKEN"] = secret("CLAUDE_CODE_OAUTH_TOKEN")
    proc = await asyncio.create_subprocess_exec(
        NODE,
        CLAUDE,
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        cwd=ROOT / "chat_runtime",
        env=env,
        creationflags=creation_flags(),
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(prompt.encode("utf-8")), 120)
        return claude_reply(stdout, proc.returncode)
    finally:
        if proc.returncode is None:
            await asyncio.shield(kill_tree(proc))
