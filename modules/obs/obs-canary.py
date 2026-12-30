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
import ssl
import sys
import threading
import time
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


# Reserve headroom below systemd TimeoutStartSec=30s so a slow/hung DNS lookup
# or 6+ blackholed A/AAAA addresses never prevent emitting `dial_ok=false`.
_MAX_PROBE_BUDGET_SECS = 25.0


def _remaining(deadline: float) -> float:
    return deadline - time.monotonic()


def _resolve_addrinfo(
    host: str,
    port: int,
    family: int,
    socktype: int,
    deadline: float,
) -> list[Any]:
    """Bound synchronous `socket.getaddrinfo` to `deadline` via a daemon thread."""
    rem = _remaining(deadline)
    if rem <= 0:
        raise TimeoutError(f"timed out resolving {host}:{port}")
    result: list[Any] = []
    err_box: list[BaseException] = []
    done = threading.Event()

    def _worker() -> None:
        try:
            result.extend(socket.getaddrinfo(host, port, family, socktype))
        except BaseException as exc:  # noqa: BLE001
            err_box.append(exc)
        finally:
            done.set()

    worker = threading.Thread(target=_worker, name="obs-canary-dns", daemon=True)
    worker.start()
    if not done.wait(timeout=rem):
        raise TimeoutError(f"timed out resolving {host}:{port}")
    if err_box:
        err = err_box[0]
        if isinstance(err, OSError):
            raise err
        raise OSError(f"DNS resolution error for {host}:{port}: {err}")
    return result


def _connect_tcp(
    host: str,
    port: int,
    timeout: float,
    *,
    ipv4_only: bool = False,
    deadline: float | None = None,
) -> socket.socket:
    eff_deadline = deadline if deadline is not None else (time.monotonic() + max(0.05, timeout))
    family = socket.AF_INET if ipv4_only else socket.AF_UNSPEC
    infos = _resolve_addrinfo(host, port, family, socket.SOCK_STREAM, eff_deadline)
    last_err: OSError | None = None
    total_addrs = len(infos)
    for idx, (af, socktype, proto, _, sa) in enumerate(infos):
        rem = _remaining(eff_deadline)
        if rem <= 0:
            raise TimeoutError(f"timed out connecting to {host}:{port}")
        remaining_addrs = total_addrs - idx
        per_addr = rem / remaining_addrs if remaining_addrs > 1 else rem
        s: socket.socket | None = None
        try:
            s = socket.socket(af, socktype, proto)
            s.settimeout(per_addr)
            s.connect(sa)
            return s
        except OSError as exc:
            last_err = exc
            if s is not None:
                s.close()
    raise last_err or OSError(f"no {'IPv4 ' if ipv4_only else ''}address for {host}:{port}")


def dial_target(
    host: str,
    port: int,
    timeout: float = 5.0,
    *,
    ipv4_only: bool = False,
    use_tls: bool | None = None,
) -> bool:
    if use_tls is None:
        use_tls = int(port) == 443
    deadline = time.monotonic() + max(0.05, timeout)
    try:
        rem = _remaining(deadline)
        if rem <= 0:
            return False
        with _connect_tcp(host, port, rem, ipv4_only=ipv4_only, deadline=deadline) as sock:
            if use_tls:
                if _remaining(deadline) <= 0:
                    return False
                ctx = ssl.create_default_context()
                rem = _remaining(deadline)
                if rem <= 0:
                    return False
                sock.settimeout(rem)
                with ctx.wrap_socket(sock, server_hostname=host):
                    return True
            return True
    except (OSError, ssl.SSLError):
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
    timeout = min(max(0.05, float(os.environ.get("OBS_CANARY_TIMEOUT_SECS", "5"))), _MAX_PROBE_BUDGET_SECS)
    total_deadline = time.monotonic() + _MAX_PROBE_BUDGET_SECS

    tls_env = os.environ.get("OBS_CANARY_TLS", "").strip()
    use_tls = (tls_env == "1") if tls_env in ("0", "1") else (target_port == 443)
    ipv4_only = os.environ.get("OBS_CANARY_IPV4_ONLY", "").strip() == "1"

    rem_budget = _remaining(total_deadline)
    if rem_budget <= 0:
        ok = False
    else:
        ok = dial_target(
            target_host,
            target_port,
            timeout=min(timeout, rem_budget),
            ipv4_only=ipv4_only,
            use_tls=use_tls,
        )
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
