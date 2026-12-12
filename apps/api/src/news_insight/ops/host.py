"""Host health the containers cannot see (2026-10-08): macOS memory, swap and free disk, and the
local Qwen.

The Mac ran out of memory twice (10-05 jetsam, 10-06 the Docker VM died) and the console said
nothing. Its disk holds Docker.raw, so a full Mac disk stops the Docker VM too (2026-10-17: 5%
free after the VM disk itself filled). The host card job (`scripts/dev.sh cards`, every 10 min)
records a snapshot in Redis; the API shows it on the dashboard and the ops check warns from it.
"""

import json
import re
import shutil
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import redis

KEY = "ops:host"
TTL_SECONDS = 3600
STALE = timedelta(minutes=30)
SWAP = re.compile(r"total = ([\d.]+)M\s+used = ([\d.]+)M")
FREE = re.compile(r"free percentage: (\d+)%")
Runner = Callable[..., subprocess.CompletedProcess[str]]


def _run(runner: Runner, args: list[str]) -> str:
    try:
        return runner(args, capture_output=True, text=True, timeout=30, check=False).stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def collect(
    *,
    lm_url: str | None,
    lm_model: str,
    now: datetime,
    runner: Runner = subprocess.run,
    http: Callable[[str], Any] | None = None,
    disk_usage: Callable[[Path], Any] = shutil.disk_usage,
) -> dict[str, Any]:
    snapshot: dict[str, Any] = {"captured_at": now.isoformat()}
    if match := SWAP.search(_run(runner, ["sysctl", "-n", "vm.swapusage"])):
        snapshot["swap_total_mb"] = round(float(match[1]))
        snapshot["swap_used_mb"] = round(float(match[2]))
    if match := FREE.search(_run(runner, ["memory_pressure"])):
        snapshot["memory_free_pct"] = int(match[1])
    try:
        # home is on the APFS Data volume, next to Docker.raw; "/" is the read-only system volume
        usage = disk_usage(Path.home())
        snapshot["disk_total_bytes"], snapshot["disk_free_bytes"] = usage.total, usage.free
    except OSError:
        pass
    if lm_url is None:  # local models are off: no Qwen state to report
        return snapshot
    get = http or (lambda url: httpx.get(url, timeout=5).json())
    try:
        # every instance of the model: a reload while another was loading gets an identifier
        # like "qwen/qwen3.8-27b:2", and requests for the plain name still reach it (2026-10-08)
        instances = [
            m
            for m in get(f"{lm_url.rstrip('/')}/api/v0/models").get("data", [])
            if m.get("id") == lm_model or str(m.get("id", "")).startswith(f"{lm_model}:")
        ]
        loaded = [m for m in instances if m.get("state") == "loaded"]
        chosen = loaded[0] if loaded else (instances[0] if instances else {})
        snapshot["qwen"] = {
            "model": lm_model,
            "state": chosen.get("state", "missing"),
            "context": chosen.get("loaded_context_length"),
            "instances": len(loaded),
        }
    except (httpx.HTTPError, ValueError, AttributeError):
        snapshot["qwen"] = {"model": lm_model, "state": "unreachable", "context": None}
    return snapshot


def save(client: redis.Redis, snapshot: dict[str, Any]) -> None:
    client.set(KEY, json.dumps(snapshot), ex=TTL_SECONDS)


def load(client: redis.Redis, *, now: datetime) -> dict[str, Any] | None:
    """The latest snapshot with `stale` set when the host job has not reported for 30 minutes."""
    try:
        raw = client.get(KEY)
    except redis.RedisError:
        return None
    if not raw:
        return None
    snapshot: dict[str, Any] = json.loads(raw)  # type: ignore[arg-type]
    captured = datetime.fromisoformat(snapshot["captured_at"]).astimezone(UTC)
    snapshot["stale"] = now - captured > STALE
    return snapshot


def swap_ratio(snapshot: dict[str, Any]) -> float | None:
    total, used = snapshot.get("swap_total_mb"), snapshot.get("swap_used_mb")
    return used / total if total and used is not None else None
