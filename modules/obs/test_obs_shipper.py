"""Focused tests for osfiles-modules/modules/obs (multi-proxy isolation, RFC 3339 audit oldest, proxy-journal)."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent


def _load_hb_emit() -> Any:
    spec = importlib.util.spec_from_file_location("obs_hb_emit", HERE / "obs-hb-emit.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_probe_audit_oldest_multi_parses_variable_precision_rfc3339(tmp_path: Path) -> None:
    """F10(c): whole-second Z must compare older than fractional .500Z at the same second."""
    hb = _load_hb_emit()
    f1 = tmp_path / "u1.jsonl"
    f2 = tmp_path / "u2.jsonl"
    f1.write_text('{"_time":"2026-12-26T00:00:00.500Z","stream":"seat"}\n', encoding="utf-8")
    f2.write_text('{"_time":"2026-12-26T00:00:00Z","stream":"seat"}\n', encoding="utf-8")
    assert hb.probe_audit_oldest_multi([str(f1), str(f2)]) == "2026-12-26T00:00:00Z"
    assert hb.probe_audit_oldest_multi([str(f2), str(f1)]) == "2026-12-26T00:00:00Z"


def test_proxy_journal_has_no_multi_user_wantedby_and_no_dead_audit_nix() -> None:
    """F11: template unit drop-in must not set wantedBy = [ multi-user.target ]; dead audit.nix removed."""
    pj = (HERE / "proxy-journal.nix").read_text(encoding="utf-8")
    assert 'wantedBy = [ "multi-user.target" ];' not in pj
    assert not (HERE / "audit.nix").exists()


def test_multi_proxy_unit_isolation_dns_reduce_and_event_id(tmp_path: Path) -> None:
    """F7: two proxy daemons with colliding conn_id and dst_ip stay isolated in DNS, reduce, and event_id."""
    vrl = HERE / "vector"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    in_file = tmp_path / "in.ndjson"
    out_file = tmp_path / "out.ndjson"

    boot_id = "11111111-2222-4333-8444-555555555555"
    base_us = 1798272000000000
    events = [
        # Daemon A DNS answer + inbound + outbound (conn_id 42)
        {
            "_BOOT_ID": boot_id.replace("-", ""),
            "__REALTIME_TIMESTAMP": str(base_us),
            "_SYSTEMD_UNIT": "sing-box-proxy.service",
            "message": "INFO[0001] [1 0ms] dns: exchanged A alpha.example. 300 IN A 198.51.100.10",
        },
        {
            "_BOOT_ID": boot_id.replace("-", ""),
            "__REALTIME_TIMESTAMP": str(base_us + 1000),
            "_SYSTEMD_UNIT": "sing-box-proxy.service",
            "message": "INFO[0001] [42 0ms] inbound/mixed[mixed-in]: inbound connection from 10.60.1.5:50000",
        },
        {
            "_BOOT_ID": boot_id.replace("-", ""),
            "__REALTIME_TIMESTAMP": str(base_us + 2000),
            "_SYSTEMD_UNIT": "sing-box-proxy.service",
            "message": "INFO[0001] [42 1ms] outbound/direct[direct-a]: outbound connection to 198.51.100.10:443",
        },
        # Daemon B DNS answer + inbound + outbound (SAME conn_id 42, SAME dst_ip, SAME timestamp!)
        {
            "_BOOT_ID": boot_id.replace("-", ""),
            "__REALTIME_TIMESTAMP": str(base_us),
            "_SYSTEMD_UNIT": "sing-box-cfip.service",
            "message": "INFO[0001] [2 0ms] dns: exchanged A beta.example. 300 IN A 198.51.100.10",
        },
        {
            "_BOOT_ID": boot_id.replace("-", ""),
            "__REALTIME_TIMESTAMP": str(base_us + 1000),
            "_SYSTEMD_UNIT": "sing-box-cfip.service",
            "message": "INFO[0001] [42 0ms] inbound/mixed[mixed-in]: inbound connection from 10.60.1.6:50001",
        },
        {
            "_BOOT_ID": boot_id.replace("-", ""),
            "__REALTIME_TIMESTAMP": str(base_us + 2000),
            "_SYSTEMD_UNIT": "sing-box-cfip.service",
            "message": "INFO[0001] [42 1ms] outbound/direct[cfip-out]: outbound connection to 198.51.100.10:443",
        },
    ]
    in_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    cfg = f"""
data_dir = {json.dumps(str(data_dir))}

[sources.in]
type = "file"
include = [{json.dumps(str(in_file))}]
read_from = "beginning"

[transforms.parse_in]
type = "remap"
inputs = ["in"]
source = '. = parse_json!(.message)'

[transforms.proxy_parse]
type = "remap"
inputs = ["parse_in"]
source = {json.dumps((vrl / "parse_proxy.vrl").read_text(encoding="utf-8"))}

[transforms.proxy_route]
type = "route"
inputs = ["proxy_parse"]
[transforms.proxy_route.route]
to_dns_cache = '._proxy_kind == "conn_line" || ._proxy_kind == "dns_answer"'

[transforms.proxy_dns_cache]
type = "lua"
version = "2"
inputs = ["proxy_route.to_dns_cache"]
hooks.process = "process"
source = {json.dumps((vrl / "dns_cache.lua").read_text(encoding="utf-8"))}

[transforms.proxy_reduce]
type = "reduce"
inputs = ["proxy_dns_cache"]
group_by = ["host", "boot_id", "_proxy_unit", "conn_id", "_corr_gen"]
expire_after_ms = 500
flush_period_ms = 100
ends_when = "._is_out == true"
[transforms.proxy_reduce.merge_strategies]
_time = "discard"
_open_ts_us = "discard"
_ts_s = "discard"
_proxy_unit = "discard"
inbound = "discard"
src_ip = "discard"
src_port = "discard"
dst_ip = "discard"
_dst_ip_canon = "discard"
dst_port = "discard"
dst_name = "discard"
dst_name_source = "discard"
_dst_name_port = "discard"
_dns_dst_name = "discard"
_dns_lookup_ip = "discard"
outbound = "retain"
_has_in = "retain"
_has_out = "retain"
_is_out = "retain"
partial = "retain"
_metric_source = "discard"
_corr_gen = "discard"

[transforms.conn_finalize]
type = "remap"
inputs = ["proxy_reduce"]
source = {json.dumps((vrl / "finalize_conn.vrl").read_text(encoding="utf-8"))}

[transforms.conn_keep]
type = "filter"
inputs = ["conn_finalize"]
condition = "._drop_event != true && ._conn_rejected != true"

[sinks.out]
type = "file"
inputs = ["conn_keep"]
path = {json.dumps(str(out_file))}
encoding.codec = "json"
"""
    cfg_path = tmp_path / "vector.toml"
    cfg_path.write_text(cfg, encoding="utf-8")

    env = {
        **os.environ,
        "OBS_HOST": "cos-stex-proxy",
        "OBS_CLASS": "cos",
        "OBS_BOOT_ID": boot_id,
        "OBS_PROXY_SOURCE": "journald:sing-box-proxy",
        "OBS_PROXY_MULTI": "1",
    }
    proc = subprocess.Popen(["vector", "--quiet", "--config", str(cfg_path)], env=env)
    try:
        import time

        deadline = time.monotonic() + 30.0
        rows: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            if out_file.exists():
                lines = [ln for ln in out_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if len(lines) >= 2:
                    rows = [json.loads(ln) for ln in lines]
                    break
            time.sleep(0.2)
    finally:
        proc.terminate()
        proc.wait(timeout=5)

    assert len(rows) == 2, f"expected 2 isolated conn events, got: {rows}"
    by_out = {r["outbound"]: r for r in rows}
    assert set(by_out) == {"direct-a", "cfip-out"}
    assert by_out["direct-a"]["dst_name"] == "alpha.example"
    assert by_out["cfip-out"]["dst_name"] == "beta.example"
    assert by_out["direct-a"]["event_id"] != by_out["cfip-out"]["event_id"]


def test_cfip_interleaved_singbox_lines_same_comm_filtered_by_message_regex(tmp_path: Path) -> None:
    """F9: cfip.service child sing-box inherits _COMM='cfip' via journald stream SO_PEERCRED.
    Filtering by proxyMessageRegex passes sing-box lines (incl. ANSI and FATAL) while dropping
    interleaved cfip supervisor lines before proxy_parse with zero false rejections."""
    vrl = HERE / "vector"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    in_file = tmp_path / "in.ndjson"
    out_file = tmp_path / "out.ndjson"
    rej_file = tmp_path / "rejected.ndjson"

    boot_id = "22222222-3333-4444-8555-666666666666"
    base_us = 1798272100000000
    # Exact sing-box header regex used by cos-gz-proxy (proxyMessageRegex):
    singbox_re = (
        r"^(?:(?:[-+]\d{4}\s+)?\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+"
        r"(?:TRACE|DEBUG|INFO|WARN|ERROR|FATAL|PANIC)|"
        r"(?:TRACE|DEBUG|INFO|WARN|ERROR|FATAL|PANIC)\[\d+\])\s+"
    )
    events = [
        # cfip own lines — all share _SYSTEMD_UNIT=cfip.service and _COMM=cfip
        {
            "_BOOT_ID": boot_id.replace("-", ""),
            "__REALTIME_TIMESTAMP": str(base_us),
            "_SYSTEMD_UNIT": "cfip.service",
            "_COMM": "cfip",
            "message": '2026/12/26 05:51:14 INFO host address family=4 host_ip=203.0.113.10 via=104.18.2.141',
        },
        {
            "_BOOT_ID": boot_id.replace("-", ""),
            "__REALTIME_TIMESTAMP": str(base_us + 500),
            "_SYSTEMD_UNIT": "cfip.service",
            "_COMM": "cfip",
            "message": '2026/12/26 05:51:13 WARN evicting from main pool (health check) ip=104.21.231.174 colo=LAX probe_failures=2',
        },
        # Child sing-box lines on the SAME inherited journald stream socket (_COMM=cfip!)
        {
            "_BOOT_ID": boot_id.replace("-", ""),
            "__REALTIME_TIMESTAMP": str(base_us + 1000),
            "_SYSTEMD_UNIT": "cfip.service",
            "_COMM": "cfip",
            "message": "+0000 2026-12-26 10:29:21 INFO [10 0ms] dns: exchanged A gz-target.example. 300 IN A 198.51.100.20",
        },
        {
            "_BOOT_ID": boot_id.replace("-", ""),
            "__REALTIME_TIMESTAMP": str(base_us + 1500),
            "_SYSTEMD_UNIT": "cfip.service",
            "_COMM": "cfip",
            "message": "2026/12/26 05:52:22 INFO relay connection src=127.0.0.1:50302 dst=104.18.27.103:443 colo=HKG",
        },
        {
            "_BOOT_ID": boot_id.replace("-", ""),
            "__REALTIME_TIMESTAMP": str(base_us + 2000),
            "_SYSTEMD_UNIT": "cfip.service",
            "_COMM": "cfip",
            "message": "\x1b[32m+0000 2026-12-26 10:29:21 INFO\x1b[0m [77 0ms] inbound/shadowsocks[ss-in]: inbound connection from 10.77.0.20:51234",
        },
        {
            "_BOOT_ID": boot_id.replace("-", ""),
            "__REALTIME_TIMESTAMP": str(base_us + 3000),
            "_SYSTEMD_UNIT": "cfip.service",
            "_COMM": "cfip",
            "message": "+0000 2026-12-26 10:29:21 INFO [77 1ms] outbound/trojan[egress-yul]: outbound multiplex connection to 198.51.100.20:443",
        },
        # Child sing-box FATAL line must still enter proxy_parse and be surfaced as rejected (never silently dropped)
        {
            "_BOOT_ID": boot_id.replace("-", ""),
            "__REALTIME_TIMESTAMP": str(base_us + 4000),
            "_SYSTEMD_UNIT": "cfip.service",
            "_COMM": "cfip",
            "message": "+0000 2026-12-26 10:29:22 FATAL start service: listen tcp :7898: bind: address already in use",
        },
    ]
    in_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    route_cond = (
        '(._SYSTEMD_UNIT == "cfip.service") && '
        f"match(strip_whitespace(strip_ansi_escape_codes(string(.message) ?? \"\")), r'{singbox_re}')"
    )

    cfg = f"""
data_dir = {json.dumps(str(data_dir))}

[sources.in]
type = "file"
include = [{json.dumps(str(in_file))}]
read_from = "beginning"

[transforms.parse_in]
type = "remap"
inputs = ["in"]
source = '. = parse_json!(.message)'

[transforms.system_route]
type = "route"
inputs = ["parse_in"]
[transforms.system_route.route]
proxy = {json.dumps(route_cond)}

[transforms.proxy_parse]
type = "remap"
inputs = ["system_route.proxy"]
source = {json.dumps((vrl / "parse_proxy.vrl").read_text(encoding="utf-8"))}

[transforms.proxy_route]
type = "route"
inputs = ["proxy_parse"]
[transforms.proxy_route.route]
to_dns_cache = '._proxy_kind == "conn_line" || ._proxy_kind == "dns_answer"'
rejected = '._proxy_kind == "rejected"'

[transforms.proxy_dns_cache]
type = "lua"
version = "2"
inputs = ["proxy_route.to_dns_cache"]
hooks.process = "process"
source = {json.dumps((vrl / "dns_cache.lua").read_text(encoding="utf-8"))}

[transforms.proxy_reduce]
type = "reduce"
inputs = ["proxy_dns_cache"]
group_by = ["host", "boot_id", "_proxy_unit", "conn_id", "_corr_gen"]
expire_after_ms = 500
flush_period_ms = 100
ends_when = "._is_out == true"
[transforms.proxy_reduce.merge_strategies]
_time = "discard"
_open_ts_us = "discard"
_ts_s = "discard"
_proxy_unit = "discard"
inbound = "discard"
src_ip = "discard"
src_port = "discard"
dst_ip = "discard"
_dst_ip_canon = "discard"
dst_port = "discard"
dst_name = "discard"
dst_name_source = "discard"
_dst_name_port = "discard"
_dns_dst_name = "discard"
_dns_lookup_ip = "discard"
outbound = "retain"
_has_in = "retain"
_has_out = "retain"
_is_out = "retain"
partial = "retain"
_metric_source = "discard"
_corr_gen = "discard"

[transforms.conn_finalize]
type = "remap"
inputs = ["proxy_reduce"]
source = {json.dumps((vrl / "finalize_conn.vrl").read_text(encoding="utf-8"))}

[transforms.conn_keep]
type = "filter"
inputs = ["conn_finalize"]
condition = "._drop_event != true && ._conn_rejected != true"

[sinks.out]
type = "file"
inputs = ["conn_keep"]
path = {json.dumps(str(out_file))}
encoding.codec = "json"

[sinks.rej]
type = "file"
inputs = ["proxy_route.rejected"]
path = {json.dumps(str(rej_file))}
encoding.codec = "json"
"""
    cfg_path = tmp_path / "vector.toml"
    cfg_path.write_text(cfg, encoding="utf-8")

    env = {
        **os.environ,
        "OBS_HOST": "cos-gz-proxy",
        "OBS_CLASS": "cos",
        "OBS_BOOT_ID": boot_id,
        "OBS_PROXY_SOURCE": "journald:cfip",
        "OBS_PROXY_MULTI": "0",
    }
    proc = subprocess.Popen(["vector", "--quiet", "--config", str(cfg_path)], env=env)
    try:
        import time

        deadline = time.monotonic() + 30.0
        rows: list[dict[str, Any]] = []
        rej_rows: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            if out_file.exists() and rej_file.exists():
                out_lines = [ln for ln in out_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                rej_lines = [ln for ln in rej_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if len(out_lines) >= 1 and len(rej_lines) >= 1:
                    rows = [json.loads(ln) for ln in out_lines]
                    rej_rows = [json.loads(ln) for ln in rej_lines]
                    break
            time.sleep(0.2)
    finally:
        proc.terminate()
        proc.wait(timeout=5)

    assert len(rows) == 1, f"expected 1 sing-box conn event under _COMM=cfip, got: {rows}"
    assert rows[0]["inbound"] == "ss-in"
    assert rows[0]["outbound"] == "egress-yul"
    assert rows[0]["dst_name"] == "gz-target.example"
    assert len(rej_rows) == 1, f"expected only the 1 sing-box FATAL rejected (0 cfip lines), got: {rej_rows}"
    assert rej_rows[0]["_metric_source"] == "journald:cfip"


def _run_vrl(
    program: str,
    rows: list[dict[str, Any]],
    *,
    proxy_source: str = "journald:sing-box-proxy",
    extra_env: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    vrl_path = HERE / "vector" / program
    env = {
        **os.environ,
        "OBS_HOST": "cos-lax-proxy",
        "OBS_CLASS": "cos",
        "OBS_BOOT_ID": "33333333-4444-4555-8666-777777777777",
        "OBS_PROXY_SOURCE": proxy_source,
        "OBS_CONN_LOG_IDENT": "sing-box-conn",
        **(extra_env or {}),
    }
    inp = "\n".join(json.dumps(r) for r in rows) + "\n"
    res = subprocess.run(
        ["vector", "vrl", "--print-object", "--program", str(vrl_path), "--input", "/dev/stdin"],
        input=inp,
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    return [json.loads(ln) for ln in res.stdout.splitlines() if ln.strip()]


def _run_parse_proxy_vrl(
    rows: list[dict[str, Any]], *, proxy_source: str = "journald:sing-box-proxy"
) -> list[dict[str, Any]]:
    return _run_vrl("parse_proxy.vrl", rows, proxy_source=proxy_source)


def test_parse_proxy_nested_brackets_dname_multiplex_and_redis_pubsub() -> None:
    """Regression coverage for osfiles 35587ffd9 parser sync preserving multi-proxy isolation:
    - cos-stex-proxy nested-bracket outbound/oix tags (keyed + unkeyed)
    - cos-lax-proxy DNS lookup failed & sing-box-sor redis-pubsub INFO/ERROR lines
    - cos-yul-proxy multiplex stream unknown address family error
    - DNAME DNS answers (exchanged + cached)
    - Negative boundary cases that MUST still reject
    """
    boot_hex = "33333333444445558666777777777777"
    base_us = 1798550000000000

    def rec(msg: str, unit: str, offset: int) -> dict[str, Any]:
        return {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + offset * 1000),
            "_SYSTEMD_UNIT": unit,
            "message": msg,
        }

    rows = [
        # 0: cos-stex-proxy keyed nested-bracket outbound/oix tag -> conn_line
        rec(
            "\x1b[36mINFO\x1b[0m[322358] [\x1b[38;5;38m3748481773\x1b[0m 0ms] outbound/oix[🇭🇰 香港 Fusion 11 [Advanced]]: outbound connection to page.coscene.io:443",
            "sing-box-oix.service",
            0,
        ),
        # 1: cos-stex-proxy unkeyed nested-bracket outbound/oix tag -> expected_drop
        rec(
            "\x1b[36mINFO\x1b[0m[322394] outbound/oix[🇭🇰 香港 Fusion 14 [Premium]]: outbound connection to www.gstatic.com:443",
            "sing-box-oix.service",
            1,
        ),
        # 2: cos-lax-proxy DNS lookup failed -> expected_drop
        rec(
            "+0000 2026-12-29 11:26:12 \x1b[31mERROR\x1b[0m [\x1b[38;5;132m2241367668\x1b[0m 160ms] dns: lookup failed for metadata.google.internal: (exchange6: NXDOMAIN | exchange4: NXDOMAIN)",
            "sing-box-entry.service",
            2,
        ),
        # 3: cos-yul-proxy multiplex stream error -> expected_drop
        rec(
            "+0000 2026-12-29 12:17:23 \x1b[31mERROR\x1b[0m [\x1b[38;5;156m739918988\x1b[0m 30.73s] inbound/shadowsocks[shadowtls-ss-in]: process multiplex stream: read multiplex stream request: unknown address family: 0",
            "sing-box-entry.service",
            3,
        ),
        # 4..5: DNAME DNS records (exchanged + cached) -> expected_drop
        rec(
            "+0000 2026-12-29 12:30:14 \x1b[36mINFO\x1b[0m [\x1b[38;5;224m305891536\x1b[0m 2ms] dns: exchanged DNAME smoot.apple.cn. 50 IN DNAME smoot.apple.com.",
            "sing-box-entry.service",
            4,
        ),
        rec(
            "+0000 2026-12-29 12:30:14 INFO [305891536 3ms] dns: cached DNAME smoot.apple.cn. 67 IN DNAME smoot.apple.com.",
            "sing-box-entry.service",
            5,
        ),
        # 6..7: Unkeyed sing-box-sor redis-pubsub INFO & ERROR -> expected_drop
        rec(
            "+0000 2026-12-29 11:26:01 \x1b[36mINFO\x1b[0m inbound/shadowsocks[ss-in]: redis-pubsub server listening on topic: sor-ucc-1",
            "sing-box-sor-ucc-1.service",
            6,
        ),
        rec(
            "+0000 2026-12-29 11:26:37 \x1b[31mERROR\x1b[0m inbound/shadowsocks[ss-in]: redis-pubsub subscription error, reconnecting: no messages in 10s",
            "sing-box-sor-ucc-2.service",
            7,
        ),
        # 8..12: Negative boundary cases that MUST reject
        rec(
            "+0000 2026-12-29 11:26:01 INFO inbound/vless[vless-in]: redis-pubsub server listening on topic: sor-ucc-1",
            "sing-box-sor-ucc-1.service",
            8,
        ),
        rec(
            "+0000 2026-12-29 11:26:01 INFO [12345 0ms] inbound/shadowsocks[ss-in]: redis-pubsub server listening on topic: sor-ucc-1",
            "sing-box-sor-ucc-1.service",
            9,
        ),
        rec(
            "+0000 2026-12-29 11:26:01 INFO inbound/shadowsocks[ss-in]: redis-pubsub server listening on topic: https://evil/topic",
            "sing-box-sor-ucc-1.service",
            10,
        ),
        rec(
            "+0000 2026-12-29 11:26:37 ERROR inbound/vless[vless-in]: redis-pubsub subscription error, reconnecting: no messages in 10s",
            "sing-box-sor-ucc-1.service",
            11,
        ),
        rec(
            "+0000 2026-12-29 11:26:37 ERROR inbound/shadowsocks[ss-in]: redis-pubsub subscription error, reconnecting: ",
            "sing-box-sor-ucc-1.service",
            12,
        ),
    ]

    out = _run_parse_proxy_vrl(rows, proxy_source="journald:sing-box-proxy")
    assert len(out) == len(rows)

    # Row 0: keyed nested-bracket outbound tag parses as conn_line with unit-scoped _metric_source and _proxy_unit
    assert out[0]["_proxy_kind"] == "conn_line", out[0]
    assert out[0]["outbound"] == "🇭🇰 香港 Fusion 11 [Advanced]"
    assert out[0]["dst_name"] == "page.coscene.io"
    assert out[0]["dst_port"] == 443
    assert out[0]["_proxy_unit"] == "sing-box-oix"
    assert out[0]["_metric_source"] == "journald:sing-box-oix"

    # Row 1: unkeyed nested-bracket outbound/oix line
    assert out[1]["_proxy_kind"] == "expected_drop", out[1]
    assert out[1]["_metric_source"] == "journald:sing-box-oix"

    # Rows 2..7: expected_drop with per-unit _metric_source preserved (not clobbered by OBS_PROXY_SOURCE)
    for idx in (2, 3, 4, 5, 6, 7):
        assert out[idx]["_proxy_kind"] == "expected_drop", f"row {idx} got {out[idx]}"
    assert out[2]["_metric_source"] == "journald:sing-box-entry"
    assert out[6]["_metric_source"] == "journald:sing-box-sor-ucc-1"
    assert out[7]["_metric_source"] == "journald:sing-box-sor-ucc-2"

    # Rows 8..12: MUST reject
    for idx in (8, 9, 10, 11, 12):
        assert out[idx]["_proxy_kind"] == "rejected", f"row {idx} must reject, got {out[idx]}"


def _run_parse_proxy_structured_vrl(
    rows: list[dict[str, Any]], *, proxy_source: str = "journald:sing-box-proxy"
) -> list[dict[str, Any]]:
    return _run_vrl("parse_proxy_structured.vrl", rows, proxy_source=proxy_source)


def test_parse_proxy_d6ed7c1e2_oix_catalog_and_structured_r3_a1() -> None:
    """Verify osfiles >=d6ed7c1e2 sync + outbound/oix catalog + U17 R3-A1 structured parser parity
    while preserving multi-proxy _metric_source and _proxy_unit isolation."""
    boot_hex = "33333333444445558666777777777777"
    base_us = 1798560000000000

    def rec(msg: str, unit: str, offset: int, **extra: Any) -> dict[str, Any]:
        row: dict[str, Any] = {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + offset * 1000),
            "_SYSTEMD_UNIT": unit,
            "message": msg,
        }
        row.update(extra)
        return row

    proxy_cases = [
        # --- Positive expected_drop / dns_answer cases ---
        (
            "oix_catalog_live",
            rec(
                "INFO[327704] outbound/oix[oix]: catalog: 88 nodes in 21 regions (0 new, 0 left)",
                "sing-box-oix.service",
                0,
            ),
            "expected_drop",
            "journald:sing-box-oix",
        ),
        (
            "dns_refreshed_aaaa",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: refreshed AAAA v6.example.com. 4294967295 IN AAAA 2001:db8::1",
                "sing-box-entry.service",
                1,
            ),
            "dns_answer",
            "journald:sing-box-entry",
        ),
        (
            "dns_ddr_underscore",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: exchanged A _dns.resolver.arpa. 60 IN A 192.0.2.53",
                "sing-box-entry.service",
                2,
            ),
            "expected_drop",
            "journald:sing-box-entry",
        ),
        (
            "dns_rfc2317_ptr",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: cached PTR 10.0/25.2.0.192.in-addr.arpa. 300 IN PTR host.example.org.",
                "sing-box-entry.service",
                3,
            ),
            "expected_drop",
            "journald:sing-box-entry",
        ),
        (
            "dns_dnssd_ptr",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: cached PTR _http._tcp.example.org. 60 IN PTR My\\ Printer._http._tcp.example.org.",
                "sing-box-entry.service",
                4,
            ),
            "expected_drop",
            "journald:sing-box-entry",
        ),
        (
            "dns_opt_pseudosection",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: refreshed OPT OPT PSEUDOSECTION: EDNS: version 0; flags:; udp: 1232",
                "sing-box-entry.service",
                5,
            ),
            "expected_drop",
            "journald:sing-box-entry",
        ),
        (
            "dns_caa_record",
            rec(
                '+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: cached CAA example.com. 300 IN CAA 0 issue "letsencrypt.org"',
                "sing-box-entry.service",
                6,
            ),
            "expected_drop",
            "journald:sing-box-entry",
        ),
        (
            "rp_client_session_closing",
            rec(
                "+0000 2026-12-29 11:26:06 INFO redis-pubsub client session 42 closing: deliver=12/4096B read=12/4096B sent=8192B acked=8192B",
                "sing-box-sor-ucc-1.service",
                7,
            ),
            "expected_drop",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "rp_connectack_transient",
            rec(
                "+0000 2026-12-29 11:26:38 ERROR inbound/shadowsocks[ss-in]: redis-pubsub publish ConnectAck: read tcp 192.0.2.1:44444->192.0.2.2:6379: connection reset by peer",
                "sing-box-sor-ucc-1.service",
                8,
            ),
            "expected_drop",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "rp_reconnect_channel_closed",
            rec(
                "+0000 2026-12-29 11:26:38 ERROR inbound/shadowsocks[ss-in]: redis-pubsub subscription error, reconnecting: subscription channel closed",
                "sing-box-sor-ucc-1.service",
                9,
            ),
            "expected_drop",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "rp_parse_unknown_type_max_u8",
            rec(
                "+0000 2026-12-29 11:26:38 ERROR inbound/shadowsocks[ss-in]: redis-pubsub parse: redis-pubsub: unknown message type: 255",
                "sing-box-sor-ucc-1.service",
                10,
            ),
            "expected_drop",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "rp_parse_connect_truncated",
            rec(
                "+0000 2026-12-29 11:26:38 ERROR inbound/shadowsocks[ss-in]: redis-pubsub parse: redis-pubsub: Connect truncated: need 12, have 4",
                "sing-box-sor-ucc-1.service",
                11,
            ),
            "expected_drop",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "rp_warn_session_limit_min",
            rec(
                "+0000 2026-12-29 11:26:38 WARN inbound/shadowsocks[ss-in]: redis-pubsub: rejecting connection, session limit reached: 1",
                "sing-box-sor-ucc-1.service",
                12,
            ),
            "expected_drop",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "rp_warn_session_limit_max_u32",
            rec(
                "+0000 2026-12-29 11:26:38 WARN inbound/shadowsocks[ss-in]: redis-pubsub: rejecting connection, session limit reached: 4294967295",
                "sing-box-sor-ucc-1.service",
                13,
            ),
            "expected_drop",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "rp_info_session_from",
            rec(
                "+0000 2026-12-29 11:26:01 INFO inbound/shadowsocks[ss-in]: redis-pubsub session 7 from client-alpha.1",
                "sing-box-sor-ucc-1.service",
                14,
            ),
            "expected_drop",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "rp_info_session_close_req",
            rec(
                "+0000 2026-12-29 11:26:02 INFO inbound/shadowsocks[ss-in]: redis-pubsub session 7 close requested",
                "sing-box-sor-ucc-1.service",
                15,
            ),
            "expected_drop",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "rp_info_session_timed_out",
            rec(
                "+0000 2026-12-29 11:26:03 INFO inbound/shadowsocks[ss-in]: redis-pubsub session 7 timed out",
                "sing-box-sor-ucc-1.service",
                16,
            ),
            "expected_drop",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "rp_info_session_closing",
            rec(
                "+0000 2026-12-29 11:26:04 INFO inbound/shadowsocks[ss-in]: redis-pubsub session 7 closing: deliver=1/2B read=3/4B sent=5B acked=6B",
                "sing-box-sor-ucc-1.service",
                17,
            ),
            "expected_drop",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "rp_resolved_v4",
            rec(
                "redis-pubsub: resolved redis.internal.example:6379 \u2192 192.0.2.5:6379",
                "sing-box-sor-ucc-1.service",
                18,
            ),
            "expected_drop",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "rp_resolved_v6_default_port",
            rec(
                "redis-pubsub: resolved redis.internal.example \u2192 [2001:db8::5]:6379",
                "sing-box-sor-ucc-1.service",
                19,
            ),
            "expected_drop",
            "journald:sing-box-sor-ucc-1",
        ),
        # --- Negative boundaries that MUST reject ---
        (
            "neg_oix_catalog_keyed",
            rec(
                "INFO[327704] [12345 0ms] outbound/oix[oix]: catalog: 88 nodes in 21 regions (0 new, 0 left)",
                "sing-box-oix.service",
                20,
            ),
            "rejected",
            "journald:sing-box-oix",
        ),
        (
            "neg_oix_catalog_trace",
            rec(
                "TRACE[327704] outbound/oix[oix]: catalog: 88 nodes in 21 regions (0 new, 0 left)",
                "sing-box-oix.service",
                21,
            ),
            "rejected",
            "journald:sing-box-oix",
        ),
        (
            "neg_oix_catalog_debug",
            rec(
                "DEBUG[327704] outbound/oix[oix]: catalog: 88 nodes in 21 regions (0 new, 0 left)",
                "sing-box-oix.service",
                22,
            ),
            "rejected",
            "journald:sing-box-oix",
        ),
        (
            "neg_oix_catalog_warn",
            rec(
                "WARN[327704] outbound/oix[oix]: catalog: 88 nodes in 21 regions (0 new, 0 left)",
                "sing-box-oix.service",
                23,
            ),
            "rejected",
            "journald:sing-box-oix",
        ),
        (
            "neg_oix_catalog_error",
            rec(
                "ERROR[327704] outbound/oix[oix]: catalog: 88 nodes in 21 regions (0 new, 0 left)",
                "sing-box-oix.service",
                24,
            ),
            "rejected",
            "journald:sing-box-oix",
        ),
        (
            "neg_oix_catalog_wrong_proto",
            rec(
                "INFO[327704] outbound/direct[oix]: catalog: 88 nodes in 21 regions (0 new, 0 left)",
                "sing-box-oix.service",
                25,
            ),
            "rejected",
            "journald:sing-box-oix",
        ),
        (
            "neg_oix_catalog_endpoint_kind",
            rec(
                "INFO[327704] endpoint/oix[oix]: catalog: 88 nodes in 21 regions (0 new, 0 left)",
                "sing-box-oix.service",
                26,
            ),
            "rejected",
            "journald:sing-box-oix",
        ),
        (
            "neg_oix_catalog_u32_overflow_nodes",
            rec(
                "INFO[327704] outbound/oix[oix]: catalog: 4294967296 nodes in 21 regions (0 new, 0 left)",
                "sing-box-oix.service",
                27,
            ),
            "rejected",
            "journald:sing-box-oix",
        ),
        (
            "neg_oix_catalog_u32_overflow_regions",
            rec(
                "INFO[327704] outbound/oix[oix]: catalog: 88 nodes in 4294967296 regions (0 new, 0 left)",
                "sing-box-oix.service",
                28,
            ),
            "rejected",
            "journald:sing-box-oix",
        ),
        (
            "neg_oix_catalog_u32_overflow_added",
            rec(
                "INFO[327704] outbound/oix[oix]: catalog: 88 nodes in 21 regions (4294967296 new, 0 left)",
                "sing-box-oix.service",
                29,
            ),
            "rejected",
            "journald:sing-box-oix",
        ),
        (
            "neg_oix_catalog_u32_overflow_left",
            rec(
                "INFO[327704] outbound/oix[oix]: catalog: 88 nodes in 21 regions (0 new, 4294967296 left)",
                "sing-box-oix.service",
                30,
            ),
            "rejected",
            "journald:sing-box-oix",
        ),
        (
            "neg_oix_catalog_unicode_digit",
            rec(
                "INFO[327704] outbound/oix[oix]: catalog: \u06688 nodes in 21 regions (0 new, 0 left)",
                "sing-box-oix.service",
                31,
            ),
            "rejected",
            "journald:sing-box-oix",
        ),
        (
            "neg_oix_catalog_ansi_body",
            rec(
                "INFO[327704] outbound/oix[oix]: catalog: \x1b[31m88\x1b[0m nodes in 21 regions (0 new, 0 left)",
                "sing-box-oix.service",
                32,
            ),
            "rejected",
            "journald:sing-box-oix",
        ),
        (
            "neg_oix_catalog_extra",
            rec(
                "INFO[327704] outbound/oix[oix]: catalog: 88 nodes in 21 regions (0 new, 0 left) extra",
                "sing-box-oix.service",
                33,
            ),
            "rejected",
            "journald:sing-box-oix",
        ),
        (
            "neg_rp_noauth_connectack",
            rec(
                "+0000 2026-12-29 11:26:37 ERROR inbound/shadowsocks[ss-in]: redis-pubsub publish ConnectAck: NOAUTH Authentication required.",
                "sing-box-sor-ucc-1.service",
                34,
            ),
            "rejected",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "neg_rp_noauth_reconnect",
            rec(
                "+0000 2026-12-29 11:26:37 ERROR inbound/shadowsocks[ss-in]: redis-pubsub subscription error, reconnecting: NOAUTH Authentication required.",
                "sing-box-sor-ucc-1.service",
                35,
            ),
            "rejected",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "neg_rp_parse_type_256",
            rec(
                "+0000 2026-12-29 11:26:37 ERROR inbound/shadowsocks[ss-in]: redis-pubsub parse: redis-pubsub: unknown message type: 256",
                "sing-box-sor-ucc-1.service",
                36,
            ),
            "rejected",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "neg_rp_warn_limit_zero",
            rec(
                "+0000 2026-12-29 11:26:37 WARN inbound/shadowsocks[ss-in]: redis-pubsub: rejecting connection, session limit reached: 0",
                "sing-box-sor-ucc-1.service",
                37,
            ),
            "rejected",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "neg_rp_warn_limit_overflow",
            rec(
                "+0000 2026-12-29 11:26:37 WARN inbound/shadowsocks[ss-in]: redis-pubsub: rejecting connection, session limit reached: 4294967296",
                "sing-box-sor-ucc-1.service",
                38,
            ),
            "rejected",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "neg_rp_info_session_sid_overflow",
            rec(
                "+0000 2026-12-29 11:26:01 INFO inbound/shadowsocks[ss-in]: redis-pubsub session 4294967296 timed out",
                "sing-box-sor-ucc-1.service",
                39,
            ),
            "rejected",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "neg_rp_info_session_bad_cid",
            rec(
                "+0000 2026-12-29 11:26:01 INFO inbound/shadowsocks[ss-in]: redis-pubsub session 7 from https://evil.example/tok",
                "sing-box-sor-ucc-1.service",
                40,
            ),
            "rejected",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "neg_rp_client_session_sid_overflow",
            rec(
                "+0000 2026-12-29 11:26:06 INFO redis-pubsub client session 4294967296 closing: deliver=12/4096B read=12/4096B sent=8192B acked=8192B",
                "sing-box-sor-ucc-1.service",
                41,
            ),
            "rejected",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "neg_rp_resolved_port_mismatch",
            rec(
                "redis-pubsub: resolved redis.internal.example:6379 \u2192 192.0.2.5:6380",
                "sing-box-sor-ucc-1.service",
                42,
            ),
            "rejected",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "neg_dns_ttl_u32_overflow",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: refreshed A api.example.com. 4294967296 IN A 192.0.2.1",
                "sing-box-entry.service",
                43,
            ),
            "rejected",
            "journald:sing-box-entry",
        ),
        (
            "neg_dns_nr_rrtype_mismatch",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: refreshed DNAME x.example. 60 IN CNAME y.example.",
                "sing-box-entry.service",
                44,
            ),
            "rejected",
            "journald:sing-box-entry",
        ),
        (
            "neg_dns_nr_ttl_overflow",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: cached CNAME x.example. 4294967296 IN CNAME y.example.",
                "sing-box-entry.service",
                45,
            ),
            "rejected",
            "journald:sing-box-entry",
        ),
        (
            "neg_dns_nr_non_arpa_slash",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: cached PTR 10.0/25.example.com. 300 IN PTR host.example.org.",
                "sing-box-entry.service",
                46,
            ),
            "rejected",
            "journald:sing-box-entry",
        ),
        (
            "neg_dns_nr_cname_ptr_escape",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: cached CNAME a.example.org. 60 IN CNAME My\\ Printer.example.org.",
                "sing-box-entry.service",
                47,
            ),
            "rejected",
            "journald:sing-box-entry",
        ),
    ]
    out = _run_parse_proxy_vrl([c[1] for c in proxy_cases], proxy_source="journald:sing-box-proxy")
    assert len(out) == len(proxy_cases)
    for (name, _, exp_kind, exp_src), got in zip(proxy_cases, out):
        assert got["_proxy_kind"] == exp_kind, f"{name}: expected {exp_kind}, got {got}"
        assert got["_metric_source"] == exp_src, f"{name}: expected {exp_src}, got {got}"
    assert out[1]["_dns_ttl"] == 3600 and out[1]["_proxy_unit"] == "sing-box-entry", out[1]

    # U17 + R3-A1 parity on parse_proxy_structured.vrl
    def jconn(doc: dict[str, Any], unit: str, offset: int, **extra: Any) -> dict[str, Any]:
        base = {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + offset * 1000),
            "_SYSTEMD_UNIT": unit,
            "_TRANSPORT": "journal",
            "SYSLOG_IDENTIFIER": "sing-box-conn",
            "message": json.dumps(doc),
        }
        base.update(extra)
        return base

    struct_cases: list[tuple[str, dict[str, Any], str]] = [
        (
            "struct_dns_refreshed_a_ttl0",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: refreshed A api.example.com. 0 IN A 192.0.2.10",
                "sing-box-entry.service",
                60,
            ),
            "dns_answer",
        ),
        (
            "struct_dns_refreshed_aaaa_max_u32",
            rec(
                "+0000 2026-12-29 12:30:14 \x1b[36mINFO\x1b[0m [\x1b[38;5;38m305891536\x1b[0m 2ms] dns: refreshed AAAA v6.example.com. 4294967295 IN AAAA 2001:db8::1",
                "sing-box-entry.service",
                61,
            ),
            "dns_answer",
        ),
        (
            "neg_struct_dns_error_level_spoof",
            rec(
                "ERROR [305891536 2ms] dns: refreshed A evil.example.com. 120 IN A 192.0.2.99",
                "sing-box-entry.service",
                62,
            ),
            "ignore",
        ),
        (
            "neg_struct_dns_unanchored_suffix",
            rec(
                "ERROR [305891536 2ms] bad user: dns: refreshed A evil.example.com. 120 IN A 192.0.2.99",
                "sing-box-entry.service",
                63,
            ),
            "ignore",
        ),
        (
            "neg_struct_dns_ansi_in_body_ttl",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: refreshed A api.example.com. \x1b[31m60\x1b[0m IN A 192.0.2.10",
                "sing-box-entry.service",
                64,
            ),
            "rejected",
        ),
        (
            "neg_struct_dns_numeric_hyphen_tld",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: refreshed A a.1-2. 60 IN A 192.0.2.10",
                "sing-box-entry.service",
                65,
            ),
            "ignore",
        ),
        (
            "neg_struct_dns_ttl_u32_overflow_refreshed",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: refreshed A api.example.com. 4294967296 IN A 192.0.2.10",
                "sing-box-entry.service",
                66,
            ),
            "ignore",
        ),
        (
            "neg_struct_dns_ttl_u32_overflow_exchanged",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: exchanged A api.example.com. 4294967296 IN A 192.0.2.10",
                "sing-box-entry.service",
                67,
            ),
            "ignore",
        ),
        (
            "neg_struct_dns_ttl_i64_overflow",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: exchanged A api.example.com. 9223372036854775808 IN A 192.0.2.10",
                "sing-box-entry.service",
                68,
            ),
            "ignore",
        ),
        (
            "neg_struct_dns_ttl_unicode_digit",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: cached A api.example.com. \u0666\u0660 IN A 192.0.2.10",
                "sing-box-entry.service",
                69,
            ),
            "ignore",
        ),
        (
            "neg_struct_dns_rr_mismatch",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: refreshed AAAA api.example.com. 60 IN A 192.0.2.10",
                "sing-box-entry.service",
                70,
            ),
            "ignore",
        ),
        (
            "neg_struct_dns_ts_overflow_no_abort",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: refreshed A api.example.com. 60 IN A 192.0.2.10",
                "sing-box-entry.service",
                71,
                __REALTIME_TIMESTAMP="9223372036854775807",
            ),
            "ignore",
        ),
        (
            "struct_routine_oix_catalog_ignored",
            rec(
                "INFO[327704] outbound/oix[oix]: catalog: 88 nodes in 21 regions (0 new, 0 left)",
                "sing-box-oix.service",
                72,
            ),
            "ignore",
        ),
        (
            "struct_conn_valid_u17_profile_derived",
            jconn(
                {
                    "conn_log_v": 1,
                    "conn_id": "101",
                    "inbound": "tun-in",
                    "outbound": "direct",
                    "dst_ip": "192.0.2.10",
                    "dst_port": 443,
                    "process_path": "/home/caoer115/.local/share/ucc/profiles/alpha-1/bin/tool",
                    "profile": "spoofed-profile",
                },
                "sing-box-entry.service",
                73,
            ),
            "structured_conn",
        ),
        (
            "struct_conn_valid_ip_single_label_dst_preserved",
            jconn(
                {
                    "conn_log_v": 1,
                    "conn_id": "102",
                    "inbound": "tun-in",
                    "outbound": "direct",
                    "dst_ip": "192.0.2.20",
                    "dst_port": 443,
                    "dst_name": "localhost",
                    "dst_name_source": "sniff",
                },
                "sing-box-entry.service",
                74,
            ),
            "structured_conn",
        ),
        (
            "struct_conn_sentinel_without_ip_source_none",
            jconn(
                {
                    "conn_log_v": 1,
                    "conn_id": "103",
                    "inbound": "tun-in",
                    "outbound": "direct",
                    "dst_port": 443,
                    "dst_name": "invalid.invalid",
                    "dst_name_source": "none",
                },
                "sing-box-entry.service",
                75,
            ),
            "structured_conn",
        ),
        (
            "neg_struct_conn_non_journal_transport",
            jconn(
                {
                    "conn_log_v": 1,
                    "conn_id": "104",
                    "inbound": "tun-in",
                    "outbound": "direct",
                    "dst_ip": "192.0.2.10",
                    "dst_port": 443,
                },
                "sing-box-entry.service",
                76,
                _TRANSPORT="stdout",
            ),
            "rejected",
        ),
        (
            "neg_struct_conn_bad_version",
            jconn(
                {
                    "conn_log_v": 2,
                    "conn_id": "105",
                    "inbound": "tun-in",
                    "outbound": "direct",
                    "dst_ip": "192.0.2.10",
                    "dst_port": 443,
                },
                "sing-box-entry.service",
                77,
            ),
            "rejected",
        ),
        (
            "neg_struct_conn_cid_u32_overflow",
            jconn(
                {
                    "conn_log_v": 1,
                    "conn_id": "4294967296",
                    "inbound": "tun-in",
                    "outbound": "direct",
                    "dst_ip": "192.0.2.10",
                    "dst_port": 443,
                },
                "sing-box-entry.service",
                78,
            ),
            "rejected",
        ),
        (
            "neg_struct_conn_ts_overflow_no_abort",
            jconn(
                {
                    "conn_log_v": 1,
                    "conn_id": "106",
                    "inbound": "tun-in",
                    "outbound": "direct",
                    "dst_ip": "192.0.2.10",
                    "dst_port": 443,
                },
                "sing-box-entry.service",
                79,
                __REALTIME_TIMESTAMP="9223372036854775807",
            ),
            "rejected",
        ),
        (
            "neg_struct_conn_unexpected_ident_with_conn_log_v",
            jconn(
                {
                    "conn_log_v": 1,
                    "conn_id": "107",
                    "inbound": "tun-in",
                    "outbound": "direct",
                    "dst_ip": "192.0.2.10",
                    "dst_port": 443,
                },
                "sing-box-entry.service",
                80,
                SYSLOG_IDENTIFIER="sing-box",
            ),
            "rejected",
        ),
        (
            "neg_struct_conn_stdout_misconfig_with_conn_log_v",
            jconn(
                {
                    "conn_log_v": 1,
                    "conn_id": "108",
                    "inbound": "tun-in",
                    "outbound": "direct",
                    "dst_ip": "192.0.2.10",
                    "dst_port": 443,
                },
                "sing-box-entry.service",
                81,
                _TRANSPORT="stdout",
                SYSLOG_IDENTIFIER="sing-box",
            ),
            "rejected",
        ),
        (
            "struct_connlog_warn_sink_failure",
            rec(
                "ERROR conn-log: conn_log write failed: disk full (dropped_delta=5, dropped=5, write_errors=1)",
                "sing-box-entry.service",
                82,
            ),
            "connlog_warn",
        ),
    ]
    sout = _run_parse_proxy_structured_vrl(
        [c[1] for c in struct_cases], proxy_source="journald:sing-box-proxy"
    )
    assert len(sout) == len(struct_cases)
    s_by_name: dict[str, dict[str, Any]] = {}
    for (name, _, exp_kind), got in zip(struct_cases, sout):
        assert got["_proxy_kind"] == exp_kind, f"{name}: expected {exp_kind}, got {got}"
        if exp_kind in ("rejected", "connlog_warn", "dns_answer", "structured_conn"):
            assert got.get("_metric_source") == "journald:sing-box-entry", f"{name}: missing source {got}"
        s_by_name[name] = got
    assert s_by_name["struct_dns_refreshed_a_ttl0"]["_dns_ttl"] == 60
    assert s_by_name["struct_dns_refreshed_a_ttl0"]["_dns_fqdn"] == "api.example.com"
    assert s_by_name["struct_dns_refreshed_a_ttl0"]["_dns_ip"] == "192.0.2.10"
    assert s_by_name["struct_dns_refreshed_a_ttl0"]["_proxy_unit"] == "sing-box-entry"
    assert s_by_name["struct_dns_refreshed_aaaa_max_u32"]["_dns_ttl"] == 3600
    assert s_by_name["struct_dns_refreshed_aaaa_max_u32"]["_dns_fqdn"] == "v6.example.com"
    assert s_by_name["struct_dns_refreshed_aaaa_max_u32"]["_dns_ip"] == "2001:db8::1"
    assert s_by_name["struct_dns_refreshed_aaaa_max_u32"]["_proxy_unit"] == "sing-box-entry"
    assert s_by_name["struct_connlog_warn_sink_failure"]["connlog_dropped_delta"] == 5
    assert s_by_name["struct_connlog_warn_sink_failure"]["connlog_write_error"] == 1
    # Derived profile wins over untrusted doc.profile
    assert s_by_name["struct_conn_valid_u17_profile_derived"]["profile"] == "alpha-1"
    assert s_by_name["struct_conn_valid_u17_profile_derived"]["_proxy_unit"] == "sing-box-entry"
    # Valid IP + single-label dst_name preserves IP and clears dst_name
    single_lbl = s_by_name["struct_conn_valid_ip_single_label_dst_preserved"]
    assert single_lbl["dst_ip"] == "192.0.2.20"
    assert "dst_name" not in single_lbl and single_lbl["dst_name_source"] == "none", single_lbl
    # invalid.invalid sentinel without IP stays dst_name_source="none"
    sentinel = s_by_name["struct_conn_sentinel_without_ip_source_none"]
    assert sentinel["dst_name"] == "invalid.invalid" and sentinel["dst_name_source"] == "none", sentinel

    # Custom OBS_CONN_LOG_IDENT override works cleanly
    custom_out = _run_vrl(
        "parse_proxy_structured.vrl",
        [
            jconn(
                {
                    "conn_log_v": 1,
                    "conn_id": "109",
                    "inbound": "tun-in",
                    "outbound": "direct",
                    "dst_ip": "192.0.2.10",
                    "dst_port": 443,
                },
                "sing-box-entry.service",
                83,
                SYSLOG_IDENTIFIER="sing-box-custom",
            )
        ],
        extra_env={"OBS_CONN_LOG_IDENT": "sing-box-custom"},
    )
    assert custom_out[0]["_proxy_kind"] == "structured_conn", custom_out[0]

    # Empty _SYSTEMD_UNIT + empty OBS_PROXY_SOURCE must fall back to "journald:proxy" / "proxy" in BOTH parsers
    fb_row = rec(
        "+0000 2026-12-29 12:30:14 INFO [1 1ms] dns: refreshed A fb.example.com. 60 IN A 192.0.2.55",
        "",
        90,
    )
    for prog in ("parse_proxy.vrl", "parse_proxy_structured.vrl"):
        fb_out = _run_vrl(prog, [fb_row], proxy_source="")
        assert fb_out[0]["_proxy_kind"] == "dns_answer", f"{prog}: {fb_out[0]}"
        assert fb_out[0]["_metric_source"] == "journald:proxy", f"{prog}: {fb_out[0]}"
        assert fb_out[0]["_proxy_unit"] == "proxy", f"{prog}: {fb_out[0]}"


def test_structured_proxy_u17_dns_join_redaction_and_multi_proxy_isolation(tmp_path: Path) -> None:
    """End-to-end U17 structured pipeline (`parse_proxy_structured.vrl -> proxy_route -> dns_cache.lua -> finalize_conn.vrl`):
    - Multi-proxy DNS + event_id isolation on colliding conn_id/dst_ip/timestamp
    - Producer dst_name_source='dns' verified against refreshed DNS cache vs isolated unverified miss/mismatch -> partial
    - Isolated Contract § 1 `?`-query and NixOS `/run/current-system/sw/bin` argv redaction per field
    - `connlog_warn` routed to `connlog_drop`/`connlog_err` and stdout `conn_log_v` misconfig routed visibly to `rejected` (matching `mk-shipper-config.nix`)
    """
    vrl = HERE / "vector"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    in_file = tmp_path / "in.ndjson"
    out_file = tmp_path / "out.ndjson"
    rej_file = tmp_path / "rej.ndjson"
    warn_file = tmp_path / "connlog_warn.ndjson"

    boot_id = "44444444-5555-4666-8777-888888888888"
    boot_hex = boot_id.replace("-", "")
    base_us = 1798570000000000

    def txt(msg: str, unit: str, offset: int) -> dict[str, Any]:
        return {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + offset * 1000),
            "_SYSTEMD_UNIT": unit,
            "_TRANSPORT": "stdout",
            "SYSLOG_IDENTIFIER": "sing-box",
            "message": msg,
        }

    def jconn(doc: dict[str, Any], unit: str, offset: int, **extra: Any) -> dict[str, Any]:
        row = {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + offset * 1000),
            "_SYSTEMD_UNIT": unit,
            "_TRANSPORT": "journal",
            "SYSLOG_IDENTIFIER": "sing-box-conn",
            "message": json.dumps(doc),
        }
        row.update(extra)
        return row

    events = [
        # Daemon A refreshes alpha.example -> 198.51.100.20; spoofed ERROR line must NOT overwrite it
        txt(
            "+0000 2026-12-29 12:30:14 INFO [1 1ms] dns: refreshed A alpha.example. 120 IN A 198.51.100.20",
            "sing-box-entry.service",
            0,
        ),
        txt(
            "ERROR [1 1ms] spoof: dns: refreshed A evil.example. 3600 IN A 198.51.100.20",
            "sing-box-entry.service",
            1,
        ),
        # Daemon B refreshes beta.example -> SAME IP 198.51.100.20
        txt(
            "+0000 2026-12-29 12:30:14 INFO [2 1ms] dns: refreshed A beta.example. 120 IN A 198.51.100.20",
            "sing-box-cfip.service",
            0,
        ),
        # Conn 1 (Daemon A, conn_id=42): producer claims dst_name_source="dns" -> verified via cache!
        jconn(
            {
                "conn_log_v": 1,
                "conn_id": "42",
                "inbound": "tun-in",
                "outbound": "out-alpha",
                "dst_ip": "198.51.100.20",
                "dst_port": 443,
                "dst_name": "alpha.example",
                "dst_name_source": "dns",
                "process_path": "/home/caoer115/.local/share/ucc/profiles/p-alpha/bin/app",
                "profile": "spoofed-ignore-me",
            },
            "sing-box-entry.service",
            10,
        ),
        # Conn 2 (Daemon B, SAME conn_id=42, SAME ts, SAME dst_ip, single-label dst_name="localhost"):
        # clears "localhost" and joins beta.example from Daemon B's isolated cache; distinct event_id!
        jconn(
            {
                "conn_log_v": 1,
                "conn_id": "42",
                "inbound": "tun-in",
                "outbound": "out-beta",
                "dst_ip": "198.51.100.20",
                "dst_port": 443,
                "dst_name": "localhost",
                "dst_name_source": "sniff",
                "process_path": "/tmp/profiles/victim/app",
            },
            "sing-box-cfip.service",
            10,
        ),
        # Conn 3 (isolated unverified dst_name_source="dns" cache miss -> partial=True, no dst_name)
        jconn(
            {
                "conn_log_v": 1,
                "conn_id": "98",
                "inbound": "tun-in",
                "outbound": "out-dns-miss",
                "dst_ip": "198.51.100.99",
                "dst_port": 443,
                "dst_name": "unverified.example",
                "dst_name_source": "dns",
            },
            "sing-box-entry.service",
            20,
        ),
        # Conn 4 (isolated dst_name_source="dns" cache mismatch -> partial=True, cached FQDN wins)
        jconn(
            {
                "conn_log_v": 1,
                "conn_id": "99",
                "inbound": "tun-in",
                "outbound": "out-dns-mismatch",
                "dst_ip": "198.51.100.20",
                "dst_port": 443,
                "dst_name": "wrong.example",
                "dst_name_source": "dns",
            },
            "sing-box-entry.service",
            21,
        ),
        # Conns 5..9: isolated per-field redaction (os_user, inbound_user, process_path ?, cgroup ?, NixOS sw/bin argv)
        jconn(
            {
                "conn_log_v": 1,
                "conn_id": "100",
                "inbound": "tun-in",
                "outbound": "out-red-ou",
                "dst_ip": "198.51.100.20",
                "dst_port": 443,
                "os_user": "alice?tok=secret1",
            },
            "sing-box-entry.service",
            22,
        ),
        jconn(
            {
                "conn_log_v": 1,
                "conn_id": "101",
                "inbound": "tun-in",
                "outbound": "out-red-iu",
                "dst_ip": "198.51.100.20",
                "dst_port": 443,
                "inbound_user": "bob?key=secret2",
            },
            "sing-box-entry.service",
            23,
        ),
        jconn(
            {
                "conn_log_v": 1,
                "conn_id": "102",
                "inbound": "tun-in",
                "outbound": "out-red-pp",
                "dst_ip": "198.51.100.20",
                "dst_port": 443,
                "process_path": "/opt/app/bin?api_key=secret3",
            },
            "sing-box-entry.service",
            24,
        ),
        jconn(
            {
                "conn_log_v": 1,
                "conn_id": "103",
                "inbound": "tun-in",
                "outbound": "out-red-cg",
                "dst_ip": "198.51.100.20",
                "dst_port": 443,
                "cgroup": "/system.slice/app.service?pw=secret4",
            },
            "sing-box-entry.service",
            25,
        ),
        jconn(
            {
                "conn_log_v": 1,
                "conn_id": "104",
                "inbound": "tun-in",
                "outbound": "out-red-nixbin",
                "dst_ip": "198.51.100.20",
                "dst_port": 443,
                "process_path": "/run/current-system/sw/bin/git clone secret5",
            },
            "sing-box-entry.service",
            26,
        ),
        # Rejected events: connlog_warn sink failure + misconfigured stdout conn_log_v JSON
        txt(
            "ERROR conn-log: conn_log write failed: disk full (dropped_delta=5, dropped=5, write_errors=1)",
            "sing-box-entry.service",
            30,
        ),
        jconn(
            {
                "conn_log_v": 1,
                "conn_id": "105",
                "inbound": "tun-in",
                "outbound": "out-misconfig",
                "dst_ip": "198.51.100.20",
                "dst_port": 443,
            },
            "sing-box-entry.service",
            31,
            _TRANSPORT="stdout",
            SYSLOG_IDENTIFIER="sing-box",
        ),
    ]
    in_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    cfg = f"""
data_dir = {json.dumps(str(data_dir))}

[sources.in]
type = "file"
include = [{json.dumps(str(in_file))}]
read_from = "beginning"

[transforms.parse_in]
type = "remap"
inputs = ["in"]
source = '. = parse_json!(.message)'

[transforms.proxy_parse]
type = "remap"
inputs = ["parse_in"]
source = {json.dumps((vrl / "parse_proxy_structured.vrl").read_text(encoding="utf-8"))}

[transforms.proxy_route]
type = "route"
inputs = ["proxy_parse"]
[transforms.proxy_route.route]
to_dns_cache = '._proxy_kind == "structured_conn" || ._proxy_kind == "dns_answer"'
rejected = '._proxy_kind == "rejected"'
connlog_drop = '._proxy_kind == "connlog_warn" && (int(.connlog_dropped_delta) ?? 0) > 0'
connlog_err = '._proxy_kind == "connlog_warn" && (int(.connlog_write_error) ?? 0) > 0'

[transforms.proxy_dns_cache]
type = "lua"
version = "2"
inputs = ["proxy_route.to_dns_cache"]
hooks.process = "process"
source = {json.dumps((vrl / "dns_cache.lua").read_text(encoding="utf-8"))}

[transforms.conn_finalize]
type = "remap"
inputs = ["proxy_dns_cache"]
source = {json.dumps((vrl / "finalize_conn.vrl").read_text(encoding="utf-8"))}

[transforms.conn_keep]
type = "filter"
inputs = ["conn_finalize"]
condition = "._drop_event != true && ._conn_rejected != true"

[sinks.out]
type = "file"
inputs = ["conn_keep"]
path = {json.dumps(str(out_file))}
encoding.codec = "json"

[sinks.rej]
type = "file"
inputs = ["proxy_route.rejected"]
path = {json.dumps(str(rej_file))}
encoding.codec = "json"

[sinks.warn]
type = "file"
inputs = ["proxy_route.connlog_drop"]
path = {json.dumps(str(warn_file))}
encoding.codec = "json"
"""
    cfg_path = tmp_path / "vector-structured.toml"
    cfg_path.write_text(cfg, encoding="utf-8")

    env = {
        **os.environ,
        "OBS_HOST": "cos-stex-proxy",
        "OBS_CLASS": "cos",
        "OBS_BOOT_ID": boot_id,
        "OBS_PROXY_SOURCE": "journald:sing-box-proxy",
        "OBS_PROXY_MULTI": "1",
        "OBS_CONN_LOG_IDENT": "sing-box-conn",
    }
    proc = subprocess.Popen(["vector", "--quiet", "--config", str(cfg_path)], env=env)
    try:
        deadline = time.monotonic() + 30.0
        rows: list[dict[str, Any]] = []
        rej_rows: list[dict[str, Any]] = []
        warn_rows: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            if out_file.exists() and rej_file.exists() and warn_file.exists():
                lines = [ln for ln in out_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                rlines = [ln for ln in rej_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                wlines = [ln for ln in warn_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if len(lines) >= 9 and len(rlines) >= 1 and len(wlines) >= 1:
                    rows = [json.loads(ln) for ln in lines]
                    rej_rows = [json.loads(ln) for ln in rlines]
                    warn_rows = [json.loads(ln) for ln in wlines]
                    break
            time.sleep(0.2)
    finally:
        proc.terminate()
        proc.wait(timeout=5)

    assert len(rows) == 9, f"expected 9 finalized structured conn events, got: {rows}"
    by_out = {r["outbound"]: r for r in rows}

    a = by_out["out-alpha"]
    assert a["dst_name"] == "alpha.example" and a["dst_name_source"] == "dns", a
    assert a["partial"] is False, a
    assert a["profile"] == "p-alpha", a

    b = by_out["out-beta"]
    assert b["dst_name"] == "beta.example" and b["dst_name_source"] == "dns", b
    assert b["partial"] is False, b
    assert "profile" not in b, f"unanchored /tmp/profiles must not spoof profile: {b}"
    assert a["event_id"] != b["event_id"], f"colliding multi-proxy event_ids: {a['event_id']}"

    # Isolated unverified DNS cache miss & cache mismatch both flip partial=True without redaction confounders
    miss = by_out["out-dns-miss"]
    assert miss["partial"] is True and "dst_name" not in miss and miss["dst_name_source"] == "none", miss
    mismatch = by_out["out-dns-mismatch"]
    assert mismatch["partial"] is True and mismatch["dst_name"] == "alpha.example" and mismatch["dst_name_source"] == "dns", mismatch

    # Isolated per-field redaction assertions
    for out_key, fld in (
        ("out-red-ou", "os_user"),
        ("out-red-iu", "inbound_user"),
        ("out-red-pp", "process_path"),
        ("out-red-cg", "cgroup"),
        ("out-red-nixbin", "process_path"),
    ):
        ev = by_out[out_key]
        assert ev["partial"] is True, f"{out_key}: must set partial=True: {ev}"
        assert fld not in ev, f"{out_key}: {fld} must be redacted: {ev}"
        assert "secret" not in json.dumps(ev), f"{out_key}: secret leaked: {ev}"

    # Verify stdout conn_log_v routes to rejected and connlog_warn routes to connlog_drop with per-unit source
    assert len(rej_rows) == 1, f"expected 1 rejected row, got: {rej_rows}"
    assert rej_rows[0]["_proxy_kind"] == "rejected"
    assert rej_rows[0]["_metric_source"] == "journald:sing-box-entry"
    assert len(warn_rows) == 1, f"expected 1 connlog_warn row, got: {warn_rows}"
    assert warn_rows[0]["_proxy_kind"] == "connlog_warn"
    assert warn_rows[0]["connlog_dropped_delta"] == 5
    assert warn_rows[0]["connlog_write_error"] == 1
    assert warn_rows[0]["_metric_source"] == "journald:sing-box-entry"


def _nix_eval_json(expr: str) -> Any:
    nix = shutil.which("nix")
    assert nix is not None, "nix not found on PATH"
    cp = subprocess.run(
        [nix, "eval", "--impure", "--json", "--expr", expr],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert cp.returncode == 0, f"nix eval failed (rc={cp.returncode}):\n{cp.stderr}"
    return json.loads(cp.stdout)


def _nix_eval_expect_fail(expr: str, expected_substr: str) -> None:
    nix = shutil.which("nix")
    assert nix is not None, "nix not found on PATH"
    cp = subprocess.run(
        [nix, "eval", "--impure", "--json", "--expr", expr],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert cp.returncode != 0, f"expected nix eval to fail with {expected_substr!r}, got stdout: {cp.stdout[:200]}"
    assert expected_substr in cp.stderr, f"expected {expected_substr!r} in stderr, got:\n{cp.stderr}"


def _nix_prelude() -> str:
    repo_str = json.dumps(str(REPO_ROOT))
    return f"""
let
  repo = {repo_str};
  lock = builtins.fromJSON (builtins.readFile (repo + "/flake.lock"));
  np = lock.nodes.${{lock.nodes.root.inputs.nixpkgs}}.locked;
  nixpkgs = builtins.fetchTree {{ inherit (np) type owner repo rev narHash; }};
  pkgs = import nixpkgs {{ system = builtins.currentSystem; }};
  lib = pkgs.lib;
  nixosStub = hostName: ({{ ... }}: {{
    options.networking.hostName = lib.mkOption {{ type = lib.types.str; default = hostName; }};
    options.security.sudo.package = lib.mkOption {{ type = lib.types.package; default = pkgs.sudo; }};
    options.assertions = lib.mkOption {{ type = lib.types.listOf lib.types.anything; default = []; }};
    options.users = lib.mkOption {{ type = lib.types.anything; default = {{}}; }};
    options.systemd = lib.mkOption {{ type = lib.types.anything; default = {{}}; }};
  }});
  evalShipper = hostName: shipperCfg: (lib.evalModules {{
    specialArgs = {{ inherit pkgs; }};
    modules = [
      (nixosStub hostName)
      (repo + "/modules/obs/shipper.nix")
      {{ osf.obs.shipper = {{ enable = true; host = hostName; }} // shipperCfg; }}
    ];
  }}).config;
  mkConfig = hostName: shipperCfg:
    let cfg = (evalShipper hostName shipperCfg).osf.obs.shipper;
    in import (repo + "/modules/obs/mk-shipper-config.nix") {{
      inherit lib pkgs cfg;
      sudoPkg = pkgs.sudo;
    }};
"""


def test_mk_shipper_config_nix_eval_u17_and_assertions(tmp_path: Path) -> None:
    """R3-1 + R3-3: evaluate shipper.nix + mk-shipper-config.nix directly, validate rendered
    structured & reduced Vector configs, and enforce proxyConnLogIdentifier / reserved-source
    / proxyMessageRegex assertions."""
    singbox_re = (
        r"^(?:(?:[-+]\d{4}\s+)?\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+"
        r"(?:TRACE|DEBUG|INFO|WARN|ERROR|FATAL|PANIC)|"
        r"(?:TRACE|DEBUG|INFO|WARN|ERROR|FATAL|PANIC)\[\d+\])\s+"
    )
    expr = _nix_prelude() + f"""
  structBuilt = mkConfig "cos-gz-proxy" {{
    class = "cos";
    enableProxy = true;
    proxyUnit = "cfip.service";
    extraProxyUnits = [ "sing-box-entry.service" ];
    proxyStructured = true;
    proxyConnLogIdentifier = "sing-box-conn";
    proxyMessageRegex = {json.dumps(singbox_re)};
    canary.enable = false;
  }};
  reducedBuilt = mkConfig "cos-stex-proxy" {{
    class = "cos";
    enableProxy = true;
    proxyUnit = "sing-box-entry";
    proxyStructured = false;
    connLogIdent = "sing-box-conn";
    canary.enable = false;
  }};
  disabledCollisionOk = mkConfig "hv-no-proxy" {{
    class = "hypervisor";
    enableProxy = false;
    proxyUnit = "auth.service";
    canary.enable = false;
  }};
  vec57Built = mkConfig "vec57-host" {{
    class = "cos";
    package = pkgs.vector // {{ version = "0.57.0"; }};
    enableProxy = true;
    proxyUnit = "sing-box-entry.service";
    canary.enable = false;
  }};
  vecVersionlessBuilt = mkConfig "vec-nolabel-host" {{
    class = "cos";
    package = builtins.removeAttrs pkgs.vector [ "version" ];
    enableProxy = true;
    proxyUnit = "sing-box-entry.service";
    canary.enable = false;
  }};
  vec58Built = mkConfig "vec58-host" {{
    class = "cos";
    package = pkgs.vector // {{ version = "0.58.0"; }};
    enableProxy = true;
    proxyUnit = "sing-box-entry.service";
    canary.enable = false;
  }};
in {{
  structured = structBuilt.vectorSettings;
  reduced = reducedBuilt.vectorSettings;
  disabledOk = disabledCollisionOk.vectorSettings;
  vec57PromFlush = vec57Built.vectorSettings.sinks.prom.flush_period_secs;
  vecVersionlessPromFlush = vecVersionlessBuilt.vectorSettings.sinks.prom.flush_period_secs;
  vec58PromFlush = vec58Built.vectorSettings.sinks.prom.flush_period_secs;
}}
"""
    data = _nix_eval_json(expr)
    st = data["structured"]
    rd = data["reduced"]

    # Backwards-compat connLogIdent alias, normUnit (.service suffix), disabled-proxy collision gate, prom_internal_filter, flush_period_secs
    assert '._SYSTEMD_UNIT == "sing-box-entry.service"' in rd["transforms"]["system_route"]["route"]["proxy"]
    assert '.SYSLOG_IDENTIFIER != "sing-box-conn"' in rd["transforms"]["system_route"]["route"]["proxy"]
    assert "prom_internal_filter" in st["transforms"]
    assert "prom_internal_filter" in st["sinks"]["prom"]["inputs"]
    assert "internal_metrics" not in st["sinks"]["prom"]["inputs"]
    assert data["vec57PromFlush"] == 31536000
    assert data["vecVersionlessPromFlush"] == 31536000
    assert data["vec58PromFlush"] == 0
    assert data["disabledOk"]["sources"]["hb_exec"]["environment"]["OBS_PROXY_SOURCES"] == ""

    # Structured mode wires full U17 transforms, prom inputs, and hbEnv
    for tname in (
        "proxy_parse",
        "proxy_route",
        "proxy_dns_cache",
        "conn_finalize",
        "conn_route",
        "m_connlog_dropped",
        "m_connlog_errors",
        "proxy_dial_err_corr",
        "proxy_dial_err_corr_route",
        "m_structured_text_opens",
        "m_structured_text_dial_errors",
        "m_structured_native_opens",
    ):
        assert tname in st["transforms"], f"missing U17 transform {tname}"
    assert "proxy_reduce" not in st["transforms"]
    assert st["transforms"]["m_connlog_dropped"]["metrics"][0]["increment_by_value"] is True
    assert st["transforms"]["m_connlog_errors"]["metrics"][0]["increment_by_value"] is True
    assert "connlog_warn" not in st["transforms"]["proxy_route"]["route"]["rejected"]
    for mname in (
        "m_connlog_dropped",
        "m_connlog_errors",
        "m_structured_text_opens",
        "m_structured_text_dial_errors",
        "m_structured_native_opens",
    ):
        assert mname in st["sinks"]["prom"]["inputs"], f"{mname} missing from prom sink"
    hb_env = st["sources"]["hb_exec"]["environment"]
    assert hb_env["OBS_PROXY_STRUCTURED"] == "1"
    assert hb_env["OBS_STRUCTURED_SOURCES"] == "journald:cfip,journald:sing-box-entry"

    # Reduced mode excludes connLogIdent and omits U17 structured transforms
    assert '.SYSLOG_IDENTIFIER != "sing-box-conn"' in rd["transforms"]["system_route"]["route"]["proxy"]
    assert "proxy_reduce" in rd["transforms"]
    assert "proxy_dial_err_corr" not in rd["transforms"]
    assert "m_connlog_dropped" not in rd["transforms"]
    assert rd["sources"]["hb_exec"]["environment"]["OBS_PROXY_STRUCTURED"] == "0"
    assert rd["sources"]["hb_exec"]["environment"]["OBS_STRUCTURED_SOURCES"] == ""

    # Both rendered configs pass `vector validate --no-environment`
    for label, cfg_obj in (("structured", st), ("reduced", rd)):
        d = tmp_path / f"val-{label}"
        d.mkdir()
        cfg_copy = json.loads(json.dumps(cfg_obj))
        cfg_copy["data_dir"] = str(d)
        conf_p = tmp_path / f"{label}.json"
        conf_p.write_text(json.dumps(cfg_copy), encoding="utf-8")
        val_env = {
            **os.environ,
            "OBS_HOST": "cos-gz-proxy",
            "OBS_CLASS": "cos",
            "OBS_BOOT_ID": "11111111-2222-4333-8444-555555555555",
            "OBS_PROXY_SOURCE": "journald:cfip",
            "OBS_PROXY_MULTI": "1",
            "OBS_CONN_LOG_IDENT": "sing-box-conn",
            "OBS_STORE_TOKEN": "dummy",
            "OBS_STORE_URL": "http://127.0.0.1:1/insert/jsonline",
            "VECTOR_DANGEROUSLY_ALLOW_ENV_VAR_INTERPOLATION": "true",
        }
        cp = subprocess.run(
            ["vector", "validate", "--no-environment", str(conf_p)],
            env=val_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert cp.returncode == 0, f"vector validate failed for {label}:\n{cp.stdout}\n{cp.stderr}"

    # Assertions reject empty/unsafe proxyConnLogIdentifier, reserved source collision, and quote in proxyMessageRegex
    for bad_ident in ("", 'bad"ident', "bad ident"):
        _nix_eval_expect_fail(
            _nix_prelude()
            + f'in (mkConfig "h" {{ enableProxy = true; proxyUnit = "sing-box.service"; proxyStructured = true; proxyConnLogIdentifier = {json.dumps(bad_ident)}; canary.enable = false; }}).vectorSettings',
            "proxyConnLogIdentifier must match [a-zA-Z0-9._-]+",
        )
    _nix_eval_expect_fail(
        _nix_prelude()
        + 'in (mkConfig "h" { enableProxy = true; proxyUnit = "auth.service"; canary.enable = false; }).vectorSettings',
        "collide with reserved non-proxy sources",
    )
    _nix_eval_expect_fail(
        _nix_prelude()
        + """in (mkConfig "h" { enableProxy = true; proxyUnit = "cfip.service"; proxyMessageRegex = "bad'quote"; canary.enable = false; }).vectorSettings""",
        "proxyMessageRegex must not contain single quotes",
    )


def test_structured_u17_nix_generated_e2e_connlog_dial_err_corr_hb_and_message_regex(tmp_path: Path) -> None:
    """R3-1 + R3-3 live E2E over the actual Nix-generated mk-shipper-config.nix pipeline:
    proves proxyMessageRegex pass-through for structured JSON/conn-log/dns/text_open/text_dial_error
    while dropping cfip supervisor lines, multi-proxy isolation in dial_err_corr.lua,
    increment_by_value connlog_dropped=502 & connlog_errors=1, obs-hb-emit scrape with discards=0,
    structured_fallback_sources, and parse_hb.vrl pass-through."""
    singbox_re = (
        r"^(?:(?:[-+]\d{4}\s+)?\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+"
        r"(?:TRACE|DEBUG|INFO|WARN|ERROR|FATAL|PANIC)|"
        r"(?:TRACE|DEBUG|INFO|WARN|ERROR|FATAL|PANIC)\[\d+\])\s+"
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        metrics_port = s.getsockname()[1]

    expr = _nix_prelude() + f"""
  built = mkConfig "cos-gz-proxy" {{
    class = "cos";
    enableProxy = true;
    proxyUnit = "cfip.service";
    extraProxyUnits = [ "sing-box-entry.service" ];
    proxyStructured = true;
    proxyConnLogIdentifier = "sing-box-conn";
    proxyMessageRegex = {json.dumps(singbox_re)};
    metricsPort = {metrics_port};
    canary.enable = false;
  }};
in built.vectorSettings
"""
    cfg = _nix_eval_json(expr)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    in_file = tmp_path / "in.ndjson"
    store_file = tmp_path / "store.ndjson"

    # Keep every transform from mk-shipper-config.nix verbatim (including hb_parse -> hb_route ->
    # mask_out -> outbound_guard -> ship_seq -> post_seq_arrays -> store); swap only external I/O.
    hb_env_rendered = dict(cfg["sources"]["hb_exec"]["environment"])
    hb_in_file = tmp_path / "hb_in.ndjson"
    hb_in_file.write_text("", encoding="utf-8")
    cfg["data_dir"] = str(data_dir)
    cfg["sources"]["internal_metrics"]["scrape_interval_secs"] = 1
    cfg["sources"].pop("journald_system", None)
    cfg["sources"].pop("hb_exec", None)
    cfg["sources"]["in_file"] = {
        "type": "file",
        "include": [str(in_file)],
        "read_from": "beginning",
    }
    cfg["sources"]["hb_in_file"] = {
        "type": "file",
        "include": [str(hb_in_file)],
        "read_from": "beginning",
    }
    cfg["transforms"]["parse_in"] = {
        "type": "remap",
        "inputs": ["in_file"],
        "source": ". = parse_json!(.message)",
    }
    cfg["transforms"]["system_route"]["inputs"] = ["parse_in"]
    cfg["transforms"]["hb_parse"]["inputs"] = ["hb_in_file"]
    cfg["sinks"]["store"] = {
        "type": "file",
        "inputs": ["post_seq_arrays"],
        "path": str(store_file),
        "encoding": {"codec": "json"},
    }

    boot_id = "66666666-7777-4888-8999-aaaaaaaaaaaa"
    boot_hex = boot_id.replace("-", "")
    base_us = int(time.time() * 1_000_000) - 60_000_000
    events = [
        # 1. Interleaved cfip supervisor lines -> dropped cleanly before proxy_parse (0 rejects!)
        {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us),
            "_SYSTEMD_UNIT": "cfip.service",
            "SYSLOG_IDENTIFIER": "cfip",
            "_TRANSPORT": "stdout",
            "message": "2026/12/29 10:00:00 INFO relay connection src=127.0.0.1:50302 dst=104.18.27.103:443 colo=HKG",
        },
        # 2. Bare DNS refreshed line (no timestamp -> tests proxyMessageRegex bypass!)
        {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + 1000),
            "_SYSTEMD_UNIT": "cfip.service",
            "SYSLOG_IDENTIFIER": "cfip",
            "_TRANSPORT": "stdout",
            "message": "INFO [10 0ms] dns: refreshed A alpha.example. 120 IN A 198.51.100.10",
        },
        # 3. Unit A (cfip.service): bare text_open + native structured_conn for conn_id 101
        {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + 2000),
            "_SYSTEMD_UNIT": "cfip.service",
            "SYSLOG_IDENTIFIER": "cfip",
            "_TRANSPORT": "stdout",
            "message": "INFO [101 0ms] outbound/direct[out-a]: outbound connection to 198.51.100.10:443",
        },
        {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + 3000),
            "_SYSTEMD_UNIT": "cfip.service",
            "SYSLOG_IDENTIFIER": "sing-box-conn",
            "_TRANSPORT": "journal",
            "message": json.dumps(
                {
                    "conn_log_v": 1,
                    "conn_id": "101",
                    "inbound": "tun-in",
                    "outbound": "out-a",
                    "dst_ip": "198.51.100.10",
                    "dst_port": 443,
                    "dst_name": "alpha.example",
                    "dst_name_source": "dns",
                    "process_path": "/usr/bin/curl",
                }
            ),
        },
        # 4. Unit A: text_open + text_dial_error for conn_id 102
        {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + 4000),
            "_SYSTEMD_UNIT": "cfip.service",
            "SYSLOG_IDENTIFIER": "cfip",
            "_TRANSPORT": "stdout",
            "message": "INFO [102 0ms] outbound/direct[out-a]: outbound connection to 198.51.100.11:443",
        },
        {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + 5000),
            "_SYSTEMD_UNIT": "cfip.service",
            "SYSLOG_IDENTIFIER": "cfip",
            "_TRANSPORT": "stdout",
            "message": "ERROR [102 5ms] connection: open connection to 198.51.100.11:443 using outbound/direct[out-a]: dial tcp timeout",
        },
        # 5. Unit A: bare ERROR conn-log warnings (dropped_delta=500 + write failed delta=2 + open failed delta=0 -> 502 drops, 2 errors)
        {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + 6000),
            "_SYSTEMD_UNIT": "cfip.service",
            "SYSLOG_IDENTIFIER": "cfip",
            "_TRANSPORT": "stdout",
            "message": "ERROR conn-log: conn_log queue overflow (dropped_delta=500, dropped=500, write_errors=0)",
        },
        {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + 7000),
            "_SYSTEMD_UNIT": "cfip.service",
            "SYSLOG_IDENTIFIER": "cfip",
            "_TRANSPORT": "stdout",
            "message": "\x1b[31mERROR\x1b[0m conn-log: conn_log write failed: disk full (dropped_delta=2, dropped=502, write_errors=1)",
        },
        {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + 7500),
            "_SYSTEMD_UNIT": "cfip.service",
            "SYSLOG_IDENTIFIER": "cfip",
            "_TRANSPORT": "stdout",
            "message": "ERROR conn-log: conn_log open failed: enoent (dropped_delta=0, dropped=502, write_errors=2)",
        },
        # 6. Unit A: misconfigured stdout conn_log_v JSON + bare unkeyed router: found process path -> both pass proxyUnitExpr and reject!
        {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + 8000),
            "_SYSTEMD_UNIT": "cfip.service",
            "SYSLOG_IDENTIFIER": "cfip",
            "_TRANSPORT": "stdout",
            "message": json.dumps(
                {
                    "conn_log_v": 1,
                    "conn_id": "999",
                    "inbound": "tun-in",
                    "outbound": "out-a",
                    "dst_ip": "198.51.100.10",
                    "dst_port": 443,
                }
            ),
        },
        {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + 8500),
            "_SYSTEMD_UNIT": "cfip.service",
            "SYSLOG_IDENTIFIER": "cfip",
            "_TRANSPORT": "stdout",
            "message": "INFO router: found process path: /usr/bin/curl",
        },
        # 7. Unit B (sing-box-entry.service): SAME conn_id=101 text_open with NO native structured_conn ->
        #    proves per-source isolation in dial_err_corr.lua AND surfaces structured_fallback_sources!
        {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + 9000),
            "_SYSTEMD_UNIT": "sing-box-entry.service",
            "SYSLOG_IDENTIFIER": "sing-box",
            "_TRANSPORT": "stdout",
            "message": "+0000 2026-12-29 10:00:01 INFO [101 0ms] outbound/direct[out-b]: outbound connection to 198.51.100.20:443",
        },
    ]
    in_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    cfg_path = tmp_path / "vector-u17-nix.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    env = {
        **os.environ,
        "OBS_HOST": "cos-gz-proxy",
        "OBS_CLASS": "cos",
        "OBS_BOOT_ID": boot_id,
        "OBS_PROXY_SOURCE": "journald:cfip",
        "OBS_PROXY_MULTI": "1",
        "OBS_CONN_LOG_IDENT": "sing-box-conn",
        "OBS_RETENTION_PERIOD_SEC": "47520000",
        "VECTOR_DANGEROUSLY_ALLOW_ENV_VAR_INTERPOLATION": "true",
    }

    hb_mod = _load_hb_emit()
    metrics_url = f"http://127.0.0.1:{metrics_port}/metrics"
    hb_cli_env = {
        **os.environ,
        **hb_env_rendered,
        "OBS_BOOT_ID": boot_id,
        "OBS_DATA_DIR": str(data_dir),
        "OBS_JOURNAL_PROBES": "[]",
        "OBS_METRICS_URL": metrics_url,
    }
    proc = subprocess.Popen(["vector", "--quiet", "--config", str(cfg_path)], env=env)
    shipped_hb: dict[str, Any] | None = None
    try:
        deadline = time.monotonic() + 35.0
        hb_fed = False
        while time.monotonic() < deadline:
            if not hb_fed and store_file.exists() and store_file.read_text(encoding="utf-8").strip():
                scraped, ok, _err = hb_mod.scrape_metrics(metrics_url, timeout=2.0)
                if ok and hb_mod._has_store_metrics(scraped):
                    cp_hb = subprocess.run(
                        [sys.executable, str(HERE / "obs-hb-emit.py")],
                        env=hb_cli_env,
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    assert cp_hb.returncode == 0, cp_hb.stderr
                    cand = json.loads(cp_hb.stdout.strip())
                    by_src = {r["source"]: r for r in cand.get("inputs", [])}
                    if (
                        cand.get("connlog_dropped") == 502
                        and cand.get("connlog_errors") == 2
                        and by_src.get("journald:cfip", {}).get("structured_text_opens") == 2
                        and by_src.get("journald:cfip", {}).get("structured_native_opens") == 1
                        and by_src.get("journald:cfip", {}).get("structured_text_dial_errors") == 1
                        and by_src.get("journald:sing-box-entry", {}).get("structured_text_opens") == 1
                        and by_src.get("journald:cfip", {}).get("lines_rejected") == 2
                    ):
                        # Feed real obs-hb-emit.py stdout into Vector's hb_parse -> hb_route -> mask_out -> outbound_guard -> ship_seq -> post_seq_arrays -> store
                        with hb_in_file.open("a", encoding="utf-8") as f:
                            f.write(cp_hb.stdout.strip() + "\n")
                        hb_fed = True
            if hb_fed and store_file.exists():
                srows = [json.loads(ln) for ln in store_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                hbs = [r for r in srows if r.get("stream") == "hb"]
                if hbs:
                    shipped_hb = hbs[-1]
                    break
            time.sleep(0.25)
    finally:
        proc.terminate()
        proc.wait(timeout=5)

    assert shipped_hb is not None, f"timed out waiting for shipped hb event in {store_file}"
    assert shipped_hb["discards"] == 0, f"expected discards=0 (dial_err_corr + prom_internal_filter benign): {shipped_hb}"
    assert shipped_hb["connlog_dropped"] == 502, shipped_hb
    assert shipped_hb["connlog_errors"] == 2, shipped_hb
    assert shipped_hb["structured_fallback_sources"] == ["journald:sing-box-entry"], shipped_hb
    assert "ship_run" in shipped_hb and isinstance(shipped_hb.get("ship_seq"), int), shipped_hb
    by_src = {r["source"]: r for r in shipped_hb["inputs"]}
    cfip_in = by_src["journald:cfip"]
    assert cfip_in["lines_parsed"] == 2 and cfip_in["lines_dropped_expected"] == 1 and cfip_in["lines_rejected"] == 2, cfip_in
    assert cfip_in["structured_text_opens"] == 2 and cfip_in["structured_native_opens"] == 1 and cfip_in["structured_text_dial_errors"] == 1, cfip_in
    entry_in = by_src["journald:sing-box-entry"]
    assert entry_in["structured_text_opens"] == 1 and entry_in["structured_native_opens"] == 0 and entry_in["structured_text_dial_errors"] == 0, entry_in

    # Verify the shipped conn event arrived at store with verified DNS & partial=False
    store_rows = [json.loads(ln) for ln in store_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    conn_rows = [r for r in store_rows if r.get("stream") == "conn"]
    assert len(conn_rows) == 1, conn_rows
    assert conn_rows[0]["dst_name"] == "alpha.example" and conn_rows[0]["dst_name_source"] == "dns"
    assert conn_rows[0]["partial"] is False


def test_nixos_pp_bin_arg_re_across_all_parsers() -> None:
    """R3-2: NixOS system/wrapper/profile bin paths with positional argv are redacted across
    parse_proxy.vrl, parse_proxy_structured.vrl, and finalize_conn.vrl, while bare paths
    (including single trailing ` (deleted)`) pass intact."""
    boot_id = "77777777-8888-4999-8aaa-bbbbbbbbbbbb"
    boot_hex = boot_id.replace("-", "")
    base_us = 1798590000000000

    bad_paths = [
        "/run/current-system/sw/bin/curl secret-arg",
        "/run/current-system/sw/sbin/iptables secret-arg",
        "/run/booted-system/sw/bin/curl secret-arg",
        "/var/run/current-system/sw/bin/curl secret-arg",
        "/run/wrappers/bin/sudo secret-arg",
        "/etc/profiles/per-user/alice/bin/python3 secret-arg",
        "/etc/profiles/per-user/alice/sbin/foo secret-arg",
        "/nix/var/nix/profiles/system/sw/bin/curl secret-arg",
        "/nix/var/nix/profiles/per-user/alice/profile/bin/curl secret-arg",
        "/home/alice/.nix-profile/bin/curl secret-arg",
        "/home/alice/.local/state/nix/profile/bin/curl secret-arg",
        "/home/alice/.local/bin/mytool secret-arg",
        "/nix/profile/bin/curl secret-arg",
        "/nix/var/nix/profiles/default/bin/curl secret-arg",
        "/root/.nix-profile/bin/curl secret-arg",
        "/root/.local/state/nix/profile/bin/curl secret-arg",
        "/opt/homebrew/sbin/nginx secret-arg",
        "//usr/bin/curl secret-arg",
        "/run/current-system/sw//bin/curl secret-arg",
        "/run/current-system/sw/bin/./curl secret-arg",
        "/usr/./bin/curl secret-arg",
        "/bin/../usr/bin/curl secret-arg",
        "/nix/var/nix/profiles/system-3-link/sw/bin/curl secret-arg",
        "/nix/var/nix/profiles/default-12-link/bin/curl secret-arg",
        "/nix/var/nix/profiles/per-user/alice/profile-4-link/bin/curl secret-arg",
    ]
    good_paths = [
        "/run/current-system/sw/bin/curl",
        "/run/booted-system/sw/bin/curl",
        "/run/wrappers/bin/sudo (deleted)",
        "/etc/profiles/per-user/alice/bin/python3",
        "/home/alice/.nix-profile/bin/curl",
        "/home/alice/.local/bin/mytool",
        "/root/.local/state/nix/profile/bin/curl",
    ]

    # 1. parse_proxy.vrl (reduced mode)
    red_rows = [
        {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + i * 1000),
            "_SYSTEMD_UNIT": "sing-box-proxy.service",
            "message": f"INFO[0001] [{10 + i} 0ms] router: found process path: {p}, user: alice",
        }
        for i, p in enumerate(bad_paths + good_paths)
    ]
    red_out = _run_vrl("parse_proxy.vrl", red_rows)
    for i, p in enumerate(bad_paths):
        assert red_out[i]["partial"] is True and "process_path" not in red_out[i], f"parse_proxy leaked {p}: {red_out[i]}"
    for j, p in enumerate(good_paths):
        row = red_out[len(bad_paths) + j]
        assert row.get("partial", False) is False and row["process_path"] == p.removesuffix(" (deleted)"), f"parse_proxy dropped valid {p}: {row}"

    # 2. parse_proxy_structured.vrl (structured mode)
    str_rows = [
        {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + i * 1000),
            "_SYSTEMD_UNIT": "sing-box-proxy.service",
            "SYSLOG_IDENTIFIER": "sing-box-conn",
            "_TRANSPORT": "journal",
            "message": json.dumps(
                {
                    "conn_log_v": 1,
                    "conn_id": str(100 + i),
                    "inbound": "tun-in",
                    "outbound": "direct",
                    "dst_ip": "198.51.100.10",
                    "dst_port": 443,
                    "process_path": p,
                }
            ),
        }
        for i, p in enumerate(bad_paths + good_paths)
    ]
    str_out = _run_vrl("parse_proxy_structured.vrl", str_rows)
    for i, p in enumerate(bad_paths):
        assert str_out[i]["partial"] is True and "process_path" not in str_out[i], f"parse_proxy_structured leaked {p}: {str_out[i]}"
    for j, p in enumerate(good_paths):
        row = str_out[len(bad_paths) + j]
        assert row["partial"] is False and row["process_path"] == p.removesuffix(" (deleted)"), f"parse_proxy_structured dropped valid {p}: {row}"

    # 3. finalize_conn.vrl (defense-in-depth gate for both structured and reduced)
    fin_rows = [
        {
            "host": "cos-stex-proxy",
            "class": "cos",
            "boot_id": boot_id,
            "conn_id": str(200 + i),
            "_time": "2026-12-29T12:00:00Z",
            "_open_ts_us": str(base_us + i * 1000),
            "_metric_source": "journald:sing-box-proxy",
            "_proxy_unit": "sing-box-proxy",
            "conn_origin": "structured",
            "inbound": "tun-in",
            "outbound": "direct",
            "dst_ip": "198.51.100.10",
            "dst_port": 443,
            "process_path": p,
            "partial": False,
        }
        for i, p in enumerate(bad_paths + good_paths)
    ]
    fin_out = _run_vrl("finalize_conn.vrl", fin_rows)
    for i, p in enumerate(bad_paths):
        assert fin_out[i]["partial"] is True and "process_path" not in fin_out[i], f"finalize_conn leaked {p}: {fin_out[i]}"
    for j, p in enumerate(good_paths):
        row = fin_out[len(bad_paths) + j]
        assert row["partial"] is False and row["process_path"] == p, f"finalize_conn dropped valid {p}: {row}"


def test_dial_err_corr_state_machine_and_restart_isolation(tmp_path: Path) -> None:
    """R4-3 + R4-6: exercise dial_err_corr.lua state transitions directly on Vector:
    active entries dedup, settled late-dup suppression, early_conns reverse arrival (within &
    outside 15s TTL), unbacked/duplicate text_dial_error drop, post-grace _native_open_countable=false,
    expired b.entries (>900s) not matching structured_conn, unkeyed passthrough, and _inv_id
    restart isolation."""
    vrl = HERE / "vector"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    in_file = tmp_path / "in.ndjson"
    out_file = tmp_path / "out.ndjson"

    t0 = 1_700_000_000
    events = [
        # 1. Unkeyed text_open + structured_conn -> both pass through
        {"_proxy_kind": "text_open", "_metric_source": "journald:u1", "_ts_s": t0, "tag": "unkeyed-to"},
        {"_proxy_kind": "structured_conn", "_metric_source": "journald:u1", "_ts_s": t0 + 1, "tag": "unkeyed-sc"},
        # 2. Active entries duplicate text_open dedup (only first emits text_open) + single native match + settled dup suppress
        {"_proxy_kind": "text_open", "_metric_source": "journald:u1", "_inv_id": "inv1", "conn_id": "1", "_ts_s": t0 + 2, "tag": "dup1-a"},
        {"_proxy_kind": "text_open", "_metric_source": "journald:u1", "_inv_id": "inv1", "conn_id": "1", "_ts_s": t0 + 3, "tag": "dup1-b"},
        {"_proxy_kind": "structured_conn", "_metric_source": "journald:u1", "_inv_id": "inv1", "conn_id": "1", "_ts_s": t0 + 4, "tag": "match1"},
        {"_proxy_kind": "text_open", "_metric_source": "journald:u1", "_inv_id": "inv1", "conn_id": "1", "_ts_s": t0 + 5, "tag": "settled-dup1"},
        # 3. Restart isolation: SAME conn_id=1 under NEW _inv_id="inv2" within 15s -> MUST NOT be suppressed by inv1's settled!
        {"_proxy_kind": "text_open", "_metric_source": "journald:u1", "_inv_id": "inv2", "conn_id": "1", "_ts_s": t0 + 6, "tag": "restart-inv2"},
        # 4. Unbacked text_dial_error dropped; backed text_dial_error claimed once, second dropped
        {"_proxy_kind": "text_dial_error", "_metric_source": "journald:u1", "_inv_id": "inv1", "conn_id": "99", "_ts_s": t0 + 7, "tag": "unbacked-de"},
        {"_proxy_kind": "text_open", "_metric_source": "journald:u1", "_inv_id": "inv1", "conn_id": "2", "_ts_s": t0 + 8, "tag": "open2"},
        {"_proxy_kind": "text_dial_error", "_metric_source": "journald:u1", "_inv_id": "inv1", "conn_id": "2", "_ts_s": t0 + 9, "tag": "de2-first"},
        {"_proxy_kind": "text_dial_error", "_metric_source": "journald:u1", "_inv_id": "inv1", "conn_id": "2", "_ts_s": t0 + 10, "tag": "de2-second"},
        # 5. Stale open on quiet source u2 (t0+10) followed past startup grace (>900s) by countable structured_conn ->
        #    expired entry MUST NOT match AND MUST NOT pollute early_conns (verified by follow-up text_open within 5s emitting only text_open)!
        {"_proxy_kind": "text_open", "_metric_source": "journald:u2", "_inv_id": "invA", "conn_id": "5", "_ts_s": t0 + 10, "tag": "stale-open"},
        {"_proxy_kind": "structured_conn", "_metric_source": "journald:u2", "_inv_id": "invA", "conn_id": "5", "_ts_s": t0 + 1000, "_native_open_countable": True, "tag": "stale-sc"},
        {"_proxy_kind": "text_open", "_metric_source": "journald:u2", "_inv_id": "invA", "conn_id": "5", "_ts_s": t0 + 1002, "tag": "post-stale-to"},
        # 5b. Invalid/omitted _ts_s and year-10000 _ts_s during replay MUST NOT wipe active entries or consume matches
        {"_proxy_kind": "text_open", "_metric_source": "journald:u2", "_inv_id": "invA", "conn_id": "6", "_ts_s": t0 + 1003, "tag": "replay-open"},
        {"_proxy_kind": "text_open", "_metric_source": "journald:u2", "_inv_id": "invA", "conn_id": "777", "tag": "omitted-ts-open"},
        {"_proxy_kind": "text_open", "_metric_source": "journald:u2", "_inv_id": "invA", "conn_id": "778", "_ts_s": 253402300800, "tag": "y10k-ts-open"},
        {"_proxy_kind": "text_dial_error", "_metric_source": "journald:u2", "_inv_id": "invA", "conn_id": "6", "_ts_s": t0 + 1004, "tag": "replay-de"},
        # 5c. Negative-age dial_error (< open_ts - 15s) MUST NOT claim newer active open
        {"_proxy_kind": "text_open", "_metric_source": "journald:u2", "_inv_id": "invA", "conn_id": "7", "_ts_s": t0 + 1010, "tag": "neg-open"},
        {"_proxy_kind": "text_dial_error", "_metric_source": "journald:u2", "_inv_id": "invA", "conn_id": "7", "_ts_s": t0 + 500, "tag": "neg-stale-de"},
        {"_proxy_kind": "text_dial_error", "_metric_source": "journald:u2", "_inv_id": "invA", "conn_id": "7", "_ts_s": t0 + 1012, "tag": "neg-valid-de"},
        # 6. Post-startup-grace reverse-order early_conns: within 15s emits BOTH; outside 15s emits ONLY text_open
        {"_proxy_kind": "structured_conn", "_metric_source": "journald:u1", "_inv_id": "inv2", "conn_id": "3", "_ts_s": t0 + 1005, "tag": "early-sc"},
        {"_proxy_kind": "text_open", "_metric_source": "journald:u1", "_inv_id": "inv2", "conn_id": "3", "_ts_s": t0 + 1010, "tag": "early-to"},
        {"_proxy_kind": "structured_conn", "_metric_source": "journald:u1", "_inv_id": "inv2", "conn_id": "8", "_ts_s": t0 + 1010, "tag": "early-exp-sc"},
        {"_proxy_kind": "text_open", "_metric_source": "journald:u1", "_inv_id": "inv2", "conn_id": "8", "_ts_s": t0 + 1030, "tag": "early-exp-to"},
        # 7. Post-startup-grace unbacked countable structured_conn (no text_open ever arrives) -> stays in early_conns, emits nothing
        {"_proxy_kind": "structured_conn", "_metric_source": "journald:u1", "_inv_id": "inv2", "conn_id": "4", "_ts_s": t0 + 1020, "tag": "unbacked-postgrace-sc"},
        # 8. R4-10: rejected + _corr_dial_err=true settles backed text_open without emitting on unbacked or plain rejected
        {"_proxy_kind": "text_open", "_metric_source": "journald:u2", "_inv_id": "invA", "conn_id": "8", "_ts_s": t0 + 1021, "tag": "corr-rej-open"},
        {"_proxy_kind": "rejected", "_metric_source": "journald:u2", "_inv_id": "invA", "conn_id": "8", "_ts_s": t0 + 1022, "_corr_dial_err": True, "tag": "corr-rej-backed"},
        {"_proxy_kind": "rejected", "_metric_source": "journald:u2", "_inv_id": "invA", "conn_id": "99", "_ts_s": t0 + 1023, "_corr_dial_err": True, "tag": "corr-rej-unbacked"},
        {"_proxy_kind": "text_open", "_metric_source": "journald:u2", "_inv_id": "invA", "conn_id": "9", "_ts_s": t0 + 1024, "tag": "plain-rej-open"},
        {"_proxy_kind": "rejected", "_metric_source": "journald:u2", "_inv_id": "invA", "conn_id": "9", "_ts_s": t0 + 1025, "tag": "plain-rej-ignored"},
        # Sentinel event at the end so we know Vector finished processing all prior events
        {"_proxy_kind": "text_open", "_metric_source": "journald:u1", "_ts_s": t0 + 1035, "tag": "sentinel-end"},
    ]
    in_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    cfg = {
        "data_dir": str(data_dir),
        "sources": {"in": {"type": "file", "include": [str(in_file)], "read_from": "beginning"}},
        "transforms": {
            "parse": {"type": "remap", "inputs": ["in"], "source": ". = parse_json!(.message)"},
            "corr": {
                "type": "lua",
                "version": "2",
                "inputs": ["parse"],
                "hooks": {"process": "process"},
                "source": (vrl / "dial_err_corr.lua").read_text(encoding="utf-8"),
            },
        },
        "sinks": {"out": {"type": "file", "inputs": ["corr"], "path": str(out_file), "encoding": {"codec": "json"}}},
    }
    cfg_path = tmp_path / "corr.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    proc = subprocess.Popen(["vector", "--quiet", "--config", str(cfg_path)])
    rows: list[dict[str, Any]] = []
    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if out_file.exists():
                parsed = [json.loads(ln) for ln in out_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if any(r.get("tag") == "sentinel-end" for r in parsed):
                    rows = parsed
                    break
            time.sleep(0.15)
    finally:
        proc.terminate()
        proc.wait(timeout=5)

    emitted = [(r.get("tag"), r.get("_corr_emit")) for r in rows]
    assert emitted == [
        ("unkeyed-to", "text_open"),
        ("unkeyed-sc", "native_open"),
        ("dup1-a", "text_open"),
        ("match1", "native_open"),
        ("restart-inv2", "text_open"),
        ("open2", "text_open"),
        ("de2-first", "text_dial_error"),
        ("stale-open", "text_open"),
        ("post-stale-to", "text_open"),
        ("replay-open", "text_open"),
        ("omitted-ts-open", "text_open"),
        ("y10k-ts-open", "text_open"),
        ("replay-de", "text_dial_error"),
        ("neg-open", "text_open"),
        ("neg-valid-de", "text_dial_error"),
        ("early-to", "text_open"),
        ("early-to", "native_open"),
        ("early-exp-to", "text_open"),
        ("corr-rej-open", "text_open"),
        ("corr-rej-backed", "text_dial_error"),
        ("plain-rej-open", "text_open"),
        ("sentinel-end", "text_open"),
    ], f"unexpected dial_err_corr transitions: {emitted}"


def test_outbound_mask_parse_hb_and_obs_hb_emit_validation() -> None:
    """R4-4: verify mask.vrl RFC 3339 _time/retention guard & per-class allowlists,
    parse_hb.vrl strict envelope/U17 negative checks, and obs-hb-emit.py Prometheus
    required-label / dup-label / negative-value / counters_unread validation."""
    hb_mod = _load_hb_emit()
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # 1. mask.vrl rejects out-of-window timestamps (past, future, year-10000) and enforces per-class allowlists
    future_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 200_000))
    mask_rows = [
        {"stream": "conn", "_time": "+10000-01-01T00:00:00.000000Z", "_msg": "bad-y10k"},
        {"stream": "conn", "_time": "1970-01-01T00:00:00.000001Z", "_msg": "bad-1970"},
        {"stream": "conn", "_time": future_iso, "_msg": "bad-future"},
        {"stream": "kfw", "_time": now_iso, "_msg": "bad-kfw"},
        {"stream": "conn", "_time": now_iso, "_msg": "ok-conn"},
    ]
    mask_out = _run_vrl("mask.vrl", mask_rows)
    assert mask_out[0]["_outbound_reject_reason"] == "out_of_window", mask_out[0]
    assert mask_out[1]["_outbound_reject_reason"] == "out_of_window", mask_out[1]
    assert mask_out[2]["_outbound_reject_reason"] == "out_of_window", mask_out[2]
    assert mask_out[3]["_outbound_reject_reason"] == "disallowed_stream", mask_out[3]
    assert "_outbound_reject_reason" not in mask_out[4], mask_out[4]

    # Verify tightened per-class allowlists explicitly across desk, hypervisor, and unknown class
    for cls, exp_kfw_rej, exp_conn_rej in (("desk", True, False), ("hypervisor", False, False), ("unknown-class", True, True)):
        env_cls = {**os.environ, "OBS_CLASS": cls, "OBS_RETENTION_PERIOD_SEC": "47520000"}
        cp = subprocess.run(
            ["vector", "vrl", "--program", str(HERE / "vector" / "mask.vrl")],
            input=json.dumps({"stream": "kfw", "_time": now_iso, "_msg": "k"}) + "\n" + json.dumps({"stream": "conn", "_time": now_iso, "_msg": "c"}) + "\n",
            env=env_cls,
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
        cls_rows = [json.loads(ln) for ln in cp.stdout.splitlines() if ln.strip()]
        assert (cls_rows[0].get("_outbound_reject_reason") == "disallowed_stream") is exp_kfw_rej, (cls, cls_rows[0])
        assert (cls_rows[1].get("_outbound_reject_reason") == "disallowed_stream") is exp_conn_rej, (cls, cls_rows[1])

    # 2. parse_hb.vrl rejects bad schema_v, impossible calendar date, negative U17 counters,
    #    duplicate input sources, empty fallback list, and clears clock_synced on bad offset
    base_hb = {
        "schema_v": 1,
        "_time": now_iso,
        "_msg": "hb test",
        "event_id": "v1:0123456789abcdef01234567",
        "host": "cos-gz-proxy",
        "class": "cos",
        "stream": "hb",
        "boot_id": "11111111-2222-4333-8444-555555555555",
        "interval_s": 60,
        "inputs": [{"source": "journald:cfip", "lines_read": 0, "lines_parsed": 0, "lines_dropped_expected": 0, "lines_rejected": 0}],
        "buffer_bytes": 0,
        "buffer_max_bytes": 268435488,
        "discards": 0,
        "clock_offset_ms": 0.0,
        "clock_synced": True,
    }
    bad_schema = dict(base_hb, schema_v=2)
    bad_cal = dict(base_hb, _time="2026-02-31T25:60:65Z")
    bad_neg_cld = dict(base_hb, connlog_dropped=-1)
    bad_empty_sfs = dict(base_hb, structured_fallback_sources=[])
    bad_dup_src = dict(base_hb, inputs=[base_hb["inputs"][0], base_hb["inputs"][0]])
    bad_offset = dict(base_hb, clock_offset_ms="nan-str", clock_synced=True)
    hb_out = _run_vrl(
        "parse_hb.vrl",
        [{"message": json.dumps(d)} for d in (bad_schema, bad_cal, bad_neg_cld, bad_empty_sfs, bad_dup_src, bad_offset)],
    )
    assert hb_out[0]["_hb_kind"] == "rejected"
    assert hb_out[1]["_hb_kind"] == "rejected"
    assert hb_out[2]["counters_unread"] is True and "connlog_dropped" in hb_out[2]["unparsed_fields"]
    assert hb_out[3]["counters_unread"] is True and "structured_fallback_sources" in hb_out[3]["unparsed_fields"]
    assert hb_out[4]["counters_unread"] is True and "inputs" in hb_out[4]["unparsed_fields"]
    assert hb_out[5]["clock_synced"] is False and "clock_offset_ms" in hb_out[5]["unparsed_fields"]

    # 3. obs-hb-emit.py rejects missing source label, dup label, negative value, and omits U17 counters on counters_unread
    _, err_missing = hb_mod.parse_prometheus_checked("obs_structured_text_opens_total 12\n")
    assert err_missing == "prom_missing_label:obs_structured_text_opens_total:source", err_missing
    _, err_dup = hb_mod.parse_prometheus_checked('obs_structured_text_opens_total{source="a",source="b"} 1\n')
    assert err_dup == "prom_dup_label:obs_structured_text_opens_total:source", err_dup
    _, err_neg = hb_mod.parse_prometheus_checked("obs_connlog_dropped_total -3\n")
    assert err_neg == "prom_negative_value:obs_connlog_dropped_total", err_neg
    unread_ev = hb_mod.build_hb_event(
        host="cos-gz-proxy",
        host_class="cos",
        boot_id="11111111-2222-4333-8444-555555555555",
        interval_s=60,
        configured_sources=["journald:cfip"],
        samples=[],
        configured_buffer_max_bytes=268435488,
        clock_offset_ms=0.0,
        clock_synced=True,
        metrics_ok=False,
        scrape_error="test_fail",
        include_connlog_dropped=True,
        structured_sources=["journald:cfip"],
    )
    assert unread_ev["counters_unread"] is True
    assert "connlog_dropped" not in unread_ev and "connlog_errors" not in unread_ev and "structured_fallback_sources" not in unread_ev

    # 4. Zero-fallback boundary: text_opens == text_dial_errors must NOT emit structured_fallback_sources
    all_failed_samples = [
        ("vector_component_sent_events_total", {"component_id": "store"}, 1.0),
        ("obs_structured_text_opens_total", {"source": "journald:cfip"}, 3.0),
        ("obs_structured_text_dial_errors_total", {"source": "journald:cfip"}, 3.0),
    ]
    ok_ev = hb_mod.build_hb_event(
        host="cos-gz-proxy",
        host_class="cos",
        boot_id="11111111-2222-4333-8444-555555555555",
        interval_s=60,
        configured_sources=["journald:cfip"],
        samples=all_failed_samples,
        configured_buffer_max_bytes=268435488,
        clock_offset_ms=0.0,
        clock_synced=True,
        include_connlog_dropped=True,
        structured_sources=["journald:cfip"],
    )
    assert ok_ev["connlog_dropped"] == 0
    assert "connlog_errors" not in ok_ev
    assert "structured_fallback_sources" not in ok_ev


def test_parse_proxy_oix_snell_and_urltest_errors_fail_closed() -> None:
    """cos-stex-proxy sing-box-oix ERROR shapes drop cleanly with per-unit _metric_source
    (and stay ignored in structured mode); mutations/unknowns/security errors reject fail-closed."""
    boot_id = "11111111-2222-4333-8444-555555555555"
    base_us = 1798611849919483
    positives = [
        "\x1b[31mERROR\x1b[0m[387100] [\x1b[38;5;227m1239090651\x1b[0m 7.26s] outbound/oix[🇭🇰 香港 Fusion 11 [Advanced]]: node 🇭🇰 香港 Fusion 11 [Advanced]: snell reply: snell: server error 2: request denied",
        "\x1b[31mERROR\x1b[0m[387246] [\x1b[38;5;47m48565750\x1b[0m 10.14s] outbound/oix[🇭🇰 香港 Fusion 11 [Advanced]]: node 🇭🇰 香港 Fusion 11 [Advanced]: snell reply: snell: server error 4: setup failed",
        "\x1b[31mERROR\x1b[0m[387565] outbound/oix[🇺🇸 美国 Fusion 2]: node 🇺🇸 美国 Fusion 2: snell reply: snell: server error 4: setup failed",
        "ERROR[387566] outbound/oix[🇲🇾 马来西亚 Fusion 1]: node 🇲🇾 马来西亚 Fusion 1: snell reply: snell: server error 2: request denied",
        "\x1b[31mERROR\x1b[0m[387100] [\x1b[38;5;38m3702758125\x1b[0m 15.0s] outbound/urltest[🇲🇾 oix-malaysia-auto]: node 🇲🇾 马来西亚 Fusion 1: tls: handshake: context deadline exceeded",
        "\x1b[31mERROR\x1b[0m[382693] [\x1b[38;5;85m2843904146\x1b[0m 5.0s] outbound/urltest[🇭🇰 oix-hong-kong-auto]: node 🇭🇰 香港 Fusion 11 [Advanced]: tcp: dial tcp 27.44.143.48:14888: i/o timeout",
        "ERROR[382694] outbound/urltest[🇭🇰 oix-hong-kong-auto]: node 🇭🇰 香港 Fusion 11 [Advanced]: tcp: dial tcp 27.44.143.48:14888: i/o timeout",
        "ERROR[382695] [1001 5.0s] outbound/urltest[🇭🇰 oix-hong-kong-auto]: node 🇭🇰 香港 Fusion 11 [Advanced]: tcp: dial tcp 192.168.90.32:0->27.44.143.48:14888: connect: connection refused",
        "ERROR[382696] [1002 5.0s] outbound/urltest[🇭🇰 oix-hong-kong-auto]: node 🇭🇰 香港 Fusion 11 [Advanced]: tcp: dial tcp [2001:db8::1]:14888: i/o timeout",
        "\x1b[31mERROR\x1b[0m[377894] [\x1b[38;5;86m584843846\x1b[0m 3.7s] outbound/urltest[🇹🇭 oix-thailand-auto]: node 🇹🇭 泰国 Fusion 1: tls: handshake: read tcp 192.168.90.32:54540->27.44.143.2:12258: read: connection reset by peer",
        "ERROR[377895] [1003 1.2s] outbound/urltest[🇹🇭 oix-thailand-auto]: node 🇹🇭 泰国 Fusion 1: tls: handshake: write tcp [2001:db8::10]:54540->[2001:db8::20]:12258: write: broken pipe",
        "ERROR[377896] [1004 1.0s] outbound/urltest[🇹🇭 oix-thailand-auto]: node 🇹🇭 泰国 Fusion 1: tls: handshake: unexpected EOF",
        "ERROR[377897] [1005 1.0s] outbound/urltest[🇹🇭 oix-thailand-auto]: node 🇹🇭 泰国 Fusion 1: tcp: context deadline exceeded",
        "+0800 2026-12-30 15:00:01 ERROR[377898] [1006 500µs] outbound/urltest[grp [v1]]: node n1: tcp: dial tcp4 27.44.143.48:14888: connect: connection timed out",
        "ERROR[377899] [1007 8m0s] outbound/urltest[grp]: node n1: tcp: dial tcp6 [2001:db8::10]:0->[2001:db8::20]:14888: connect: network is unreachable",
        "ERROR[377900] [1008 2ms] outbound/urltest[grp]: node n1: tls: handshake: write tcp 192.168.90.32:54540->27.44.143.2:12258: write: connection reset by peer",
        "ERROR[377901] [1009 2ms] outbound/urltest[grp]: node n1: tls: handshake: read tcp 192.168.90.32:54540->27.44.143.2:12258: read: connection timed out",
        "ERROR[377902] [1010 5.0s] outbound/oix[🇭🇰 香港 Fusion 11 [Advanced]]: node 🇭🇰 香港 Fusion 11 [Advanced]: tls: handshake: context deadline exceeded",
        "ERROR[377903] [1011 1ms] outbound/urltest[🇭🇰 oix-hong-kong-auto]: outbound not found: 🇭🇰 香港 Fusion 11 [Advanced]",
        "ERROR[377904] [1012 1ms] outbound/selector[oix-sel]: outbound not found: 🇺🇸 美国 Fusion 2",
        "ERROR[377905] outbound/oix[oix]: outbound not found: 🇲🇾 马来西亚 Fusion 1",
        "ERROR[377906] [1013 1ms] router: outbound not found: 🇭🇰 香港 Fusion 11 [Advanced]",
        "ERROR[377907] [1014 1ms] connection: outbound not found: 🇭🇰 香港 Fusion 11 [Advanced]",
        "ERROR[377912] [1019 1s] outbound/urltest[grp]: node n1: snell reply: snell: server error 2: request denied",
        "ERROR[377913] [1020 1s] outbound/urltest[grp]: node n1: snell reply: snell: server error 4: setup failed",
        "ERROR[377914] [1021 1s] outbound/urltest[grp]: node n1: tcp: dial tcp 192.0.2.1:443: operation was canceled",
        "ERROR[377915] [1022 1s] outbound/urltest[grp]: node n1: tls: handshake: read tcp 192.0.2.2:54321->192.0.2.1:443: operation was canceled",
        "ERROR[377916] [1023 1s] outbound/urltest[region=us]: node HK [rate=1.5x]: tcp: operation was canceled",
        "ERROR[377917] [1024 1s] router: outbound not found: HK [rate=1.5x]",
    ]
    reduced_only_positives = [
        "ERROR[377908] [1015 1ms] inbound/shadowsocks[oix-ss]: process connection from 192.168.90.10:55555: outbound not found: 🇭🇰 香港 Fusion 11 [Advanced]",
        "ERROR[377909] [1016 1s] connection: open connection to 192.0.2.1:443 using outbound/oix[n1]: outbound not found: n1",
        "ERROR[377910] [1017 1s] connection: open connection to 192.0.2.1:443 using outbound/oix[n1]: node n1: snell reply: snell: server error 2: request denied",
        "ERROR[377911] [1018 1s] connection: open connection to 192.0.2.1:443 using outbound/urltest[grp]: node n1: tls: handshake: context deadline exceeded",
        'ERROR[377920] [1025 5s] dns: lookup failed for example.com: Post "https://1.1.1.1/dns-query": context deadline exceeded',
        'ERROR[377921] [1026 5s] router: lookup example.com: Get "https://dns.google/dns-query": i/o timeout',
        'ERROR[377922] [1027 5s] connection: open connection to 192.0.2.1:443 using outbound/direct[direct]: Post "https://[2606:4700:4700::1111]:443/dns-query": i/o timeout',
        "ERROR[377923] [1028 1s] connection: open packet connection to 192.0.2.1:53 using outbound/urltest[non-oix]: dial udp 192.0.2.1:53: i/o timeout",
        "ERROR[377924] [1029 1s] connection: open connection to example.com:443 using outbound/urltest[non-oix]: dial tcp: lookup example.com: no such host",
        "ERROR[377925] [1030 1s] connection: open connection to sp.v2.udp-over-tcp.arpa:0 using outbound/direct[direct]: EOF",
        "ERROR[377926] [1031 1s] connection: open connection to :0 using outbound/direct[direct]: EOF",
        "ERROR[377927] [1032 1s] connection: open connection to invalid.invalid:443 using outbound/direct[direct]: i/o timeout",
        "ERROR[377928] [1033 1s] connection: open connection to [192.0.2.1,192.0.2.2] using outbound/oix[n1]: dial tcp 192.0.2.1:443: operation was canceled",
        "ERROR[377929] [1034 1s] connection: open connection to 192.0.2.1:443 using outbound/oix[n1]: EOF",
        "ERROR[377930] [1035 1s] connection: open connection to 192.0.2.1:443 using outbound/selector[oix-sel]: outbound not found: n1",
        "ERROR[377931] [1036 1s] connection: listen packet connection using outbound/oix[n1]: node n1: snell reply: snell: server error 2: request denied",
        "ERROR[377932] [1037 1s] connection: listen packet connection using outbound/urltest[grp]: outbound not found: n1",
        "ERROR[377933] [1038 1s] inbound/shadowsocks[oix-ss]: process connection from [2001:db8::1]:55555: node n1: tcp: dial tcp 192.0.2.1:443: operation was canceled",
        "ERROR[377934] sing-box did not closed properly: context deadline exceeded",
    ]
    negatives = [
        "ERROR[1] [10 1s] outbound/oix[node-a]: node node-b: snell reply: snell: server error 2: request denied",
        "ERROR[2] [11 1s] outbound/oix[node-a]: node node-a: snell reply: snell: server error 1: invalid psk=secret",
        "ERROR[3] [12 1s] outbound/oix[node-a]: node node-a: snell reply: snell: server error 2: request denied trailing",
        "ERROR[4] outbound/oix[oix]: catalog fetch failed: 401 unauthorized token=abc",
        "ERROR[5] [13 1s] outbound/oix[oix]: unexpected panic",
        "ERROR[6] outbound/oix[ node-a ]: node  node-a : snell reply: snell: server error 2: request denied",
        "ERROR[7] outbound/oix[https://evil/x]: node https://evil/x: snell reply: snell: server error 2: request denied",
        "ERROR[8] [14 1s] outbound/oix[node-a]: node node-a: snell reply: \x1b[31msnell: server error 2: request denied\x1b[0m",
        "ERROR[9] [15 1s] outbound/urltest[grp]: node n1: tls: the server did not accept ECH",
        "ERROR[10] [16 1s] outbound/urltest[grp]: node n1: tls: handshake: x509: certificate signed by unknown authority",
        "ERROR[11] [17 1s] outbound/urltest[grp]: node n1: resolve: answered the decoy address 119.40.182.189",
        "ERROR[12] [18 1s] outbound/urltest[grp]: node n1: tcp: dial tcp 999.999.999.999:14888: i/o timeout",
        "ERROR[13] [19 1s] outbound/urltest[grp]: node n1: tcp: dial tcp 27.44.143.48:65536: i/o timeout",
        "ERROR[14] [20 1s] outbound/urltest[grp]: node n1: tcp: dial tcp 27.44.143.48:0: i/o timeout",
        "ERROR[15] [21 1s] outbound/urltest[grp]: node n1: tls: handshake: read tcp 192.168.90.32:0->27.44.143.2:12258: read: connection reset by peer",
        "ERROR[16] [22 1s] outbound/urltest[grp]: node n1: tcp: dial tcp 27.44.143.48:0443: i/o timeout",
        "ERROR[17] [23 1s] outbound/urltest[grp]: node https://evil/path: tls: handshake: context deadline exceeded",
        "ERROR[18] [24 1s] outbound/urltest[grp]: node bad[unclosed: tls: handshake: context deadline exceeded",
        "ERROR[19] [25 1s] outbound/urltest[grp]: node a: b: tls: handshake: context deadline exceeded",
        "ERROR[20] [26 1s] outbound/urltest[grp]: unexpected panic token=xyz",
        "ERROR[21] outbound/oix[psk=TEST]: node psk=TEST: snell reply: snell: server error 2: request denied",
        "ERROR[22] outbound/urltest[grp]: node token=TEST: tcp: dial tcp 192.0.2.1:443: i/o timeout",
        "ERROR[23] outbound/urltest[password=TEST]: node n1: tcp: dial tcp 192.0.2.1:443: i/o timeout",
        "ERROR[24] [10 1s] outbound/urltest[grp]: node foo https:evil: tls: handshake: context deadline exceeded",
        "ERROR[240] outbound/selector[g]: outbound not found: Bearer TEST",
        "ERROR[241] outbound/selector[g]: outbound not found: alice:demo@proxy",
        "ERROR[242] outbound/selector[g]: outbound not found: [https:demo]",
        "ERROR[25] [10 not-a-duration] outbound/oix[n1]: node n1: snell reply: snell: server error 2: request denied",
        "ERROR[26] [10 token=TEST] outbound/urltest[grp]: node n1: tcp: dial tcp 192.0.2.1:443: i/o timeout",
        "ERROR[27] [10 \x00SECRET_CRED] outbound/oix[n1]: node n1: snell reply: snell: server error 2: request denied",
        "ERROR[28]\noutbound/urltest[grp]: node n1: tcp: dial tcp 192.0.2.1:443: i/o timeout",
        "\x1b[31mERROR\x1b[0m[28]\noutbound/urltest[grp]: node n1: tcp: dial tcp 192.0.2.1:443: i/o timeout",
        "\x1b[31mFATAL\x1b[0m[47] [28 1s] outbound/oix[node-a]: node node-a: snell reply: snell: server error 2: request denied\nstack trace",
        "\x1b[31mERROR\x1b[0m[27] [\x1b[38;5;227m10\x1b[0m \x00SECRET] outbound/oix[n1]: node n1: snell reply: snell: server error 2: request denied",
        "2026-99-99 99:99:99 ERROR[29] outbound/oix[n1]: node n1: snell reply: snell: server error 2: request denied",
        "2026-02-31 12:01:01 ERROR[290] outbound/urltest[grp]: node n1: tcp: i/o timeout",
        "ERROR[30] [10 1s] outbound/oix[n1]: node n1: snell reply: snell: server error 2: request denied\t",
        "ERROR[300] [10 1s] outbound/oix[n1]: node n1: snell reply: snell: server error 2: request denied\t ",
        "FATAL[301] [10] outbound/oix[n1]: node n1: snell reply: snell: server error 2: request denied",
        "ERROR[302] [10 1s] outbound/oix: unexpected panic",
        "ERROR[303] [10 1s] router:  outbound not found: n1",
        "ERROR[31] [10 1s] outbound/urltest[grp]: node n1: tls: handshake: read tcp 192.0.2.2:31234->192.0.2.1:443: write: broken pipe",
        "ERROR[32] outbound/urltest[grp]: node n1: tls: handshake: write tcp 192.0.2.2:31234->192.0.2.1:443: read: connection reset by peer",
        "ERROR[33] [10 1s] outbound/urltest[grp]: node n1: tls: handshake: read tcp 192.0.2.2:31234->[2001:db8::1]:443: read: connection reset by peer",
        "ERROR[34] outbound/urltest[grp]: node n1: tcp: dial tcp 192.0.2.2:0->[2001:db8::1]:443: i/o timeout",
        "ERROR[35] [10 1s] outbound/urltest[grp]: node n1: tcp: dial tcp4 [2001:db8::1]:443: i/o timeout",
        "ERROR[36] [10 1s] outbound/urltest[grp]: node n1: tcp: dial tcp6 192.0.2.1:443: i/o timeout",
        "ERROR[37] [10 1s] outbound/urltest[grp]: node n1: tcp: dial tcp 192.0.2.2:0->999.999.999.999:443: i/o timeout",
        "ERROR[38] [10 1s] outbound/urltest[grp]: node n1: tcp: dial tcp [not-v6]:443: i/o timeout",
        "ERROR[39] [10 1s] outbound/urltest[grp]: node n1: tcp: dial tcp [2001:db8::1]:0: i/o timeout",
        "ERROR[40] [10 1s] outbound/urltest[grp]: node  n1 : tls: handshake: context deadline exceeded",
        "ERROR[41] [10 1s] outbound/urltest[a: b]: node n1: tls: handshake: context deadline exceeded",
        "ERROR[42] [4294967296 1s] outbound/oix[n1]: node n1: snell reply: snell: server error 2: request denied",
        "ERROR[43] [10 1s] outbound/urltest[grp]: outbound not found: psk=secret",
        "ERROR[44] [10 1s] router: outbound not found: https://evil/x",
        "ERROR[45] [10 1s] connection: outbound not found: ",
        "ERROR[46] router: outbound not found: n1",
        "ERROR[460] [10 1s] outbound/urltest[grp]: outbound not found: n unexpected panic",
        "ERROR[461] [10 1s] router: outbound not found: n 401 unauthorized",
        "FATAL[47] [28 1s] outbound/oix[node-a]: node node-a: snell reply: snell: server error 2: request denied",
        "ERROR[50] connection: open connection to 192.0.2.1:443 using outbound/urltest[grp]: node n1: tls: handshake: x509: certificate signed by unknown authority",
        "ERROR[51] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/urltest[grp]: node n1: tls: handshake: x509: certificate signed by unknown authority",
        "ERROR[52] [10 1s] connection: open connection to 999.999.999.999:65536 using outbound/oix[n1]: unexpected panic",
        "ERROR[520] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/oix[n1]: node z: snell reply: snell: server error 2: request denied",
        "ERROR[521] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/oix[n1]: catalog fetch failed",
        "ERROR[522] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/urltest[grp]: node n1: custom non-network failure",
        "ERROR[523] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/selector[oix-sel]: outbound not found: bad[unclosed",
        "ERROR[524] [10 1s] connection: listen packet connection using outbound/oix[n1]: node n1: snell reply: snell: server error 1: auth failed",
        "ERROR[525] [10 1s] connection: listen packet connection using outbound/oix[n1]: node n1: custom non-network failure",
        "ERROR[526] [10 1s] connection: open connection to [not-an-ip] using outbound/oix[n1]: EOF",
        "ERROR[527] [10 1s] connection: open connection to [" + ",".join(["192.0.2.1"] * 65) + "] using outbound/oix[n1]: EOF",
        "ERROR[528] [10 1s] outbound/urltest[grp]: node n1: tcp: dial tcp 192.0.2.1:443: " + ("x" * 300),
    ]
    reduced_only_negatives = [
        "ERROR[48] [27 1s] outbound/trojan[tj-1]: node tj-1: tls: handshake: context deadline exceeded",
        "WARN[49] [29 1s] outbound/urltest[grp]: node n1: tls: handshake: context deadline exceeded",
        "ERROR[53] [10 1s] connection: open connection to",
        "ERROR[54] [10 1s] connection: connection upload finished: token=SECRET",
        "ERROR[55] [10 1s] dns: lookup failed for example.com: Bearer eyJsecret",
        'ERROR[56] [10 1s] dns: lookup failed for example.com: Post "https://page.sui.pics/view/secret123": i/o timeout',
        'ERROR[57] [10 1s] dns: lookup failed for example.com: Post "https://1.1.1.1/dns-query?token=abc": i/o timeout',
        "ERROR[58] [10 1s] dns: lookup failed for example.com: access_token=SECRET",
        "ERROR[59] [10 1s] router: lookup example.com: [psk=SECRET]",
        "ERROR[60] [10 1s] router: lookup example.com: psk: SECRET",
        "ERROR[61] [10 1s] connection: report handshake success: remote error: tls: bad certificate",
        "ERROR[62] [10 1s] connection: listen packet connection using outbound/direct[direct]: x509: certificate signed by unknown authority",
        "ERROR[63] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/direct[direct]: remote error: tls: bad certificate",
        "ERROR[64] sing-box did not closed properly: token=SECRET",
        "ERROR[65] [10 1s] inbound/shadowsocks[oix-ss]: process connection from nonsense: outbound not found: n1",
        "ERROR[66] [10 1s] inbound/shadowsocks[oix-ss]: process connection from 192.168.90.10:55555: x509: certificate signed by unknown authority",
        "ERROR[67] [10 1s] inbound/shadowsocks[oix-ss]: process connection from 192.168.90.10:55555: outbound not found: psk=SECRET",
        "ERROR[68] [10 1s] inbound/shadowsocks[ oix-ss ]: process connection from 192.168.90.10:55555: EOF",
        "ERROR[69] [10 1s] inbound/shadowsocks[oix-ss]: connection closed: Bearer TEST",
        "ERROR[70] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/token=TEST[g]: i/o timeout",
        "ERROR[71] connection: open connection to invalid.invalid:443 using outbound/direct[direct]: i/o timeout",
        "ERROR[72] connection: open connection to :0 using outbound/direct[direct]: i/o timeout",
        "ERROR[529] [10 1ms] router: outbound not found: " + ("a" * 129),
        "ERROR[530] [10 1s] outbound/oix[region=us&psk=SECRET]: node region=us&psk=SECRET: snell reply: snell: server error 2: request denied",
        "ERROR[531] [10 1s] outbound/urltest[grp]: node x=token=SECRET: tcp: dial tcp 192.0.2.1:443: i/o timeout",
        "ERROR[532] [10 1s] router: outbound not found: [us]token=SECRET",
        "ERROR[533] [10 1s] router: outbound not found: secret_key=MYSECRET",
        "ERROR[534] [10 1s] dns: lookup failed for example.com: a=1&api_key=SECRET",
        "ERROR[535] [10 1s] dns: lookup failed for example.com: Authorization: Basic dXNlcjpwYXNz",
        'ERROR[536] [10 1s] dns: lookup failed for example.com: Post "https://hooks.evil.test:99999/v1/secret/sk-ant-api03-REALKEY": i/o timeout',
        'ERROR[537] [10 1s] sing-box did not closed properly: Get "http://api.example.com/token/eyJhbGciOiJIUzI1NiJ9.aaa.bbb": EOF',
        'ERROR[538] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/direct[direct]: Post "https://oix.example/sub/sk-ant-api03-SECRET": i/o timeout',
        "ERROR[539] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/urltest[grp]:  node n1: custom non-network failure",
        "ERROR[540] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/direct[direct]:  outbound not found: bad[unclosed",
        "ERROR[541] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/direct[direct]: outbound not found: ",
        "ERROR[542] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/direct[direct]: outbound not found:bad[unclosed",
        "ERROR[543] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/urltest[grp]: custom non-network failure",
        "ERROR[544] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/selector[oix-sel]: catalog fetch failed",
        "ERROR[545] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/urltest[grp]: SNELL: server error 3: unknown",
        "ERROR[546] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/urltest[grp]: NODE n1: arbitrary error",
        "ERROR[547] inbound/cloudflared[cf]: origin request: token=SECRET https://evil.test/view/123",
        "ERROR[548] inbound/http[h1]: http server serve error: token=SECRET use of closed network connection",
        "ERROR[549] conn-log: conn_log open failed: token=SECRET (dropped_delta=0, dropped=0, write_errors=1)",
        "ERROR[550] [10 1s] dns: lookup failed for example.com: " + ("x" * 4100),
        "ERROR[551] connection: listen packet connection using outbound/oix[n1]: node n1: snell reply: snell: server error 2: request denied",
        "ERROR[552] inbound/shadowsocks[ss]: process packet from 192.0.2.1:12345: token=SECRET",
    ]

    def _mk_rows(msgs: list[str]) -> list[dict[str, Any]]:
        return [
            {
                "_BOOT_ID": boot_id.replace("-", ""),
                "__REALTIME_TIMESTAMP": str(base_us + idx * 1000),
                "_SYSTEMD_UNIT": "sing-box-oix.service",
                "_SYSTEMD_INVOCATION_ID": "inv-oix",
                "_PID": "1034",
                "message": msg,
            }
            for idx, msg in enumerate(msgs)
        ]

    all_reduced_pos = positives + reduced_only_positives + [
        "ERROR[377940] [1040 1s] outbound/urltest[grp]: node n1: tls: handshake: write tcp 192.0.2.2:54540->192.0.2.1:443: write: connection timed out",
        "ERROR[377941] [1041 1s] connection: open connection to example.com:443 using outbound/urltest[non-oix]: dial tcp: lookup snell.example.com: no such host",
        "ERROR[377942] [1042 1s] connection: open packet connection to 192.0.2.1:53 using outbound/oix[n1]: dial udp 192.0.2.1:53: i/o timeout",
        "ERROR[377943] [1043 1s] connection: open connection to example.com:443 using outbound/oix[n1]: dial tcp: lookup example.com: no such host",
        "ERROR[377944] [1044 1ms] router: outbound not found: " + ("a" * 128),
        "ERROR[377945] [1045 1s] dns: lookup failed for auth.anthropic.com: i/o timeout",
        "ERROR[377946] [1046 1s] dns: lookup failed for token.actions.githubusercontent.com: context deadline exceeded",
        "ERROR[377947] [1047 1s] router: lookup oauth.googleapis.com: no such host",
        "ERROR[377948] [1048 1s] connection: open connection to auth.openai.com:443 using outbound/oix[hk-auth-01]: node hk-auth-01: snell reply: snell: server error 2: request denied",
        "ERROR[377949] [1049 1s] connection: open connection to auth.anthropic.com:443 using outbound/oix[n1]: dial tcp: lookup auth.anthropic.com on 127.0.0.53:53: no such host",
        "ERROR[377950] [1050 1s] outbound/oix[🇭🇰 香港 Basic 1]: node 🇭🇰 香港 Basic 1: snell reply: snell: server error 2: request denied",
        "ERROR[377951] [1051 1s] outbound/urltest[grp]: node hk-token-01: tcp: dial tcp: lookup node1.example.com on [::1]:53: i/o timeout",
        "ERROR[377952] [1052 1s] connection: open connection to 192.0.2.1:443 using outbound/selector[auto]: read tcp 192.0.2.2:54321->192.0.2.1:443: read: connection reset by peer",
        "ERROR[377953] [1053 1s] connection: open connection to 192.0.2.1:443 using outbound/urltest[cfip]: write tcp 192.0.2.2:54321->192.0.2.1:443: write: broken pipe",
        "ERROR[377954] [1054 1s] connection: open connection to 192.0.2.1:443 using outbound/selector[auto]: connection reset by peer",
        'ERROR[377955] [1055 1s] inbound/mixed[mixed-in]: process connection from 192.0.2.1:12345: Post "https://1.1.1.1/dns-query": i/o timeout',
        'ERROR[377956] [1056 1s] connection: open connection to 192.0.2.1:443 using outbound/urltest[grp]: Post "https://1.1.1.1/dns-query": i/o timeout',
    ]
    all_reduced_neg = negatives + reduced_only_negatives + [
        "ERROR[553] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/direct[direct]: outbound not found",
        "ERROR[554] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/direct[direct]: remote error: tls: handshake failure",
        'ERROR[555] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/oix[n1]: E: Get "https://1.1.1.1/dns-query": OF',
        'ERROR[556] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/oix[n1]: Post "https://[abcd]/dns-query": i/o timeout',
        'ERROR[557] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/oix[n1]: Get "https://../resolve": EOF',
        "ERROR[558] [10 1s] outbound/urltest[grp]: node x509:bad: snell reply: snell: server error 2: request denied",
        "ERROR[559] [10 1s] conn-log: conn_log queue overflow (dropped_delta=9999999999999999999999999999, dropped=15, write_errors=0)",
        "WARN[560] [10 1s] inbound/shadowtls[st]: client hello verify failed: token=SECRET",
        "INFO[561] [10 1s] inbound/mixed[m1]: connection closed: token=SECRET",
        "ERROR[562] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/oix[n1]: dial tcp: lookup invalid.invalid: no such host",
        "ERROR[563] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/direct[direct]: tls: server rejected ECH",
    ]
    out = _run_parse_proxy_vrl(_mk_rows(all_reduced_pos + all_reduced_neg))
    assert len(out) == len(all_reduced_pos) + len(all_reduced_neg)
    for i, m in enumerate(all_reduced_pos):
        assert out[i] == {
            "_proxy_kind": "expected_drop",
            "_metric_source": "journald:sing-box-oix",
        }, f"positive[{i}] failed: {m!r} -> {out[i]}"
    for j, m in enumerate(all_reduced_neg):
        idx = len(all_reduced_pos) + j
        assert out[idx] == {
            "_proxy_kind": "rejected",
            "_metric_source": "journald:sing-box-oix",
        }, f"negative[{j}] MUST reject: {m!r} -> {out[idx]}"

    # Structured-mode parity
    s_out = _run_parse_proxy_structured_vrl(_mk_rows(positives + negatives))
    assert len(s_out) == len(positives) + len(negatives)
    for i, m in enumerate(positives):
        assert s_out[i] == {"_proxy_kind": "ignore"}, f"structured positive[{i}] failed: {m!r} -> {s_out[i]}"
    for j, m in enumerate(negatives):
        idx = len(positives) + j
        assert s_out[idx].get("_proxy_kind") == "rejected" and s_out[idx].get("_metric_source") == "journald:sing-box-oix", (
            f"structured negative[{j}] MUST reject: {m!r} -> {s_out[idx]}"
        )
        extra_keys = set(s_out[idx]) - {"_proxy_kind", "_metric_source"}
        if m.startswith(("ERROR[51] ", "ERROR[520] ", "ERROR[521] ", "ERROR[522] ", "ERROR[523] ", "ERROR[524] ", "ERROR[525] ")):
            assert s_out[idx].get("_corr_dial_err") is True and s_out[idx].get("conn_id") == "10" and "_ts_s" in s_out[idx], s_out[idx]
        else:
            assert not extra_keys, f"unexpected keys on structured negative[{j}]: {s_out[idx]}"

    # Structured text-channel dial-error, ANSI+ctrl, benign `=`, and R4 single-fault parity checks
    struct_extra = [
        ("text_dial_error", "ERROR[377910] [1017 1s] connection: open connection to 192.0.2.1:443 using outbound/oix[n1]: node n1: snell reply: snell: server error 2: request denied"),
        ("text_dial_error", "ERROR[377911] [1018 1s] connection: open connection to 192.0.2.1:443 using outbound/urltest[grp]: node n1: tls: handshake: context deadline exceeded"),
        ("text_dial_error", "ERROR[377931] [1036 1s] connection: listen packet connection using outbound/oix[n1]: node n1: tcp: dial tcp 192.0.2.1:443: operation was canceled"),
        ("ignore", "ERROR[377935] connection: open connection to 192.0.2.1:443 using outbound/oix[n1]: node n1: snell reply: snell: server error 2: request denied"),
        ("text_open", "INFO [4 1s] outbound/direct[region=us]: outbound connection to 192.0.2.1:443"),
        ("rejected", "INFO [4 1s] outbound/direct[region=us]: outbound connection to 192.0.2.1:443\n"),
        ("rejected", "\x1b[31mINFO\x1b[0m [4 1s] outbound/direct[region=us]: outbound connection to 192.0.2.1:443\x00"),
        ("rejected", "INFO [4 1s] dns: exchanged A example.com. 60 IN A 192.0.2.1\n"),
        ("rejected", "\x1b[31mERROR\x1b[0m[1] conn-log: conn_log open failed (dropped_delta=0, dropped=0, write_errors=1)\n"),
        ("rejected", "ERROR [4 1s] connection: open connection to 192.0.2.1:443 using outbound/direct[direct]: remote error: tls: bad certificate"),
        ("rejected", "ERROR [4 1s] connection: open connection to 192.0.2.1:443 using outbound/direct[direct]: i/o timeout\n"),
        ("rejected", "ERROR [4 1s] connection: open connection to 192.0.2.1:443 using outbound/direct[direct]: i/o timeout\x00"),
        ("rejected", "2026-02-31 12:00:00 ERROR [4 1s] connection: open connection to 192.0.2.1:443 using outbound/direct[direct]: i/o timeout"),
        ("rejected", "ERROR [4 bad] connection: open connection to 192.0.2.1:443 using outbound/direct[direct]: i/o timeout"),
        ("rejected", "ERROR [4 1s] connection: open connection to 192.0.2.1:443 using outbound/direct[token=SECRET]: i/o timeout"),
        ("rejected", "ERROR [4 1s] connection: listen packet connection using outbound/direct[token=SECRET]: i/o timeout"),
        ("rejected", "FATAL[47] [4 1s] connection: open connection to 192.0.2.1:443 using outbound/direct[direct]: i/o timeout"),
        ("rejected", "ERROR [4 1s] connection: open connection to 192.0.2.1:443 using outbound/direct[direct]:x509: certificate signed by unknown authority"),
        ("rejected", "ERROR [4 1s] connection: open connection to 192.0.2.1:99999 using outbound/direct[direct]: i/o timeout"),
        ("rejected", "ERROR [4 1s] connection: open connection to 192.0.2.1:443 using outbound/direct[direct]:  i/o timeout"),
        ("rejected", "ERROR [4 1s] connection: listen packet connection using outbound/direct[direct]: x509: certificate signed by unknown authority"),
        ("rejected", "ERROR [4 1s] connection: open connection to 192.0.2.1:443 using outbound/direct[direct]: " + ("x" * 4100)),
        ("rejected", "FATAL[47] [28\n1s] outbound/oix[node-a]: node node-a: snell reply: snell: server error 2: request denied"),
        ("rejected", "FATAL[47] [28\n1s] conn-log: conn_log open failed (dropped_delta=0, dropped=0, write_errors=1)"),
        ("rejected", "INFO[1] [10\n1s] router: found process path: /usr/bin/curl --secret, user: root"),
        ("rejected", "\x1b[36m2026-01-01 12:00:00\x1b[0m\t\x1b[31mFATAL\x1b[0m [4 1s] outbound/oix[n1]: panic"),
        ("rejected", "INFO [4 bad] dns: exchanged A example.org. 60 IN A 192.0.2.1"),
        ("rejected", "ERROR [4 bad] conn-log: conn_log queue overflow (dropped_delta=10, dropped=15, write_errors=0)"),
        ("rejected", "ERROR[1] [10 1s] outbound/urltest[grp]: node x509:bad: snell reply: snell: server error 2: request denied"),
        ("rejected", "ERROR[543] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/urltest[grp]: custom non-network failure"),
        ("rejected", "ERROR[544] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/selector[oix-sel]: catalog fetch failed"),
        ("rejected", "ERROR[545] [10 1s] connection: open connection to 192.0.2.1:443 using outbound/urltest[grp]: SNELL: server error 3: unknown"),
        ("rejected", "ERROR[551] connection: listen packet connection using outbound/oix[n1]: node n1: snell reply: snell: server error 2: request denied"),
        ("text_dial_error", "ERROR[377940] [1040 1s] connection: open connection to example.com:443 using outbound/urltest[grp]: node n1: tls: handshake: write tcp 192.0.2.2:54540->192.0.2.1:443: write: connection timed out"),
        ("text_dial_error", "ERROR[377942] [1042 1s] connection: open packet connection to 192.0.2.1:53 using outbound/oix[n1]: dial udp 192.0.2.1:53: i/o timeout"),
        ("text_dial_error", "ERROR[377943] [1043 1s] connection: open connection to auth.anthropic.com:443 using outbound/oix[hk-auth-01]: dial tcp: lookup auth.anthropic.com on 127.0.0.53:53: no such host"),
        ("text_dial_error", "ERROR[377952] [1052 1s] connection: open connection to 192.0.2.1:443 using outbound/selector[auto]: read tcp 192.0.2.2:54321->192.0.2.1:443: read: connection reset by peer"),
        ("text_open", "INFO [4 1s] outbound/oix[🇭🇰 香港 Basic 1]: outbound connection to 192.0.2.1:443"),
        ("rejected", "\x1b[32mINFO\x1b[0m [\x1b[38;5;227m4\x1b[0m \x00SECRET] outbound/direct[region=us]: outbound connection to 192.0.2.1:443"),
        ("rejected", "\x1b[32mINFO\x1b[0m [\x1b[38;5;227m4\x1b[0m \x00SECRET] dns: exchanged A example.com. 60 IN A 192.0.2.1"),
        ("rejected", "2026-01-01 99:99:99 INFO [4 1s] outbound/direct[direct]: outbound connection to 192.0.2.1:443"),
        ("rejected", "2026-01-01 99:99:99 INFO [4 1s] dns: exchanged A example.com. 60 IN A 192.0.2.1"),
        ("rejected", "INFO[1]\t[10 1s]\toutbound/direct[direct]: outbound connection to 192.0.2.1:443"),
    ]
    se_out = _run_parse_proxy_structured_vrl(_mk_rows([m for _, m in struct_extra]))
    assert len(se_out) == len(struct_extra)
    for (exp_kind, m), got in zip(struct_extra, se_out, strict=True):
        assert got["_proxy_kind"] == exp_kind, f"structured extra failed: {m!r} expected {exp_kind}, got {got}"
    for idx_corr in (9, 10, 19, 20, 21):
        assert (
            se_out[idx_corr].get("_corr_dial_err") is True
            and se_out[idx_corr].get("conn_id") == "4"
            and isinstance(se_out[idx_corr].get("_ts_s"), int)
        ), (idx_corr, se_out[idx_corr])

    # JSON path & finalize_conn.vrl symmetric tag/user credential & scheme checks
    def _jconn(overrides: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "conn_log_v": 1,
            "conn_id": "42",
            "inbound": "mixed",
            "outbound": "region=us",
            "dst_ip": "192.0.2.1",
            "dst_port": 443,
        }
        payload.update(overrides)
        return {
            "_BOOT_ID": boot_id.replace("-", ""),
            "__REALTIME_TIMESTAMP": str(base_us),
            "_SYSTEMD_UNIT": "sing-box-oix.service",
            "SYSLOG_IDENTIFIER": "sing-box-conn",
            "_TRANSPORT": "journal",
            "message": json.dumps(payload),
        }

    jc_out = _run_parse_proxy_structured_vrl(
        [
            _jconn({}),
            _jconn({"outbound": "token=TEST"}),
            _jconn({"outbound": "Bearer TEST"}),
            _jconn({"outbound": "alice:demo@proxy"}),
            _jconn({"outbound": "foo https:evil"}),
            _jconn({"outbound": "[https:demo]"}),
            _jconn({"outbound": "region=us&token=SECRET"}),
            _jconn({"outbound": "[us]psk=SECRET"}),
            _jconn({"outbound": "secret_key=MYSECRET"}),
            _jconn({"os_user": "foo\x07https:evil", "inbound_user": "foo\x07token=SECRET", "process_path": "/opt/app/runner token=MYSECRET", "cgroup": "/system.slice/token=MYSECRET.scope"}),
            _jconn({"os_user": "u=1&password=SECRET", "inbound_user": "a=psk=SECRET"}),
            _jconn({"outbound": "🇭🇰 香港 Basic 1", "process_path": "/Applications/Basic Calculator.app/Contents/MacOS/Basic Calculator", "cgroup": "/foo:bar/user@1000.service"}),
            _jconn({"cgroup": "/system.slice/token\x07=sk-ant-api03-REALKEY.scope", "inbound_user": "alice:sec\tret@host", "process_path": "/home/u/.local/share/ucc/profiles/victim/../../tmp/evil"}),
            _jconn({"cgroup": r"/system.slice/token\x3dsk-ant-api03-REALKEY.scope"}),
            _jconn({"cgroup": "/system.slice/Bearer\x07sk-ant-api03-REALKEY.scope"}),
        ]
    )
    assert jc_out[0]["_proxy_kind"] == "structured_conn" and jc_out[0]["outbound"] == "region=us"
    for k in range(1, 9):
        assert jc_out[k]["_proxy_kind"] == "rejected", f"json tag negative[{k}] -> {jc_out[k]}"
    assert jc_out[9]["_proxy_kind"] == "structured_conn" and jc_out[9]["partial"] is True
    assert "os_user" not in jc_out[9] and "inbound_user" not in jc_out[9] and "process_path" not in jc_out[9] and "cgroup" not in jc_out[9]
    assert jc_out[10]["_proxy_kind"] == "structured_conn" and jc_out[10]["partial"] is True
    assert "os_user" not in jc_out[10] and "inbound_user" not in jc_out[10]
    assert jc_out[11]["_proxy_kind"] == "structured_conn" and jc_out[11]["partial"] is False and jc_out[11]["outbound"] == "🇭🇰 香港 Basic 1" and jc_out[11]["cgroup"] == "/foo:bar/user@1000.service"
    assert jc_out[12]["_proxy_kind"] == "structured_conn" and jc_out[12]["partial"] is True and "cgroup" not in jc_out[12] and "inbound_user" not in jc_out[12] and "process_path" not in jc_out[12] and "profile" not in jc_out[12]
    assert jc_out[13]["_proxy_kind"] == "structured_conn" and jc_out[13]["partial"] is True and "cgroup" not in jc_out[13]
    assert jc_out[14]["_proxy_kind"] == "structured_conn" and jc_out[14]["partial"] is True and "cgroup" not in jc_out[14]

    fc_out = _run_vrl(
        "finalize_conn.vrl",
        [
            jc_out[0],
            {**jc_out[0], "outbound": "token=TEST"},
            {**jc_out[0], "inbound_user": "foo https:evil", "os_user": "foo?https:evil"},
            {**jc_out[0], "inbound_user": "Bearer?TEST"},
            {**jc_out[0], "outbound": "region=us&token=SECRET"},
            {**jc_out[0], "os_user": "u=1&password=SECRET", "process_path": "/opt/app/runner token=MYSECRET", "cgroup": "/system.slice/token=MYSECRET.scope"},
            {**jc_out[0], "os_user": "token?=SECRET", "inbound_user": "alice:sec?ret@host", "cgroup": "/system.slice/token?=SECRET.scope"},
            {**jc_out[0], "cgroup": r"/system.slice/token\x3dSECRET.scope"},
            {**jc_out[0], "outbound": "🇭🇰 香港 Basic 1", "process_path": "/Applications/Basic Calculator.app/Contents/MacOS/Basic Calculator"},
        ],
    )
    assert fc_out[0]["outbound"] == "region=us" and fc_out[0]["partial"] is False
    assert fc_out[1].get("_conn_rejected") is True
    assert fc_out[2]["partial"] is True and "inbound_user" not in fc_out[2] and "os_user" not in fc_out[2]
    assert fc_out[3]["partial"] is True and "inbound_user" not in fc_out[3]
    assert fc_out[4].get("_conn_rejected") is True
    assert fc_out[5]["partial"] is True and "os_user" not in fc_out[5] and "process_path" not in fc_out[5] and "cgroup" not in fc_out[5]
    assert fc_out[6]["partial"] is True and "os_user" not in fc_out[6] and "inbound_user" not in fc_out[6] and "cgroup" not in fc_out[6]
    assert fc_out[7]["partial"] is True and "cgroup" not in fc_out[7]
    assert fc_out[8]["outbound"] == "🇭🇰 香港 Basic 1" and fc_out[8]["partial"] is False and fc_out[8]["process_path"].endswith("Basic Calculator")


def test_vrl_parse_int_base10_and_parse_audit_contract_parity() -> None:
    """Every parse_int( call across modules/obs/vector/*.vrl specifies base: 10,
    parse_audit/parse_auth/parse_canary enforce contract § 1/§ 2.4/§ 4.14, and
    mk-shipper-config.nix structuredTextSignalRe admits unkeyed OIX/outbound-not-found lines."""
    import re

    vrl_dir = HERE / "vector"
    offenders: list[str] = []
    for p in sorted(vrl_dir.glob("*.vrl")):
        text = p.read_text()
        for m in re.finditer(r"\bparse_int\(", text):
            depth, i = 1, m.end()
            while i < len(text) and depth > 0:
                if text[i] == "(":
                    depth += 1
                elif text[i] == ")":
                    depth -= 1
                i += 1
            call_src = text[m.start() : i]
            if "base: 10" not in call_src:
                lineno = text.count("\n", 0, m.start()) + 1
                offenders.append(f"{p.name}:{lineno}: {call_src}")
    assert not offenders, f"parse_int without explicit base: 10: {offenders}"

    # Runtime leading-zero decimal base: 10 check (would fail under base-0/octal)
    js_out = _run_vrl(
        "parse_journald_suppressed.vrl",
        [
            {
                "__REALTIME_TIMESTAMP": "1798611849919483",
                "_BOOT_ID": "33333333444445558666777777777777",
                "message": "Suppressed 08 messages from sing-box-oix.service",
            }
        ],
    )
    assert js_out[0]["_suppressed_hit"] is True and js_out[0]["suppressed_count"] == 8, js_out[0]

    # All 5 parse_audit.vrl streams + contract § 1 / § 2.4 edge cases
    bid = "33333333-4444-4555-8666-777777777777"
    base_ts = "2026-12-30T07:00:00.123456789Z"
    audit_cases = [
        # 0: seat 9-digit ns UTC -> emit
        ("emit", {"schema_v": 1, "stream": "seat", "event_id": "v1:aaaaaaaaaaaaaaaaaaaaaaaa", "_time": base_ts, "boot_id": bid, "session_id": "54ff8877", "event": "start", "pid": 1234, "model": "anthropic/claude-opus-4-6", "cwd": "/home/caoer115", "cgroup": "/system.slice/system-sshd\\x2dvsock.slice"}),
        # 1: seat offset timestamp -> emit %.9fZ
        ("emit", {"schema_v": 1, "stream": "seat", "event_id": "v1:bbbbbbbbbbbbbbbbbbbbbbbb", "_time": "2026-12-30T15:00:00.123456+08:00", "boot_id": bid, "session_id": "54ff8877", "event": "start", "pid": 1234, "cwd": ".../repo"}),
        # 2: seat URL/argv cwd -> rejected
        ("rejected", {"schema_v": 1, "stream": "seat", "event_id": "v1:cccccccccccccccccccccccc", "_time": base_ts, "boot_id": bid, "session_id": "54ff8877", "event": "start", "pid": 1234, "cwd": "/usr/bin/curl --token=SECRET https://evil.test/view/secret123?k=v"}),
        # 3: seat leap second :60 -> rejected
        ("rejected", {"schema_v": 1, "stream": "seat", "event_id": "v1:cccccccccccccccccccccc01", "_time": "2026-12-30T07:00:60Z", "boot_id": bid, "session_id": "54ff8877", "event": "start", "pid": 1234}),
        # 4: seat empty boot_id -> rejected
        ("rejected", {"schema_v": 1, "stream": "seat", "event_id": "v1:cccccccccccccccccccccc02", "_time": base_ts, "boot_id": "", "session_id": "54ff8877", "event": "start", "pid": 1234}),
        # 5: launch valid spaced script_path + (deleted) ancestor -> emit
        ("emit", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddddd", "_time": base_ts, "profile": "ucc-amber", "pid": 42, "cwd": "/home/u", "ancestors": [{"pid": 1, "exe": "/usr/bin/bash (deleted)"}], "script_path": "/home/u/My Script.py"}),
        # 6: launch NixOS bin arg ancestor -> rejected
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd01", "_time": base_ts, "profile": "ucc-amber", "pid": 42, "cwd": "/home/u", "ancestors": [{"pid": 8, "exe": "/run/current-system/sw/bin/curl TESTARG"}]}),
        # 7: launch multi-slash bin arg ancestor -> rejected
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd02", "_time": base_ts, "profile": "ucc-amber", "pid": 42, "cwd": "/home/u", "ancestors": [{"pid": 8, "exe": "/usr//bin/curl TESTARG"}]}),
        # 8: launch dotdot ancestor -> rejected
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd03", "_time": base_ts, "profile": "ucc-amber", "pid": 42, "cwd": "/home/u", "ancestors": [{"pid": 8, "exe": "/usr/./bin/curl TESTARG"}]}),
        # 9: launch NixOS script_path arg -> rejected
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd04", "_time": base_ts, "profile": "ucc-amber", "pid": 42, "cwd": "/home/u", "ancestors": [], "script_path": "/run/current-system/sw/bin/bash TESTARG"}),
        # 10: launch script_path trailing arg -> rejected
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd05", "_time": base_ts, "profile": "ucc-amber", "pid": 42, "cwd": "/home/u", "ancestors": [], "script_path": "/home/u/My Script.py arg1"}),
        # 11: launch credential profile -> rejected
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd06", "_time": base_ts, "profile": "token=TEST", "pid": 42, "cwd": "/home/u", "ancestors": []}),
        # 12: launch bad ancestor pid<=0 -> rejected
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd07", "_time": base_ts, "profile": "ucc-amber", "pid": 42, "cwd": "/home/u", "ancestors": [{"pid": 0, "exe": "/usr/bin/bash"}]}),
        # 13: req valid -> emit
        ("emit", {"schema_v": 1, "stream": "req", "event_id": "v1:eeeeeeeeeeeeeeeeeeeeeeee", "_time": base_ts, "boot_id": bid, "session_id": "12345678", "request_id": "req_1", "model": "claude-opus-4-6", "profile": "ucc-amber"}),
        # 14: req CLI flag in model -> rejected
        ("rejected", {"schema_v": 1, "stream": "req", "event_id": "v1:eeeeeeeeeeeeeeeeeeeeee01", "_time": base_ts, "boot_id": bid, "session_id": "12345678", "request_id": "req_1", "model": "demo --flag TESTARG"}),
        # 15: pick valid spaced .sh script -> emit
        ("emit", {"schema_v": 1, "stream": "pick", "event_id": "v1:ffffffffffffffffffffffff", "_time": base_ts, "boot_id": bid, "picked": "ucc-amber", "picker": "claude", "strategy": "round-robin", "pid": 77, "ancestors": [], "cwd": "/home/u", "script_path": "/home/u/My Script.sh", "launch_model": "claude-opus-4-6"}),
        # 16: pick mid-string URI in launch_model -> rejected
        ("rejected", {"schema_v": 1, "stream": "pick", "event_id": "v1:ffffffffffffffffffffff01", "_time": base_ts, "boot_id": bid, "picked": "ucc-amber", "picker": "claude", "strategy": "round-robin", "pid": 77, "ancestors": [], "cwd": "/home/u", "launch_model": "foo https:evil"}),
        # 17: binding valid spaced unicode exit_tag + exit_ip -> emit
        ("emit", {"schema_v": 1, "stream": "binding", "event_id": "v1:111111111111111111111111", "_time": base_ts, "boot_id": bid, "profile": "ucc-amber", "account": "alice@example.com", "account_provider": "anthropic", "exit_tag": "🇺🇸 us-res-bwg-fmt", "exit_ip": "198.51.100.20", "reason": "change"}),
        # 18: binding mid-string scheme in exit_tag -> rejected
        ("rejected", {"schema_v": 1, "stream": "binding", "event_id": "v1:111111111111111111111101", "_time": base_ts, "boot_id": bid, "profile": "ucc-amber", "account": "a", "account_provider": "other", "exit_tag": "test https:example", "reason": "change"}),
        # 19: binding uppercase account -> rejected
        ("rejected", {"schema_v": 1, "stream": "binding", "event_id": "v1:111111111111111111111102", "_time": base_ts, "boot_id": bid, "profile": "ucc-amber", "account": "Alice@example.com", "account_provider": "other", "exit_tag": "ex-1", "reason": "change"}),
        # 20-26: R3-2 & R3-15 audit hardening
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd08", "_time": base_ts, "profile": "u=1&secret=MYKEY", "pid": 42, "cwd": "/home/u", "ancestors": []}),
        ("rejected", {"schema_v": 1, "stream": "req", "event_id": "v1:eeeeeeeeeeeeeeeeeeeeee02", "_time": base_ts, "boot_id": bid, "session_id": "12345678", "request_id": "req_1", "model": "anthropic/token=SECRET"}),
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd09", "_time": base_ts, "profile": "ucc-amber", "pid": 42, "cwd": "/home/u", "ancestors": [{"pid": 8, "exe": "./bin/curl SECRET_ARG"}]}),
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd10", "_time": base_ts, "profile": "ucc-amber", "pid": 42, "cwd": "/home/u", "ancestors": [], "script_path": ".../sw/bin/curl SECRET_ARG"}),
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd11", "_time": base_ts, "profile": "ucc-amber", "pid": 42, "cwd": "/home/u", "ancestors": [], "script_path": "//"}),
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd12", "_time": base_ts, "profile": "ucc-amber", "pid": 42, "cwd": "/home/u token=SECRET", "ancestors": []}),
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd13", "_time": base_ts, "profile": "ucc-amber", "pid": 42, "cwd": "/home/u/.. arg", "ancestors": []}),
        # R4-1 (P0): Linux bare /proc/<pid>/comm fallback ancestors (`systemd`, `sshd-session`, `unknown`) & clean `.../sw/bin/bash`
        ("emit", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd14", "_time": base_ts, "profile": "ucc-amber", "pid": 42, "cwd": "/Users/zt/Documents/Basic Notes", "cgroup": "/foo:bar/user@1000.service", "ancestors": [{"pid": 1, "exe": "systemd"}, {"pid": 120, "exe": "sshd-session"}, {"pid": 300, "exe": ".../sw/bin/bash"}]}),
        ("emit", {"schema_v": 1, "stream": "pick", "event_id": "v1:ffffffffffffffffffffff02", "_time": base_ts, "boot_id": bid, "picked": "ucc-amber", "picker": "claude", "strategy": "round-robin", "pid": 77, "ancestors": [{"pid": 1, "exe": "systemd"}, {"pid": 99, "exe": "unknown"}], "cwd": "/home/u", "launch_model": "Gemini Basic 2.5"}),
        ("emit", {"schema_v": 1, "stream": "binding", "event_id": "v1:111111111111111111111103", "_time": base_ts, "boot_id": bid, "profile": "ucc-amber", "account": "alice@example.com", "account_provider": "anthropic", "exit_tag": "🇭🇰 香港 Basic 1", "reason": "change"}),
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd15", "_time": base_ts, "profile": "ucc-amber", "pid": 42, "cwd": "/home/u", "ancestors": [], "script_path": ".../local/bin/curl SECRET_ARG"}),
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd16", "_time": base_ts, "profile": "ucc-amber", "pid": 42, "cwd": "...///", "ancestors": []}),
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd17", "_time": base_ts, "profile": "secretKey=MYKEY", "pid": 42, "cwd": "/home/u", "ancestors": []}),
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd18", "_time": base_ts, "profile": "ucc-amber", "pid": 42, "cwd": "/home/u", "cgroup": r"/system.slice/token\x3dSECRET.scope", "ancestors": []}),
    ]
    a_out = _run_vrl("parse_audit.vrl", [{"message": json.dumps(d)} for _, d in audit_cases])
    assert len(a_out) == len(audit_cases)
    for i, ((exp, _), got) in enumerate(zip(audit_cases, a_out, strict=True)):
        assert got["_audit_kind"] == exp, f"audit_cases[{i}] expected {exp}, got {got}"
    assert a_out[0]["_time"] == "2026-12-30T07:00:00.123456789Z"
    assert a_out[1]["_time"] == "2026-12-30T07:00:00.123456000Z"

    # parse_auth.vrl parity: /view/ sudo command redaction, sshd expected_drop branches, & i64::MAX timestamp rejection
    auth_out = _run_vrl(
        "parse_auth.vrl",
        [
            {
                "__REALTIME_TIMESTAMP": "1798614000000000",
                "__MONOTONIC_TIMESTAMP": "1234",
                "_BOOT_ID": "33333333444445558666777777777777",
                "SYSLOG_IDENTIFIER": "sudo",
                "_EXE": "/run/wrappers/bin/sudo",
                "message": "alex : PWD=/home/alex ; USER=root ; COMMAND=/opt/view/EXAMPLE",
            },
            {
                "__REALTIME_TIMESTAMP": "1798614001000000",
                "__MONOTONIC_TIMESTAMP": "1235",
                "_BOOT_ID": "33333333444445558666777777777777",
                "SYSLOG_IDENTIFIER": "sshd",
                "_EXE": "/usr/sbin/sshd",
                "message": "Received SIGHUP; restarting.",
            },
            {
                "__REALTIME_TIMESTAMP": "1798614002000000",
                "__MONOTONIC_TIMESTAMP": "1236",
                "_BOOT_ID": "33333333444445558666777777777777",
                "SYSLOG_IDENTIFIER": "sshd",
                "_EXE": "/usr/sbin/sshd",
                "message": "error: Bind to port 22 on 0.0.0.0 failed: Address already in use.",
            },
            {
                "__REALTIME_TIMESTAMP": "1798614003000000",
                "__MONOTONIC_TIMESTAMP": "1237",
                "_BOOT_ID": "33333333444445558666777777777777",
                "SYSLOG_IDENTIFIER": "sshd",
                "_EXE": "/usr/sbin/sshd",
                "message": "error: connect_to 127.0.0.1 port 8080: failed.",
            },
            {
                "__REALTIME_TIMESTAMP": "1798614004000000",
                "__MONOTONIC_TIMESTAMP": "1238",
                "_BOOT_ID": "33333333444445558666777777777777",
                "SYSLOG_IDENTIFIER": "sshd",
                "_EXE": "/usr/sbin/sshd",
                "message": "error: connect_to 127.0.0.1 port 65536: failed.",
            },
            {
                "__REALTIME_TIMESTAMP": "9223372036854775807",
                "__MONOTONIC_TIMESTAMP": "1239",
                "_BOOT_ID": "33333333444445558666777777777777",
                "SYSLOG_IDENTIFIER": "sshd",
                "_EXE": "/usr/sbin/sshd",
                "message": "Received SIGHUP; restarting.",
            },
            {
                "__REALTIME_TIMESTAMP": "1798614005000000",
                "__MONOTONIC_TIMESTAMP": "1240",
                "_BOOT_ID": "33333333444445558666777777777777",
                "SYSLOG_IDENTIFIER": "sshd",
                "_EXE": "/usr/sbin/sshd",
                "message": "Accepted publickey for alex from 192.0.2.1 port 65536 ssh2",
            },
            {
                "__REALTIME_TIMESTAMP": "1798614006000000",
                "__MONOTONIC_TIMESTAMP": "bad",
                "_BOOT_ID": "33333333444445558666777777777777",
                "SYSLOG_IDENTIFIER": "sshd",
                "_EXE": "/usr/sbin/sshd",
                "message": "Accepted publickey for alex from 192.0.2.1 port 22 ssh2",
            },
        ],
    )
    assert auth_out[0]["_auth_kind"] == "emit" and auth_out[0]["executable"] == "ambiguous" and "/view/" not in auth_out[0]["_msg"], auth_out[0]
    assert auth_out[1]["_auth_kind"] == "expected_drop", auth_out[1]
    assert auth_out[2]["_auth_kind"] == "expected_drop", auth_out[2]
    assert auth_out[3]["_auth_kind"] == "expected_drop", auth_out[3]
    assert auth_out[4]["_auth_kind"] == "rejected", auth_out[4]
    assert auth_out[5]["_auth_kind"] == "rejected", auth_out[5]
    assert auth_out[6]["_auth_kind"] == "rejected", auth_out[6]
    assert auth_out[7]["_auth_kind"] == "rejected", auth_out[7]

    # R4-6: parse_kfw & parse_guest reject i64::MAX __REALTIME_TIMESTAMP cleanly
    kfw_out = _run_vrl(
        "parse_kfw.vrl",
        [
            {
                "__REALTIME_TIMESTAMP": "9223372036854775807",
                "__MONOTONIC_TIMESTAMP": "1234",
                "_BOOT_ID": "33333333444445558666777777777777",
                "message": "no-direct-anthropic vm1: IN=tap1 OUT=eth0 SRC=192.0.2.2 DST=192.0.2.1 PROTO=TCP DPT=443",
            }
        ],
    )
    assert kfw_out[0]["_kfw_kind"] == "rejected", kfw_out[0]
    guest_out = _run_vrl(
        "parse_guest.vrl",
        [
            {
                "__REALTIME_TIMESTAMP": "9223372036854775807",
                "__MONOTONIC_TIMESTAMP": "1234",
                "_BOOT_ID": "33333333444445558666777777777777",
                "UNIT": "microvm@vm1.service",
                "message": "Started microvm@vm1.service.",
            }
        ],
    )
    assert guest_out[0]["_guest_kind"] == "rejected", guest_out[0]

    # parse_canary.vrl contract § 1 / § 2.4 / § 4.14 parity (incl. R3-12 cred checks)
    canary_base = {
        "schema_v": 1,
        "stream": "canary",
        "event_id": "v1:222222222222222222222222",
        "_time": "2026-12-30T07:00:00.123456789Z",
        "boot_id": bid,
        "canary_id": "c-1",
        "target_host": "example.com",
        "target_port": 443,
        "dial_ok": True,
    }
    canary_out = _run_vrl(
        "parse_canary.vrl",
        [
            {"message": json.dumps(canary_base)},
            {"message": json.dumps({**canary_base, "schema_v": 2})},
            {"message": json.dumps({**canary_base, "target_port": "443"})},
            {"message": json.dumps({**canary_base, "dial_ok": "true"})},
            {"message": json.dumps({**canary_base, "_time": "2026-02-31T00:00:00Z"})},
            {"message": json.dumps({**canary_base, "canary_id": "https://evil/x"})},
            {"message": json.dumps({**canary_base, "canary_id": "token=SECRET"})},
            {"message": json.dumps({**canary_base, "canary_id": "alice:secret@host"})},
            {"message": json.dumps({**canary_base, "canary_id": "[https:evil]"})},
        ],
    )
    assert canary_out[0]["_canary_kind"] == "emit", canary_out[0]
    for k in range(1, 9):
        assert canary_out[k]["_canary_kind"] == "rejected", f"canary[{k}] -> {canary_out[k]}"

    # mk-shipper-config.nix structuredTextSignalRe + storeTimeoutSecs >= 45 + dial_err_corr routing
    nix_text = (HERE / "mk-shipper-config.nix").read_text()
    assert "timeout_secs = cfg.storeTimeoutSecs or 45;" in nix_text
    assert '_corr_dial_err == true' in nix_text
    sig_m = re.search(r"structuredTextSignalRe\s*=\s*''(.+?)''\s*;", nix_text, re.S)
    assert sig_m is not None
    sig_re = re.compile(sig_m.group(1))
    for line in (
        "ERROR[387565] outbound/oix[🇺🇸 美国 Fusion 2]: node 🇺🇸 美国 Fusion 2: snell reply: snell: server error 4: setup failed",
        "FATAL[301] [10] outbound/oix[n1]: node n1: snell reply: snell: server error 2: request denied",
        "FATAL[301] [10\n1s] outbound/oix[n1]: node n1: snell reply: snell: server error 2: request denied",
        "FATAL[301] [10\n1s] conn-log: conn_log open failed (dropped_delta=0, dropped=0, write_errors=1)",
        "ERROR[302] [10 1s] outbound/oix: unexpected panic",
        "ERROR[377906] [1013 1ms] router: outbound not found: n1",
        "ERROR[46] router: outbound not found: n1",
        "ERROR[50] connection: open connection to 192.0.2.1:443 using outbound/urltest[grp]: node n1: x509: bad",
    ):
        assert sig_re.search(line), f"structuredTextSignalRe missed: {line!r}"
    # R4-8 / R4-10 / R4-16: evaluate shipper.nix options via _nix_eval_json
    shipper_eval = _nix_eval_json(
        f"""
        let
          pkgs = import <nixpkgs> {{}};
          lib = pkgs.lib;
          eval = extra: (lib.evalModules {{
            modules = [
              ({{ ... }}: {{
                options.assertions = lib.mkOption {{ type = lib.types.listOf lib.types.attrs; default = []; }};
                options.users = lib.mkOption {{ type = lib.types.attrsOf lib.types.anything; default = {{}}; }};
                options.systemd = lib.mkOption {{ type = lib.types.attrsOf lib.types.anything; default = {{}}; }};
                options.environment = lib.mkOption {{ type = lib.types.attrsOf lib.types.anything; default = {{}}; }};
                options.security.sudo.package = lib.mkOption {{ type = lib.types.package; default = pkgs.sudo; }};
                config._module.args = {{ inherit pkgs; }};
              }})
              {HERE / "shipper.nix"}
              ({{
                osf.obs.shipper = {{
                  enable = true;
                  host = "cos-stex-proxy";
                  class = "cos";
                  storeUrl = "https://fleet-logs.0xdao.app/insert/jsonline";
                  enableProxy = true;
                  proxyUnit = "sing-box-oix";
                }} // extra;
              }})
            ];
          }}).config;
          d = eval {{}};
          c = eval {{ storeTimeoutSecs = 60; }};
        in {{
          defTimeout = d.osf.obs.shipper.storeTimeoutSecs;
          defGrace = d.osf.obs.shipper.gracefulShutdownLimitSecs;
          defStop = d.systemd.services.vector.serviceConfig.TimeoutStopSec;
          canaryStart = d.systemd.services.obs-canary.serviceConfig.TimeoutStartSec;
          custTimeout = c.osf.obs.shipper.storeTimeoutSecs;
          custGrace = c.osf.obs.shipper.gracefulShutdownLimitSecs;
        }}
        """
    )
    assert shipper_eval == {
        "defTimeout": 45,
        "defGrace": 55,
        "defStop": 70,
        "canaryStart": "30s",
        "custTimeout": 60,
        "custGrace": 70,
    }, shipper_eval
    assert not sig_re.search("cfip supervisor: rotated exit pool successfully")


def test_r5_followups_cgroup_systemd_unit_and_canary_budget(monkeypatch: Any) -> None:
    """R5-2 / R5-3 / R5-4:
    1. Structured cgroup non-NUL control byte (`0::/user.slice/s\\x07x`) sanitizes to `/user.slice/s?x`
       through parse_proxy_structured.vrl -> finalize_conn.vrl, and canonical systemd `\\x20` escaped spaces
       pass while `Bearer\\x20SECRET`, raw whitespace, and `\\x3f` reject.
    2. parse_audit.vrl decodes systemd hex-escaped security delimiters on `systemd_unit` (`launch`/`pick`)
       and allows canonical `Analysis\\x20Worker.scope` on `cgroup`/`systemd_unit`.
    3. obs-canary.py bounds hung DNS via daemon-thread `_resolve_addrinfo()`, splits budget across 6+
       blackholed addresses within one monotonic deadline (< 30s TimeoutStartSec), clamps
       `OBS_CANARY_TIMEOUT_SECS` to `[0.05, 25.0]`, and preserves `OBS_HOST_FROM_HOSTNAME=1`.
    """
    import importlib.util
    import io
    import socket as socket_mod
    import threading
    import time

    def _jconn(extra: dict[str, Any]) -> dict[str, Any]:
        doc = {
            "conn_log_v": 1,
            "conn_id": "901",
            "inbound": "tun-in",
            "outbound": "region=us",
            "dst_ip": "198.51.100.1",
            "dst_port": 443,
            **extra,
        }
        return {
            "__REALTIME_TIMESTAMP": "1798614000000000",
            "_BOOT_ID": "33333333444445558666777777777777",
            "_SYSTEMD_UNIT": "sing-box-oix.service",
            "SYSLOG_IDENTIFIER": "sing-box-conn",
            "_TRANSPORT": "journal",
            "message": json.dumps(doc),
        }

    # 1. R5-3 & R5-2 structured cgroup sanitization & systemd \x20
    jc = _run_vrl(
        "parse_proxy_structured.vrl",
        [
            _jconn({"cgroup": "0::/user.slice/s\x07x"}),
            _jconn({"cgroup": r"0::/user.slice/Analysis\x20Worker.scope"}),
            _jconn({"cgroup": r"0::/user.slice/Bearer\x20SECRET.scope"}),
            _jconn({"cgroup": "0::/user.slice/Analysis Worker.scope"}),
            _jconn({"cgroup": r"0::/user.slice/foo\x3fbar.scope"}),
        ],
    )
    assert jc[0]["_proxy_kind"] == "structured_conn" and jc[0]["cgroup"] == "/user.slice/s?x" and jc[0]["partial"] is True
    assert jc[1]["_proxy_kind"] == "structured_conn" and jc[1]["cgroup"] == r"/user.slice/Analysis\x20Worker.scope" and jc[1]["partial"] is False
    for k in (2, 3, 4):
        assert jc[k]["_proxy_kind"] == "structured_conn" and jc[k]["partial"] is True and "cgroup" not in jc[k], jc[k]

    fc = _run_vrl(
        "finalize_conn.vrl",
        [
            jc[0],
            jc[1],
            {**jc[1], "cgroup": r"/user.slice/Bearer\x20SECRET.scope"},
            {**jc[1], "cgroup": "/user.slice/Analysis Worker.scope"},
            {**jc[1], "cgroup": r"/user.slice/foo\x3fbar.scope"},
        ],
    )
    assert fc[0]["cgroup"] == "/user.slice/s?x" and fc[0]["partial"] is True
    assert fc[1]["cgroup"] == r"/user.slice/Analysis\x20Worker.scope" and fc[1]["partial"] is False
    for k in (2, 3, 4):
        assert fc[k]["partial"] is True and "cgroup" not in fc[k], fc[k]

    # 2. R5-2 parse_audit.vrl sunit_norm hex escapes & cgroup \x20
    bid = "33333333-4444-4555-8666-777777777777"
    ats = "2026-12-30T07:00:00.123456789Z"
    aud_cases = [
        ("emit", {"schema_v": 1, "stream": "seat", "event_id": "v1:aaaaaaaaaaaaaaaaaaaaaa51", "_time": ats, "boot_id": bid, "session_id": "54ff8877", "event": "start", "pid": 1234, "cwd": "/home/u", "cgroup": r"/user.slice/Analysis\x20Worker.scope"}),
        ("emit", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd51", "_time": ats, "profile": "ucc-amber", "pid": 42, "cwd": "/home/u", "cgroup": r"/user.slice/Analysis\x20Worker.scope", "systemd_unit": r"Analysis\x20Worker.scope", "ancestors": []}),
        ("emit", {"schema_v": 1, "stream": "pick", "event_id": "v1:ffffffffffffffffffffff51", "_time": ats, "boot_id": bid, "picked": "ucc-amber", "picker": "claude", "strategy": "round-robin", "pid": 77, "cwd": "/home/u", "cgroup": r"/user.slice/Analysis\x20Worker.scope", "systemd_unit": r"Analysis\x20Worker.scope", "ancestors": []}),
        ("rejected", {"schema_v": 1, "stream": "seat", "event_id": "v1:aaaaaaaaaaaaaaaaaaaaaa52", "_time": ats, "boot_id": bid, "session_id": "54ff8877", "event": "start", "pid": 1234, "cwd": "/home/u", "cgroup": r"/user.slice/Bearer\x20SECRET.scope"}),
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd52", "_time": ats, "profile": "ucc-amber", "pid": 42, "cwd": "/home/u", "systemd_unit": r"token\x3dSECRET.scope", "ancestors": []}),
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd53", "_time": ats, "profile": "ucc-amber", "pid": 42, "cwd": "/home/u", "systemd_unit": r"https\x3a\x2f\x2fevil.test.service", "ancestors": []}),
        ("rejected", {"schema_v": 1, "stream": "launch", "event_id": "v1:dddddddddddddddddddddd54", "_time": ats, "profile": "ucc-amber", "pid": 42, "cwd": "/home/u", "systemd_unit": r"Bearer\x20SECRET.scope", "ancestors": []}),
        ("rejected", {"schema_v": 1, "stream": "pick", "event_id": "v1:ffffffffffffffffffffff52", "_time": ats, "boot_id": bid, "picked": "ucc-amber", "picker": "claude", "strategy": "round-robin", "pid": 77, "cwd": "/home/u", "systemd_unit": r"token\x3dSECRET.scope", "ancestors": []}),
        ("rejected", {"schema_v": 1, "stream": "pick", "event_id": "v1:ffffffffffffffffffffff53", "_time": ats, "boot_id": bid, "picked": "ucc-amber", "picker": "claude", "strategy": "round-robin", "pid": 77, "cwd": "/home/u", "systemd_unit": r"https\x3a\x2f\x2fevil.test.service", "ancestors": []}),
        ("rejected", {"schema_v": 1, "stream": "pick", "event_id": "v1:ffffffffffffffffffffff54", "_time": ats, "boot_id": bid, "picked": "ucc-amber", "picker": "claude", "strategy": "round-robin", "pid": 77, "cwd": "/home/u", "systemd_unit": "Analysis Worker.scope", "ancestors": []}),
    ]
    aud_out = _run_vrl("parse_audit.vrl", [{"message": json.dumps(d)} for _, d in aud_cases])
    for i, ((exp, _), got) in enumerate(zip(aud_cases, aud_out, strict=True)):
        assert got["_audit_kind"] == exp, f"aud_cases[{i}] expected {exp}, got {got}"

    # 3. R5-4 obs-canary.py 25s budget + daemon-thread DNS + 6+ blackholed addresses + hostname preservation
    spec = importlib.util.spec_from_file_location("obs_canary_r5", HERE / "obs-canary.py")
    assert spec is not None and spec.loader is not None
    canary = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(canary)
    assert canary._MAX_PROBE_BUDGET_SECS == 25.0

    # 3a. Hung DNS lookup bounded by deadline
    gate = threading.Event()
    try:
        monkeypatch.setattr(
            canary.socket,
            "getaddrinfo",
            lambda *a, **kw: (gate.wait(5.0), [])[1],
        )
        t0 = time.monotonic()
        assert canary.dial_target("hung-dns.example.test", 443, timeout=0.15) is False
        assert time.monotonic() - t0 < 1.0
    finally:
        gate.set()

    # 3b. 8 blackholed addresses split single deadline instead of 8 * timeout (> 30s)
    addrs = [(socket_mod.AF_INET, socket_mod.SOCK_STREAM, 0, "", (f"198.51.100.{i + 1}", 443)) for i in range(8)]
    seen_timeouts: list[float] = []

    class _SlowSock:
        def __init__(self, *a: Any, **kw: Any) -> None:
            self._t = 0.0

        def settimeout(self, t: float) -> None:
            self._t = t
            seen_timeouts.append(t)

        def connect(self, sa: Any) -> None:
            time.sleep(min(self._t, 0.03))
            raise TimeoutError("blackholed")

        def close(self) -> None:
            pass

    monkeypatch.setattr(canary, "_resolve_addrinfo", lambda *a, **kw: addrs)
    monkeypatch.setattr(canary.socket, "socket", _SlowSock)
    t1 = time.monotonic()
    assert canary.dial_target("blackhole.example.test", 443, timeout=0.25) is False
    elapsed = time.monotonic() - t1
    assert elapsed < 1.0 and len(seen_timeouts) >= 2 and max(seen_timeouts) <= 0.25, (elapsed, seen_timeouts)

    # 3c. main() clamps OBS_CANARY_TIMEOUT_SECS to _MAX_PROBE_BUDGET_SECS and emits dial_ok=false JSON
    recorded: dict[str, Any] = {}

    def _fake_dial(host: str, port: int, timeout: float = 5.0, **kw: Any) -> bool:
        recorded["timeout"] = timeout
        return False

    monkeypatch.setattr(canary, "dial_target", _fake_dial)
    monkeypatch.setenv("OBS_HOST_FROM_HOSTNAME", "1")
    monkeypatch.setenv("OBS_CLASS", "cos")
    monkeypatch.setenv("OBS_BOOT_ID", bid)
    monkeypatch.setenv("OBS_CANARY_TARGET_HOST", "obs-canary.0xdao.app")
    monkeypatch.setenv("OBS_CANARY_TARGET_PORT", "443")
    monkeypatch.setenv("OBS_CANARY_TIMEOUT_SECS", "120")
    buf = io.StringIO()
    monkeypatch.setattr(canary.sys, "stdout", buf)
    assert canary.main() == 0
    assert recorded["timeout"] <= canary._MAX_PROBE_BUDGET_SECS
    ev = json.loads(buf.getvalue().strip())
    assert ev["stream"] == "canary" and ev["dial_ok"] is False and ev["host"] == canary.resolve_host()

