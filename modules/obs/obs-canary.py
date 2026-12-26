#!/usr/bin/env python3
"""Emit one hourly synthetic `canary` JSON event after dialing the canary target.

Triggered by `obs-canary.timer` -> `obs-canary.service` (SyslogIdentifier=obs-canary)
so Vector's journald source ships it to the store alongside the matching `conn`
event from the host's proxy.

Contract reference: modules/obs/contract.md § 4.14.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def get_boot_id() -> str:
    env_b = os.environ.get("OBS_BOOT_ID", "").strip().lower()
    if env_b:
        return env_b
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip().lower()
    except Exception:
        return "00000000-0000-4000-8000-000000000000"


def dial_target(host: str, port: int, timeout: float = 5.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def build_canary_event(
    *,
    host: str,
    host_class: str,
    boot_id: str,
    target_host: str,
    target_port: int,
    dial_ok: bool,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    hour_slug = now.strftime("%Y%m%d%H")
    hour_utc = now.strftime("%Y-%m-%dT%H:00:00Z")
    time_utc = now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    canary_id = f"canary-{host}-{hour_slug}"
    canonical = f"v1|canary|{host}|{boot_id}|{hour_utc}"
    event_id = "v1:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
    ok_str = "true" if dial_ok else "false"
    msg = f"canary {canary_id} -> {target_host}:{target_port} ok={ok_str}"[:512]

    return {
        "schema_v": 1,
        "_time": time_utc,
        "_msg": msg,
        "event_id": event_id,
        "host": host,
        "class": host_class,
        "stream": "canary",
        "boot_id": boot_id,
        "canary_id": canary_id,
        "target_host": target_host.lower(),
        "target_port": int(target_port),
        "dial_ok": bool(dial_ok),
    }


def resolve_host() -> str:
    if os.environ.get("OBS_HOST_FROM_HOSTNAME") == "1" or not os.environ.get("OBS_HOST", "").strip():
        try:
            h = Path("/proc/sys/kernel/hostname").read_text(encoding="utf-8").strip()
            if h:
                return h
        except Exception:
            pass
        h = socket.gethostname().strip()
        if h:
            return h
    return os.environ.get("OBS_HOST", "unknown").strip() or "unknown"


def main() -> int:
    host = resolve_host()
    host_class = os.environ.get("OBS_CLASS", "desk")
    boot_id = get_boot_id()
    target_host = os.environ.get("OBS_CANARY_TARGET_HOST", "obs-canary.0xdao.app").lower()
    target_port = int(os.environ.get("OBS_CANARY_TARGET_PORT", "443"))
    timeout = float(os.environ.get("OBS_CANARY_TIMEOUT_SECS", "5"))

    ok = dial_target(target_host, target_port, timeout=timeout)
    event = build_canary_event(
        host=host,
        host_class=host_class,
        boot_id=boot_id,
        target_host=target_host,
        target_port=target_port,
        dial_ok=ok,
    )
    sys.stdout.write(json.dumps(event, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
