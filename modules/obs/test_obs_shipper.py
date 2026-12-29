"""Focused tests for osfiles-modules/modules/obs (multi-proxy isolation, RFC 3339 audit oldest, proxy-journal)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent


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


def _run_parse_proxy_vrl(rows: list[dict[str, Any]], *, proxy_source: str = "journald:sing-box-proxy") -> list[dict[str, Any]]:
    vrl_path = HERE / "vector" / "parse_proxy.vrl"
    env = {
        **os.environ,
        "OBS_HOST": "cos-lax-proxy",
        "OBS_CLASS": "cos",
        "OBS_BOOT_ID": "33333333-4444-4555-8666-777777777777",
        "OBS_PROXY_SOURCE": proxy_source,
        "OBS_PROXY_MULTI": "1",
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
    vrl_path = HERE / "vector" / "parse_proxy_structured.vrl"
    env = {
        **os.environ,
        "OBS_HOST": "cos-lax-proxy",
        "OBS_CLASS": "cos",
        "OBS_BOOT_ID": "33333333-4444-4555-8666-777777777777",
        "OBS_PROXY_SOURCE": proxy_source,
        "OBS_PROXY_MULTI": "1",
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


def test_parse_proxy_d6ed7c1e2_oix_catalog_and_structured_r3_a1() -> None:
    """Verify osfiles >=d6ed7c1e2 sync + outbound/oix catalog + R3-A1 structured DNS parity
    while preserving multi-proxy _metric_source and _proxy_unit isolation."""
    boot_hex = "33333333444445558666777777777777"
    base_us = 1798560000000000

    def rec(msg: str, unit: str, offset: int) -> dict[str, Any]:
        return {
            "_BOOT_ID": boot_hex,
            "__REALTIME_TIMESTAMP": str(base_us + offset * 1000),
            "_SYSTEMD_UNIT": unit,
            "message": msg,
        }

    proxy_cases = [
        # 0: sing-box-oix periodic catalog refresh -> expected_drop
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
        # 1: d6ed7c1e2 DNS refreshed AAAA max uint32 -> dns_answer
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
        # 2: d6ed7c1e2 non-LDH / RFC 2317 / DNS-SD / client session closing / ConnectAck transient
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
            "rp_client_session_closing",
            rec(
                "+0000 2026-12-29 11:26:06 INFO redis-pubsub client session 42 closing: deliver=12/4096B read=12/4096B sent=8192B acked=8192B",
                "sing-box-sor-ucc-1.service",
                5,
            ),
            "expected_drop",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "rp_connectack_transient",
            rec(
                "+0000 2026-12-29 11:26:38 ERROR inbound/shadowsocks[ss-in]: redis-pubsub publish ConnectAck: read tcp 192.0.2.1:44444->192.0.2.2:6379: connection reset by peer",
                "sing-box-sor-ucc-1.service",
                6,
            ),
            "expected_drop",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "rp_resolved",
            rec(
                "redis-pubsub: resolved redis.internal.example:6379 \u2192 192.0.2.5:6379",
                "sing-box-sor-ucc-1.service",
                7,
            ),
            "expected_drop",
            "journald:sing-box-sor-ucc-1",
        ),
        # Negative boundaries that MUST reject
        (
            "neg_oix_catalog_keyed",
            rec(
                "INFO[327704] [12345 0ms] outbound/oix[oix]: catalog: 88 nodes in 21 regions (0 new, 0 left)",
                "sing-box-oix.service",
                8,
            ),
            "rejected",
            "journald:sing-box-oix",
        ),
        (
            "neg_oix_catalog_wrong_proto",
            rec(
                "INFO[327704] outbound/direct[oix]: catalog: 88 nodes in 21 regions (0 new, 0 left)",
                "sing-box-oix.service",
                9,
            ),
            "rejected",
            "journald:sing-box-oix",
        ),
        (
            "neg_oix_catalog_u32_overflow",
            rec(
                "INFO[327704] outbound/oix[oix]: catalog: 4294967296 nodes in 21 regions (0 new, 0 left)",
                "sing-box-oix.service",
                10,
            ),
            "rejected",
            "journald:sing-box-oix",
        ),
        (
            "neg_oix_catalog_extra",
            rec(
                "INFO[327704] outbound/oix[oix]: catalog: 88 nodes in 21 regions (0 new, 0 left) extra",
                "sing-box-oix.service",
                11,
            ),
            "rejected",
            "journald:sing-box-oix",
        ),
        (
            "neg_rp_noauth",
            rec(
                "+0000 2026-12-29 11:26:37 ERROR inbound/shadowsocks[ss-in]: redis-pubsub publish ConnectAck: NOAUTH Authentication required.",
                "sing-box-sor-ucc-1.service",
                12,
            ),
            "rejected",
            "journald:sing-box-sor-ucc-1",
        ),
        (
            "neg_dns_ttl_u32_overflow",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: refreshed A api.example.com. 4294967296 IN A 192.0.2.1",
                "sing-box-entry.service",
                13,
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

    # R3-A1 parity on parse_proxy_structured.vrl
    struct_cases = [
        (
            "struct_dns_refreshed_a_ttl0",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: refreshed A api.example.com. 0 IN A 192.0.2.10",
                "sing-box-entry.service",
                20,
            ),
            "dns_answer",
        ),
        (
            "struct_dns_refreshed_aaaa_max_u32",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: refreshed AAAA v6.example.com. 4294967295 IN AAAA 2001:db8::1",
                "sing-box-entry.service",
                21,
            ),
            "dns_answer",
        ),
        (
            "neg_struct_dns_ttl_u32_overflow",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: refreshed A api.example.com. 4294967296 IN A 192.0.2.10",
                "sing-box-entry.service",
                22,
            ),
            "rejected",
        ),
        (
            "neg_struct_dns_ttl_i64_overflow",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: exchanged A api.example.com. 9223372036854775808 IN A 192.0.2.10",
                "sing-box-entry.service",
                23,
            ),
            "rejected",
        ),
        (
            "neg_struct_dns_rr_mismatch",
            rec(
                "+0000 2026-12-29 12:30:14 INFO [305891536 2ms] dns: refreshed AAAA api.example.com. 60 IN A 192.0.2.10",
                "sing-box-entry.service",
                24,
            ),
            "rejected",
        ),
    ]
    sout = _run_parse_proxy_structured_vrl(
        [c[1] for c in struct_cases], proxy_source="journald:sing-box-proxy"
    )
    assert len(sout) == len(struct_cases)
    for (name, _, exp_kind), got in zip(struct_cases, sout):
        assert got["_proxy_kind"] == exp_kind, f"{name}: expected {exp_kind}, got {got}"
    assert sout[0]["_dns_ttl"] == 60 and sout[0]["_proxy_unit"] == "sing-box-entry", sout[0]
    assert sout[1]["_dns_ttl"] == 3600 and sout[1]["_proxy_unit"] == "sing-box-entry", sout[1]
