#!/usr/bin/env python3
"""Emit one contract-compliant `hb` (heartbeat) JSON event per interval.

Invoked by Vector's `exec` source on a 60s schedule (configurable via
OBS_HB_INTERVAL_SECS). Statelessly scrapes Vector's local Prometheus exporter
for cumulative per-run counters, reports factual journal state (`journals[]`:
`{journal, oldest, cursor, start}` with explicit JSON null when empty or
unreadable), probes the oldest local audit timestamp, reads host NTP clock
offset, and prints one NDJSON `hb` line to stdout.

Also supports `--read-starts`, invoked once by `vectorLaunch` before `exec`
to export `OBS_JOURNAL_STARTS` in the process environment with zero state
written on disk.

Contract reference: modules/obs/contract.md § 4.13, § 6.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROM_LINE_RE = re.compile(
    r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|NaN|[+-]?Inf)(?:\s+[+-]?\d+)?$'
)
LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"\\])*)"')
CURSOR_T_RE = re.compile(r"(?:^|;)t=([0-9a-fA-F]+)(?:;|$)")
RFC3339_UTC_Z_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?Z$")

# Overall script wall-clock budget (clamped below OBS_HB_INTERVAL_SECS).
DEFAULT_DEADLINE_SECS = 40.0
PER_JOURNALCTL_TIMEOUT_SECS = 15.0
MAX_AUDIT_SCAN_LINES = 64
MAX_AUDIT_LINE_BYTES = 65536
# Max realtime timestamp in microseconds representable by datetime (9999-12-31T23:59:59.999999Z).
MAX_REALTIME_US = 253_402_300_799_999_999

# Active filter/route/lua/reduce transform component IDs in mk-shipper-config.nix.
# Only intentional drops from these components are benign; source drops (e.g.
# file_audit lines exceeding max_line_bytes), sink drops, ship_seq, and hb_route
# count in hb.discards (R4-12).
BENIGN_INTENTIONAL_DROP_COMPONENTS = frozenset(
    {
        "system_route",
        "proxy_ns_route",
        "proxy_route",
        "proxy_dns_cache",
        "proxy_dial_err_corr",
        "proxy_dial_err_corr_route",
        "proxy_reduce",
        "conn_route",
        "auth_route",
        "kfw_route",
        "guest_route",
        "audit_route",
        "suppressed_keep",
        "canary_route",
        "outbound_guard",
        "prom_internal_filter",
    }
)

# Metric families consumed by build_hb_event / _has_store_metrics. Any
# unparseable or non-finite sample in one of these families sets counters_unread (R4-8).
READ_METRIC_FAMILIES = frozenset(
    {
        "obs_input_parsed_total",
        "obs_input_dropped_expected_total",
        "obs_input_rejected_total",
        "obs_journald_suppressed_total",
        "obs_connlog_dropped_total",
        "obs_connlog_errors_total",
        "obs_structured_text_opens_total",
        "obs_structured_text_dial_errors_total",
        "obs_structured_native_opens_total",
        "vector_buffer_byte_size",
        "vector_buffer_size_bytes",
        "vector_buffer_max_byte_size",
        "vector_buffer_max_size_bytes",
        "vector_buffer_size_events",
        "vector_buffer_events",
        "vector_component_sent_events_total",
        "vector_component_received_events_total",
        "vector_component_discarded_events_total",
        "vector_component_errors_total",
        "vector_buffer_discarded_events_total",
        "vector_buffer_corrupted_events_total",
    }
)

# Metric families that require specific non-empty label dimensions so a missing
# label never silently drops counter attribution.
REQUIRED_METRIC_LABELS: dict[str, tuple[str, ...]] = {
    "obs_input_parsed_total": ("source",),
    "obs_input_dropped_expected_total": ("source",),
    "obs_input_rejected_total": ("source",),
    "obs_structured_text_opens_total": ("source",),
    "obs_structured_text_dial_errors_total": ("source",),
    "obs_structured_native_opens_total": ("source",),
}


def _compact_diag(text: str, max_len: int = 120) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3] + "..."


def _remaining_timeout(deadline: float | None, cap: float) -> float:
    if deadline is None:
        return cap
    return min(cap, deadline - time.monotonic())


def us_to_utc_z(rt_us: int) -> str:
    """Convert Unix epoch microseconds to RFC 3339 UTC Z string."""
    sec, rem_us = divmod(rt_us, 1_000_000)
    dt = datetime.fromtimestamp(sec, tz=timezone.utc)
    if rem_us:
        return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{rem_us:06d}Z"
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_cursor_us(cursor: str) -> int | None:
    """Extract realtime timestamp (microseconds) from a systemd journal cursor's `t=<hex>` field."""
    m = CURSOR_T_RE.search(cursor.strip())
    if not m:
        return None
    try:
        val = int(m.group(1), 16)
    except ValueError:
        return None
    if val < 0 or val > MAX_REALTIME_US:
        return None
    return val


def read_checkpoint_cursor_utc(ckpt_path: Path) -> tuple[str | None, str | None]:
    """Read a Vector journald checkpoint cursor file and return (utc_z_or_none, error_or_none).

    Missing, empty, unreadable, or malformed checkpoint files return None for
    the timestamp (never fabricating a timestamp).
    """
    try:
        cursor_text = ckpt_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None, None
    except (OSError, UnicodeError) as exc:
        return None, f"ckpt_read:{type(exc).__name__}"
    if not cursor_text:
        return None, "ckpt_empty"
    cursor_us = parse_cursor_us(cursor_text)
    if cursor_us is None:
        return None, "ckpt_invalid_cursor"
    return us_to_utc_z(cursor_us), None


def _validate_read_samples(
    samples: list[tuple[str, dict[str, str], float]],
) -> str:
    """Validate consumed metric samples (non-finite, negative, required labels)."""
    for name, labels, val in samples:
        if name not in READ_METRIC_FAMILIES:
            continue
        if not math.isfinite(val):
            return f"prom_non_finite:{name}"
        if val < 0:
            return f"prom_negative_value:{name}"
        for req_k in REQUIRED_METRIC_LABELS.get(name, ()):
            if not labels.get(req_k):
                return f"prom_missing_label:{name}:{req_k}"
    return ""


def parse_prometheus_checked(
    text: str,
) -> tuple[list[tuple[str, dict[str, str], float]], str]:
    """Parse Prometheus exposition text, rejecting malformed/non-finite/negative/dup-label/missing-label samples on read families."""
    samples: list[tuple[str, dict[str, str], float]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        head = line.split("{", 1)[0].split(None, 1)[0]
        is_read_family = head in READ_METRIC_FAMILIES
        m = PROM_LINE_RE.match(line)
        if not m:
            if is_read_family:
                return [], f"prom_bad_line:{head}"
            continue
        name, label_str, val_str = m.group(1), m.group(2) or "", m.group(3)
        try:
            val = float(val_str)
        except ValueError:
            if name in READ_METRIC_FAMILIES:
                return [], f"prom_bad_value:{name}"
            continue
        if not math.isfinite(val):
            if name in READ_METRIC_FAMILIES:
                return [], f"prom_non_finite:{name}"
            continue
        if val < 0:
            if name in READ_METRIC_FAMILIES:
                return [], f"prom_negative_value:{name}"
            continue
        labels: dict[str, str] = {}
        label_err = False
        if label_str:
            pos = 0
            n_len = len(label_str)
            expect_comma = False
            while pos < n_len:
                while pos < n_len and label_str[pos] in " \t":
                    pos += 1
                if pos >= n_len:
                    break
                if expect_comma:
                    if label_str[pos] != ",":
                        if name in READ_METRIC_FAMILIES:
                            return [], f"prom_bad_labels:{name}"
                        label_err = True
                        break
                    pos += 1
                    while pos < n_len and label_str[pos] in " \t":
                        pos += 1
                    if pos >= n_len:
                        break
                lm = LABEL_RE.match(label_str, pos)
                if not lm:
                    if name in READ_METRIC_FAMILIES:
                        return [], f"prom_bad_labels:{name}"
                    label_err = True
                    break
                k = lm.group(1)
                if k in labels:
                    if name in READ_METRIC_FAMILIES:
                        return [], f"prom_dup_label:{name}:{k}"
                    label_err = True
                    break
                v = lm.group(2).replace('\\"', '"').replace("\\\\", "\\")
                labels[k] = v
                pos = lm.end()
                expect_comma = True
        if label_err:
            continue
        if name in READ_METRIC_FAMILIES:
            for req_k in REQUIRED_METRIC_LABELS.get(name, ()):
                if not labels.get(req_k):
                    return [], f"prom_missing_label:{name}:{req_k}"
        samples.append((name, labels, val))
    return samples, ""


def parse_prometheus(text: str) -> list[tuple[str, dict[str, str], float]]:
    samples, _err = parse_prometheus_checked(text)
    return samples


def scrape_metrics(
    url: str,
    timeout: float = 3.0,
) -> tuple[list[tuple[str, dict[str, str], float]], bool, str]:
    """Scrape Vector's local Prometheus endpoint (single-shot, no retry).

    Returns (samples, ok, error_detail). `error_detail` is empty on success.
    """
    if not url:
        return [], False, "empty_metrics_url"
    if timeout <= 0.05:
        return [], False, "metrics_deadline"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "obs-hb-emit/1"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                return [], False, f"http_{status}"
            body = resp.read().decode("utf-8", errors="replace")
        samples, parse_err = parse_prometheus_checked(body)
        if parse_err:
            return [], False, parse_err
        return samples, True, ""
    except Exception as exc:
        return [], False, f"{type(exc).__name__}:{_compact_diag(str(exc), 80)}"


def dedupe_journal_probes(
    probes: list[dict[str, Any]],
) -> tuple[list[dict[str, str | None]], str | None]:
    """Normalize probe dicts and deduplicate by (checkpoint_dir, namespace)."""
    out: list[dict[str, str | None]] = []
    seen: set[tuple[str, str]] = set()
    err: str | None = None
    for item in probes:
        if not isinstance(item, dict):
            err = err or "journal_probes_invalid_entry"
            continue
        ckpt_dir = str(item.get("checkpoint_dir", "")).strip()
        label = str(item.get("journal") or "").strip()
        raw_ns = item.get("namespace")
        ns: str | None = raw_ns.strip() if isinstance(raw_ns, str) and raw_ns.strip() else None
        if not ckpt_dir or not label:
            err = err or "journal_probes_invalid_entry"
            continue
        key = (ckpt_dir, ns or "")
        if key in seen:
            continue
        seen.add(key)
        out.append({"journal": label, "checkpoint_dir": ckpt_dir, "namespace": ns})
    return out, err


def parse_journal_probes(raw_json: str) -> tuple[list[dict[str, str | None]], str | None]:
    """Parse OBS_JOURNAL_PROBES JSON string into normalized, deduplicated probe definitions."""
    try:
        doc = json.loads(raw_json)
    except Exception as exc:
        return [], f"journal_probes_json:{type(exc).__name__}"
    if not isinstance(doc, list):
        return [], "journal_probes_not_list"
    return dedupe_journal_probes(doc)


def parse_journal_starts(raw_json: str) -> dict[str, str | None]:
    """Parse OBS_JOURNAL_STARTS JSON mapping `journal -> RFC3339 UTC Z | null`."""
    if not raw_json.strip():
        return {}
    try:
        doc = json.loads(raw_json)
    except Exception:
        return {}
    if not isinstance(doc, dict):
        return {}
    out: dict[str, str | None] = {}
    for k, v in doc.items():
        if not isinstance(k, str) or not k:
            continue
        if isinstance(v, str):
            out[k] = _normalize_rfc3339_utc(v)
        else:
            out[k] = None
    return out


def _query_unfiltered_journal_oldest_us(
    namespace: str,
    journalctl_bin: str,
    timeout_s: float,
) -> tuple[int | None, str | None]:
    """Query the oldest entry timestamp (us) in an unfiltered journal/namespace.

    Returns:
      - (oldest_us, None): journal has at least one entry.
      - (None, None): journalctl exited 0 with empty output (journal is empty).
      - (None, error_detail): journalctl failed, timed out, or returned invalid JSON.
    """
    ns_label = f"ns:{namespace}" if namespace else "system"
    if timeout_s <= 0.1:
        return None, f"journalctl_deadline:{ns_label}"

    cmd = [journalctl_bin, "--no-pager", "--lines=+1", "-o", "json"]
    if namespace:
        cmd.append(f"--namespace={namespace}")

    try:
        cp = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, f"journalctl_timeout:{ns_label}"
    except Exception as exc:
        return None, f"journalctl_exec:{ns_label}:{type(exc).__name__}"

    if cp.returncode != 0:
        detail = _compact_diag(cp.stderr or "", 60)
        suffix = f":{detail}" if detail else ""
        return None, f"journalctl_rc{cp.returncode}:{ns_label}{suffix}"

    out = cp.stdout.strip()
    if not out:
        return None, None

    first_line = next((ln.strip() for ln in out.splitlines() if ln.strip()), "")
    if not first_line:
        return None, None

    try:
        entry = json.loads(first_line)
        if not isinstance(entry, dict) or "__REALTIME_TIMESTAMP" not in entry:
            return None, f"journalctl_bad_json:{ns_label}"
        oldest_us = int(entry["__REALTIME_TIMESTAMP"])
    except Exception:
        return None, f"journalctl_bad_json:{ns_label}"

    if oldest_us < 0 or oldest_us > MAX_REALTIME_US:
        return None, f"journalctl_bad_ts:{ns_label}"

    return oldest_us, None


def probe_journals(
    data_dir: Path,
    probes: list[dict[str, Any]],
    *,
    start_cursors: dict[str, str | None] | None = None,
    journalctl_bin: str = "journalctl",
    deadline: float | None = None,
) -> tuple[list[dict[str, str | None]], list[str]]:
    """Report factual per-journal state `{journal, oldest, cursor, start}`.

    Unreadable, empty, or missing values are explicit `None` (JSON `null`).
    Returns (journals, diagnostic_errors).
    """
    unique_probes, probe_err = dedupe_journal_probes(probes)
    errors: list[str] = []
    if probe_err:
        errors.append(probe_err)

    starts = start_cursors or {}
    eff_deadline = deadline if deadline is not None else (time.monotonic() + DEFAULT_DEADLINE_SECS)
    ns_cache: dict[str, tuple[int | None, str | None]] = {}
    journals: list[dict[str, str | None]] = []

    for probe in unique_probes:
        journal = str(probe["journal"])
        checkpoint_dir = str(probe["checkpoint_dir"])
        namespace = str(probe["namespace"] or "")

        if namespace not in ns_cache:
            timeout_s = _remaining_timeout(eff_deadline, PER_JOURNALCTL_TIMEOUT_SECS)
            ns_cache[namespace] = _query_unfiltered_journal_oldest_us(
                namespace,
                journalctl_bin,
                timeout_s,
            )

        oldest_us, j_err = ns_cache[namespace]
        if j_err is not None and j_err not in errors:
            errors.append(j_err)
        oldest_utc = us_to_utc_z(oldest_us) if oldest_us is not None else None

        ckpt_path = data_dir / checkpoint_dir / "checkpoint.txt"
        cursor_utc, ckpt_err = read_checkpoint_cursor_utc(ckpt_path)
        if ckpt_err is not None:
            errors.append(f"{ckpt_err}:{journal}")

        raw_start = starts.get(journal)
        start_utc = _normalize_rfc3339_utc(raw_start) if isinstance(raw_start, str) else None

        journals.append(
            {
                "journal": journal,
                "oldest": oldest_utc,
                "cursor": cursor_utc,
                "start": start_utc,
            }
        )

    return journals, errors


def _normalize_rfc3339_utc(raw: str) -> str | None:
    """Normalize an RFC 3339 timestamp with explicit TZ/Z to UTC Z with <=6 fractional digits."""
    s = raw.strip()
    if not s or "T" not in s:
        return None
    m = RFC3339_UTC_Z_RE.match(s)
    if m:
        base, frac = m.group(1), m.group(2)
        if frac:
            frac_trunc = frac[:6]
            norm = f"{base}.{frac_trunc}Z"
        else:
            norm = f"{base}Z"
        try:
            datetime.fromisoformat(norm.replace("Z", "+00:00"))
            return norm
        except (ValueError, OverflowError):
            return None
    # Handle explicit numeric offset with optional >6 fractional digits (e.g. Go RFC3339Nano).
    m_off = re.match(
        r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?([+-]\d{2}:\d{2})$",
        s,
    )
    if not m_off:
        return None
    base, frac, offset = m_off.group(1), m_off.group(2), m_off.group(3)
    iso = f"{base}.{frac[:6]}{offset}" if frac else f"{base}{offset}"
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            return None
        utc = dt.astimezone(timezone.utc)
        if utc.microsecond:
            return utc.strftime("%Y-%m-%dT%H:%M:%S") + f".{utc.microsecond:06d}Z"
        return utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OverflowError):
        return None


def probe_audit_oldest(audit_path: Path | str | None) -> str | None:
    """Scan rotated audit generations oldest-to-newest and return the first valid RFC 3339 UTC Z `_time`.

    Caps per-line reads to MAX_AUDIT_LINE_BYTES and stops without falling through
    to a newer generation if an older non-empty file has no parseable `_time`
    within MAX_AUDIT_SCAN_LINES (avoids reporting a falsely recent audit_oldest).
    """
    if not audit_path:
        return None
    base = Path(audit_path)
    candidates = [Path(f"{base}.{i}") for i in (4, 3, 2, 1)] + [base]

    for path in candidates:
        if not path.is_file():
            continue
        try:
            scanned = 0
            with path.open("r", encoding="utf-8", errors="replace") as f:
                while scanned < MAX_AUDIT_SCAN_LINES:
                    raw_line = f.readline(MAX_AUDIT_LINE_BYTES + 1)
                    if not raw_line:
                        break
                    if len(raw_line) > MAX_AUDIT_LINE_BYTES and not raw_line.endswith("\n"):
                        # Drain remainder of oversized line in bounded chunks and skip it.
                        while True:
                            chunk = f.readline(MAX_AUDIT_LINE_BYTES)
                            if not chunk or chunk.endswith("\n"):
                                break
                        scanned += 1
                        continue
                    line = raw_line.strip()
                    if not line:
                        continue
                    scanned += 1
                    try:
                        obj = json.loads(line)
                    except Exception:
                        obj = None
                    if isinstance(obj, dict):
                        ts = _normalize_rfc3339_utc(str(obj.get("_time", "")))
                        if ts:
                            return ts
            if scanned > 0:
                return None
        except Exception:
            return None
    return None


def parse_offset_ms(raw: str) -> float | None:
    """Parse systemd timesync-status Offset strings including `0` and multi-unit timespans."""
    s = raw.strip()
    if not s:
        return None
    if re.fullmatch(r"[+-]?0(?:\.0+)?", s):
        return 0.0
    sign = -1.0 if s.startswith("-") else 1.0
    body = s[1:].strip() if s[0] in "+-" else s
    unit_ms = {
        "us": 0.001,
        "µs": 0.001,
        "ms": 1.0,
        "s": 1000.0,
        "min": 60_000.0,
        "h": 3_600_000.0,
        "d": 86_400_000.0,
    }
    matches = list(re.finditer(r"(\d+(?:\.\d+)?)\s*(us|µs|ms|min|s|h|d)\b", body))
    if not matches:
        return None
    total = sum(float(m.group(1)) * unit_ms[m.group(2)] for m in matches)
    return round(sign * total, 3)


def probe_clock(
    timedatectl_bin: str = "timedatectl",
    chronyc_bin: str = "chronyc",
    *,
    timeout_s: float = 2.0,
    deadline: float | None = None,
) -> tuple[float, bool, str | None]:
    """Probe host NTP offset (ms) and sync state.

    Returns (clock_offset_ms, clock_synced, error_note). On probe failure,
    returns (0.0, False, error_note) so callers keep numeric clock_offset_ms
    while flagging unsynchronized state and diagnostic context.
    """
    synced = False
    offset_ms: float | None = None
    probe_errors: list[str] = []

    t1 = _remaining_timeout(deadline, timeout_s)
    if t1 <= 0.05:
        return 0.0, False, "clock_probe_deadline"
    try:
        p = subprocess.run(
            [timedatectl_bin, "show", "--property=NTPSynchronized", "--value"],
            capture_output=True,
            text=True,
            timeout=t1,
            check=False,
        )
        if p.returncode == 0:
            synced = p.stdout.strip().lower() == "yes"
        else:
            probe_errors.append(f"timedatectl_show_rc{p.returncode}")
    except Exception as exc:
        probe_errors.append(f"timedatectl_show:{type(exc).__name__}")

    t2 = _remaining_timeout(deadline, timeout_s)
    if t2 > 0.05:
        try:
            p = subprocess.run(
                [timedatectl_bin, "timesync-status"],
                capture_output=True,
                text=True,
                timeout=t2,
                check=False,
            )
            if p.returncode == 0:
                for line in p.stdout.splitlines():
                    if "Offset:" in line:
                        parsed = parse_offset_ms(line.split("Offset:", 1)[1])
                        if parsed is not None:
                            offset_ms = parsed
                            break
            else:
                probe_errors.append(f"timesync_status_rc{p.returncode}")
        except Exception as exc:
            probe_errors.append(f"timesync_status:{type(exc).__name__}")
    else:
        probe_errors.append("timesync_status_deadline")

    if offset_ms is None:
        t3 = _remaining_timeout(deadline, timeout_s)
        if t3 > 0.05:
            try:
                p = subprocess.run(
                    [chronyc_bin, "tracking"],
                    capture_output=True,
                    text=True,
                    timeout=t3,
                    check=False,
                )
                if p.returncode == 0:
                    for line in p.stdout.splitlines():
                        if line.startswith("Last offset"):
                            m = re.search(r"([+-]?\d+(?:\.\d+)?)\s+seconds", line)
                            if m:
                                offset_ms = round(float(m.group(1)) * 1000.0, 3)
                        elif line.startswith("Leap status"):
                            if "Normal" in line:
                                synced = True
                            elif "Not synchronised" in line:
                                synced = False
                else:
                    probe_errors.append(f"chronyc_rc{p.returncode}")
            except Exception as exc:
                probe_errors.append(f"chronyc:{type(exc).__name__}")
        else:
            probe_errors.append("chronyc_deadline")

    if offset_ms is None:
        note = _compact_diag(",".join(probe_errors) or "clock_offset_unavailable", 80)
        return 0.0, False, note

    return offset_ms, synced, None


def get_boot_id() -> str:
    env_b = os.environ.get("OBS_BOOT_ID", "").strip().lower()
    if env_b:
        return env_b
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip().lower()
    except Exception:
        return "00000000-0000-4000-8000-000000000000"


def _has_store_metrics(samples: list[tuple[str, dict[str, str], float]]) -> bool:
    for name, labels, _ in samples:
        if labels.get("component_id") == "store" and name in (
            "vector_buffer_byte_size",
            "vector_buffer_size_bytes",
            "vector_buffer_max_byte_size",
            "vector_buffer_max_size_bytes",
            "vector_buffer_size_events",
            "vector_buffer_events",
            "vector_component_sent_events_total",
            "vector_component_received_events_total",
        ):
            return True
    return False


def build_hb_event(
    *,
    host: str,
    host_class: str,
    boot_id: str,
    interval_s: int,
    configured_sources: list[str],
    samples: list[tuple[str, dict[str, str], float]],
    configured_buffer_max_bytes: int,
    clock_offset_ms: float,
    clock_synced: bool,
    now: datetime | None = None,
    metrics_ok: bool = True,
    scrape_error: str = "",
    canary_expected: bool = True,
    journals: list[dict[str, str | None]] | None = None,
    audit_oldest: str | None = None,
    clock_error: str | None = None,
    include_journald_suppressed: bool | None = None,
    include_connlog_dropped: bool = False,
    structured_sources: list[str] | tuple[str, ...] | set[str] | None = None,
) -> dict[str, Any]:
    """Build one contract-compliant `hb` event dictionary."""
    now = now or datetime.now(timezone.utc)
    if include_journald_suppressed is None:
        include_journald_suppressed = sys.platform.startswith("linux")

    effective_metrics_ok = metrics_ok
    effective_scrape_error = scrape_error
    if effective_metrics_ok:
        sample_err = _validate_read_samples(samples)
        if sample_err:
            effective_metrics_ok = False
            effective_scrape_error = effective_scrape_error or sample_err
    if effective_metrics_ok and not _has_store_metrics(samples):
        effective_metrics_ok = False
        effective_scrape_error = effective_scrape_error or "missing_store_metrics"

    sec_utc = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    time_utc = now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    # Placeholder event_id for standalone invocations; in the Vector pipeline,
    # post_seq_arrays.vrl overwrites event_id with v1|hb|<host>|<boot_id>|<ship_run>|<ship_seq>.
    canonical = f"v1|hb|{host}|{boot_id}|{sec_utc}"
    event_id = "v1:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]

    journal_rows = list(journals) if journals else []

    if not effective_metrics_ok:
        parts = [
            f"hb {host}",
            "counters_unread=true",
            f"offset_ms={clock_offset_ms}",
        ]
        if effective_scrape_error:
            parts.append(f"scrape_err={_compact_diag(effective_scrape_error, 80)}")
        if clock_error:
            parts.append(f"clock_err={_compact_diag(clock_error, 80)}")

        event: dict[str, Any] = {
            "schema_v": 1,
            "_time": time_utc,
            "_msg": " ".join(parts)[:512],
            "event_id": event_id,
            "host": host,
            "class": host_class,
            "stream": "hb",
            "boot_id": boot_id,
            "interval_s": interval_s,
            "ship_seqs": [],
            "canary_expected": canary_expected,
            "counters_unread": True,
            "clock_offset_ms": clock_offset_ms,
            "clock_synced": clock_synced,
        }
        if journal_rows:
            event["journals"] = journal_rows
        if audit_oldest:
            event["audit_oldest"] = audit_oldest
        return event

    # Cumulative counters for the current ship_run. Every non-benign discard
    # and every component error increments `discards`.
    parsed_cur: dict[str, int] = {}
    dropped_cur: dict[str, int] = {}
    rejected_cur: dict[str, int] = {}
    suppressed_cur = 0
    connlog_dropped_cur = 0
    connlog_errors_cur = 0
    text_opens_cur: dict[str, int] = {}
    text_dial_errors_cur: dict[str, int] = {}
    native_opens_cur: dict[str, int] = {}
    store_discarded_cur = 0
    comp_discarded_cur = 0
    comp_errors_cur = 0
    buf_discarded_cur = 0
    buf_corrupted_cur = 0
    buffer_bytes = 0
    buffer_max_bytes = configured_buffer_max_bytes

    for name, labels, val in samples:
        ival = int(round(val))
        if name == "obs_input_parsed_total":
            src = labels.get("source", "")
            if src:
                parsed_cur[src] = parsed_cur.get(src, 0) + ival
        elif name == "obs_input_dropped_expected_total":
            src = labels.get("source", "")
            if src:
                dropped_cur[src] = dropped_cur.get(src, 0) + ival
        elif name == "obs_input_rejected_total":
            src = labels.get("source", "")
            if src:
                rejected_cur[src] = rejected_cur.get(src, 0) + ival
        elif name == "obs_journald_suppressed_total":
            suppressed_cur += ival
        elif name == "obs_connlog_dropped_total":
            connlog_dropped_cur += ival
        elif name == "obs_connlog_errors_total":
            connlog_errors_cur += ival
        elif name == "obs_structured_text_opens_total":
            src = labels.get("source", "")
            if src:
                text_opens_cur[src] = text_opens_cur.get(src, 0) + ival
        elif name == "obs_structured_text_dial_errors_total":
            src = labels.get("source", "")
            if src:
                text_dial_errors_cur[src] = text_dial_errors_cur.get(src, 0) + ival
        elif name == "obs_structured_native_opens_total":
            src = labels.get("source", "")
            if src:
                native_opens_cur[src] = native_opens_cur.get(src, 0) + ival
        elif name in ("vector_buffer_byte_size", "vector_buffer_size_bytes") and labels.get("component_id") == "store":
            buffer_bytes = max(buffer_bytes, max(0, ival))
        elif (
            name in ("vector_buffer_max_byte_size", "vector_buffer_max_size_bytes")
            and labels.get("component_id") == "store"
        ):
            if ival > 0:
                buffer_max_bytes = ival
        elif name == "vector_component_discarded_events_total":
            comp_id = labels.get("component_id", "")
            is_benign = labels.get("intentional") == "true" and comp_id in BENIGN_INTENTIONAL_DROP_COMPONENTS
            if not is_benign:
                comp_discarded_cur += ival
                if comp_id == "store":
                    store_discarded_cur += ival
        elif name == "vector_component_errors_total":
            comp_errors_cur += ival
        elif name == "vector_buffer_discarded_events_total":
            buf_discarded_cur += ival
        elif name == "vector_buffer_corrupted_events_total":
            buf_corrupted_cur += ival

    structured_src_list = [s for s in (structured_sources or ()) if s]
    structured_src_set = set(structured_src_list)
    all_sources = list(
        dict.fromkeys(
            configured_sources
            + structured_src_list
            + sorted(
                set(parsed_cur)
                | set(rejected_cur)
                | set(text_opens_cur)
                | set(text_dial_errors_cur)
                | set(native_opens_cur)
            )
        )
    )
    if not all_sources:
        all_sources = ["journald:auth"]

    inputs_list: list[dict[str, Any]] = []
    total_read = 0
    total_rejected = 0
    for src in all_sources:
        c_parsed = max(0, parsed_cur.get(src, 0))
        c_dropped = max(0, dropped_cur.get(src, 0))
        c_rejected = max(0, rejected_cur.get(src, 0))
        if c_dropped > c_parsed:
            c_dropped = c_parsed
        c_read = c_parsed + c_rejected
        total_read += c_read
        total_rejected += c_rejected
        entry: dict[str, Any] = {
            "source": src,
            "lines_read": c_read,
            "lines_parsed": c_parsed,
            "lines_dropped_expected": c_dropped,
            "lines_rejected": c_rejected,
        }
        if (
            src in text_opens_cur
            or src in native_opens_cur
            or src in text_dial_errors_cur
            or src in structured_src_set
        ):
            entry["structured_text_opens"] = max(0, text_opens_cur.get(src, 0))
            entry["structured_native_opens"] = max(0, native_opens_cur.get(src, 0))
            entry["structured_text_dial_errors"] = max(0, text_dial_errors_cur.get(src, 0))
        inputs_list.append(entry)

    discards = max(0, comp_discarded_cur + comp_errors_cur + buf_discarded_cur + buf_corrupted_cur)
    suppressed_total = max(0, suppressed_cur)
    connlog_dropped_total = max(0, connlog_dropped_cur)
    connlog_errors_total = max(0, connlog_errors_cur)

    if buffer_max_bytes <= 0:
        buffer_max_bytes = configured_buffer_max_bytes
    if buffer_bytes > buffer_max_bytes:
        buffer_bytes = buffer_max_bytes

    parts = [
        f"hb {host}",
        f"read={total_read}",
        f"rejected={total_rejected}",
        f"discards={discards}",
        f"offset_ms={clock_offset_ms}",
    ]
    if store_discarded_cur > 0:
        parts.append(f"store_discarded={store_discarded_cur}")
    if comp_errors_cur > 0:
        parts.append(f"comp_errors={comp_errors_cur}")
    if clock_error:
        parts.append(f"clock_err={_compact_diag(clock_error, 80)}")

    event = {
        "schema_v": 1,
        "_time": time_utc,
        "_msg": " ".join(parts)[:512],
        "event_id": event_id,
        "host": host,
        "class": host_class,
        "stream": "hb",
        "boot_id": boot_id,
        "interval_s": interval_s,
        "inputs": inputs_list,
        "ship_seqs": [],
        "canary_expected": canary_expected,
        "buffer_bytes": buffer_bytes,
        "buffer_max_bytes": buffer_max_bytes,
        "discards": discards,
        "clock_offset_ms": clock_offset_ms,
        "clock_synced": clock_synced,
    }
    if include_journald_suppressed:
        event["journald_suppressed"] = suppressed_total
    if include_connlog_dropped or connlog_dropped_total > 0:
        event["connlog_dropped"] = connlog_dropped_total
    if connlog_errors_total > 0:
        event["connlog_errors"] = connlog_errors_total
    fallback_sources = sorted(
        src
        for src, cnt in text_opens_cur.items()
        if cnt > text_dial_errors_cur.get(src, 0) and native_opens_cur.get(src, 0) == 0
    )
    if fallback_sources:
        event["structured_fallback_sources"] = fallback_sources
    if journal_rows:
        event["journals"] = journal_rows
    if audit_oldest:
        event["audit_oldest"] = audit_oldest
    return event


def _compute_deadline_secs(interval_s: int) -> float:
    max_budget = (
        max(1.0, min(DEFAULT_DEADLINE_SECS, float(interval_s) - 5.0))
        if interval_s > 6
        else max(1.0, float(interval_s) * 0.75)
    )
    raw_deadline = os.environ.get("OBS_DEADLINE_SECS", "").strip()
    if not raw_deadline:
        return max_budget
    try:
        return max(0.5, min(max_budget, float(raw_deadline)))
    except ValueError:
        return max_budget


def run_read_starts() -> int:
    """Read each journal's saved checkpoint cursor timestamp before `exec vector`.

    Prints a compact JSON object mapping `journal -> RFC3339 UTC Z | null` to
    stdout so `vectorLaunch` can export `OBS_JOURNAL_STARTS` without writing
    any state file on disk.
    """
    starts: dict[str, str | None] = {}
    try:
        data_dir = Path(os.environ.get("OBS_DATA_DIR", "/var/lib/vector"))
        raw_probes = os.environ.get("OBS_JOURNAL_PROBES", "").strip()
        if raw_probes:
            journal_probes, _err = parse_journal_probes(raw_probes)
            for probe in journal_probes:
                journal = str(probe["journal"])
                ckpt_dir = str(probe["checkpoint_dir"])
                cursor_utc, _ckpt_err = read_checkpoint_cursor_utc(data_dir / ckpt_dir / "checkpoint.txt")
                starts[journal] = cursor_utc
    except Exception as exc:
        print(f"obs-hb-emit --read-starts: warning: {exc}", file=sys.stderr)
    sys.stdout.write(json.dumps(starts, separators=(",", ":")))
    sys.stdout.flush()
    return 0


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


def probe_audit_oldest_multi(audit_paths: list[str]) -> str | None:
    """Return the oldest valid RFC 3339 UTC Z `_time` across one or more audit paths."""
    oldest_ts: str | None = None
    oldest_dt: datetime | None = None
    for p in audit_paths:
        ts = probe_audit_oldest(p)
        if not ts:
            continue
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            continue
        if oldest_dt is None or dt < oldest_dt:
            oldest_dt = dt
            oldest_ts = ts
    return oldest_ts


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if "--read-starts" in args:
        return run_read_starts()

    start_mono = time.monotonic()
    interval_s = int(os.environ.get("OBS_HB_INTERVAL_SECS", "60"))
    deadline = start_mono + _compute_deadline_secs(interval_s)

    host = resolve_host()
    host_class = os.environ.get("OBS_CLASS", "desk")
    boot_id = get_boot_id()
    metrics_url = os.environ.get("OBS_METRICS_URL", "http://127.0.0.1:9598/metrics")
    data_dir = Path(os.environ.get("OBS_DATA_DIR", "/var/lib/vector"))
    buffer_max_bytes = int(os.environ.get("OBS_BUFFER_MAX_BYTES", "2147483648"))
    raw_audit_files = os.environ.get("OBS_AUDIT_FILES", "").strip()
    audit_file = os.environ.get("OBS_AUDIT_FILE", "").strip()
    audit_files = [p for p in raw_audit_files.split(":") if p] if raw_audit_files else ([audit_file] if audit_file else [])
    enable_auth = os.environ.get("OBS_ENABLE_AUTH", "1") == "1"
    enable_kfw = os.environ.get("OBS_ENABLE_KFW", "0") == "1"
    enable_guest = os.environ.get("OBS_ENABLE_GUEST", "0") == "1"
    canary_expected = os.environ.get("OBS_CANARY_EXPECTED", "1") == "1"

    proxy_enabled = os.environ.get("OBS_PROXY_ENABLED", "1") == "1"
    proxy_structured = proxy_enabled and os.environ.get("OBS_PROXY_STRUCTURED", "0") == "1"
    proxy_unit = os.environ.get("OBS_PROXY_UNIT", "sing-box-ucc-ucc.service").strip() if proxy_enabled else ""
    raw_proxy_sources = os.environ.get("OBS_PROXY_SOURCES", "").strip()
    raw_structured_sources = os.environ.get("OBS_STRUCTURED_SOURCES", "").strip() if proxy_enabled else ""
    if proxy_enabled and raw_proxy_sources:
        proxy_sources = [s.strip() for s in raw_proxy_sources.split(",") if s.strip()]
    else:
        proxy_source = os.environ.get("OBS_PROXY_SOURCE", "").strip() or (
            f"journald:{proxy_unit.removesuffix('.service')}" if proxy_unit else ""
        )
        proxy_sources = [proxy_source] if (proxy_enabled and proxy_unit and proxy_source) else []

    structured_sources: list[str] = []
    if raw_structured_sources:
        for item in raw_structured_sources.split(","):
            item = item.strip()
            if item and item not in structured_sources:
                structured_sources.append(item)
    elif proxy_structured:
        structured_sources = list(proxy_sources)

    configured_sources: list[str] = []
    for src in proxy_sources + structured_sources:
        if src not in configured_sources:
            configured_sources.append(src)
    if audit_files:
        configured_sources.append("file:audit.jsonl")
    if enable_auth:
        configured_sources.append("journald:auth")
    if enable_kfw:
        configured_sources.append("journald:kfw")
    if enable_guest:
        configured_sources.append("journald:guest")

    samples, metrics_ok, scrape_error = scrape_metrics(
        metrics_url,
        timeout=_remaining_timeout(deadline, 3.0),
    )
    if metrics_ok and not _has_store_metrics(samples):
        metrics_ok = False
        scrape_error = "missing_store_metrics"
    if not metrics_ok:
        print(f"obs-hb-emit: metrics scrape failed ({scrape_error})", file=sys.stderr)

    raw_probes = os.environ.get("OBS_JOURNAL_PROBES", "").strip()
    journal_probes: list[dict[str, str | None]] = []
    if raw_probes:
        journal_probes, probes_err = parse_journal_probes(raw_probes)
        if probes_err:
            print(f"obs-hb-emit: journal probes error ({probes_err})", file=sys.stderr)

    start_cursors = parse_journal_starts(os.environ.get("OBS_JOURNAL_STARTS", ""))
    journals, j_errors = probe_journals(
        data_dir,
        journal_probes,
        start_cursors=start_cursors,
        deadline=deadline,
    )
    if j_errors:
        print(f"obs-hb-emit: journal probe notes ({'; '.join(j_errors)})", file=sys.stderr)

    now = datetime.now(timezone.utc)
    audit_oldest = probe_audit_oldest_multi(audit_files) if audit_files else None
    clock_offset_ms, clock_synced, clock_error = probe_clock(deadline=deadline)
    if clock_error:
        print(f"obs-hb-emit: clock probe failed ({clock_error})", file=sys.stderr)

    event = build_hb_event(
        host=host,
        host_class=host_class,
        boot_id=boot_id,
        interval_s=interval_s,
        configured_sources=configured_sources,
        samples=samples,
        configured_buffer_max_bytes=buffer_max_bytes,
        clock_offset_ms=clock_offset_ms,
        clock_synced=clock_synced,
        now=now,
        metrics_ok=metrics_ok,
        scrape_error=scrape_error,
        canary_expected=canary_expected,
        journals=journals,
        audit_oldest=audit_oldest,
        clock_error=clock_error,
        include_connlog_dropped=proxy_structured,
        structured_sources=structured_sources,
    )

    sys.stdout.write(json.dumps(event, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
