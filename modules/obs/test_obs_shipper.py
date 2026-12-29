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
            "ignore",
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
    - `connlog_warn` and stdout `conn_log_v` misconfig routed visibly to `rejected` (matching `mk-shipper-config.nix`)
    """
    vrl = HERE / "vector"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    in_file = tmp_path / "in.ndjson"
    out_file = tmp_path / "out.ndjson"
    rej_file = tmp_path / "rej.ndjson"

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
rejected = '._proxy_kind == "rejected" || ._proxy_kind == "connlog_warn"'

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
        import time

        deadline = time.monotonic() + 30.0
        rows: list[dict[str, Any]] = []
        rej_rows: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            if out_file.exists() and rej_file.exists():
                lines = [ln for ln in out_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                rlines = [ln for ln in rej_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if len(lines) >= 9 and len(rlines) >= 2:
                    rows = [json.loads(ln) for ln in lines]
                    rej_rows = [json.loads(ln) for ln in rlines]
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

    # Verify connlog_warn + misconfigured stdout conn_log_v both routed to rejected with per-unit source
    assert len(rej_rows) == 2, f"expected 2 rejected rows, got: {rej_rows}"
    rej_kinds = sorted(r["_proxy_kind"] for r in rej_rows)
    assert rej_kinds == ["connlog_warn", "rejected"], rej_rows
    assert all(r["_metric_source"] == "journald:sing-box-entry" for r in rej_rows), rej_rows
