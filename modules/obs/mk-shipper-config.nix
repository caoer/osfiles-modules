# modules/obs/mk-shipper-config.nix — Vector shipper config builder.
#
# Renders Vector TOML, build-time `vector validate --no-environment`, and
# launcher (`vectorLaunch`, which reads startup journal cursor timestamps into
# `OBS_JOURNAL_STARTS` before `exec` with no state file written on disk).
# Consolidates all default-journal system streams (auth, kfw, guest, suppressed,
# canary) into a single `journald_system` source routed by kernel-trusted
# journald metadata (`_TRANSPORT`, `_SYSTEMD_UNIT`, `_UID`, `_PID`, `_EXE`).
{
  lib,
  pkgs,
  cfg,
  auditMountPaths ? [ ],
  sudoPkg ? pkgs.sudo,
  tokenEnvScript ? "",
  extraRuntimePath ? [
    pkgs.systemd
    pkgs.coreutils
    pkgs.chrony
  ],
  localhost ? "127.0.0.1",
}:
let
  vrlDir = ./vector;
  readVrl = name: builtins.readFile (vrlDir + "/${name}");

  obsHbEmit = pkgs.writeScriptBin "obs-hb-emit" ''
    #!${pkgs.python3}/bin/python3
    ${builtins.readFile ./obs-hb-emit.py}
  '';

  obsCanary = pkgs.writeScriptBin "obs-canary" ''
    #!${pkgs.python3}/bin/python3
    ${builtins.readFile ./obs-canary.py}
  '';

  effectiveAuditPaths = auditMountPaths;
  hasAudit = effectiveAuditPaths != [ ];
  hostFromHostname = cfg.hostFromHostname or false;
  storeUrlFromEnv = cfg.storeUrlFromEnv or false;
  retentionPeriodSec = cfg.retentionPeriodSec or 47520000;
  normUnit = u: if lib.hasSuffix ".service" u then u else "${u}.service";
  rawProxyUnits =
    lib.optional (cfg.proxyUnit != null) (normUnit cfg.proxyUnit)
    ++ map normUnit (cfg.extraProxyUnits or [ ]);
  allProxyUnits = lib.unique rawProxyUnits;
  hasProxy = cfg.enableProxy && allProxyUnits != [ ];
  effectiveProxyUnits = lib.optionals hasProxy allProxyUnits;
  multiProxy = hasProxy && builtins.length effectiveProxyUnits > 1;
  hasProxyNs = hasProxy && cfg.proxyJournalNamespace != null;
  canaryEnabled = hasProxy && cfg.canary.enable;
  hasDefaultJournal =
    cfg.enableAuth
    || cfg.enableKfw
    || cfg.enableGuest
    || cfg.enableJournaldSuppressed
    || canaryEnabled
    || (hasProxy && !hasProxyNs);

  connLogIdent = cfg.proxyConnLogIdentifier or cfg.connLogIdent or "sing-box-conn";
  validConnLogIdent = builtins.match "[a-zA-Z0-9._-]+" connLogIdent != null;
  hasStructuredProxy = hasProxy && cfg.proxyStructured;
  proxySourceLabels = lib.unique (
    map (u: "journald:${lib.removeSuffix ".service" u}") effectiveProxyUnits
  );
  reservedProxySources = [
    "journald:auth"
    "journald:kfw"
    "journald:guest"
    "journald:canary"
  ];
  collidingProxySources = builtins.filter (s: builtins.elem s reservedProxySources) proxySourceLabels;

  assertions = [
    {
      assertion = validConnLogIdent;
      message = "osf.obs.shipper.proxyConnLogIdentifier must match [a-zA-Z0-9._-]+ (got: '${connLogIdent}').";
    }
    {
      assertion = collidingProxySources == [ ];
      message = "osf.obs.shipper proxy unit source label(s) collide with reserved non-proxy sources (${lib.concatStringsSep ", " collidingProxySources}).";
    }
    {
      assertion = (cfg.proxyMessageRegex or null) == null || !(lib.hasInfix "'" cfg.proxyMessageRegex);
      message = "osf.obs.shipper.proxyMessageRegex must not contain single quotes (embedded in VRL r'...' literal).";
    }
    {
      assertion =
        builtins.isInt retentionPeriodSec
        && retentionPeriodSec >= 86400
        && retentionPeriodSec <= 3216758399;
      message = "osf.obs.shipper.retentionPeriodSec must be an integer in [86400, 3216758399] (got: ${toString retentionPeriodSec}).";
    }
  ];

  proxyUnitStr = if hasProxy then builtins.head effectiveProxyUnits else "";
  rawProxyUnitExpr = lib.concatMapStringsSep " || " (
    u: "._SYSTEMD_UNIT == ${builtins.toJSON u}"
  ) effectiveProxyUnits;
  structuredTextSignalRe = ''^(?:(?:[-+]\d{4}\s+)?\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+)?(?:(?:TRACE|DEBUG|INFO|WARN|ERROR|FATAL|PANIC)(?:\[\d+\])?\s+(?:(?:\[[^\]]*\]\s+)?(?:conn-log:|dns:\s|router:\s+found\s+process\s+path:)|\[[^\]]*\]\s+(?:inbound/|outbound/|endpoint/|connection:\s))|(?:ERROR|FATAL|PANIC)(?:\[\d+\])?\s+(?:\[[^\]]*\]\s+)?(?:(?:outbound|endpoint)/(?:oix|urltest|selector)(?:\[|:|\s|$)|(?:router|connection):\s+outbound\s+not\s+found(?::|\s|$)|connection:\s+(?:open\s+(?:packet\s+)?connection\s+to(?:\s|$)|listen\s+packet\s+connection(?:\s|$))))'';
  proxyUnitExpr =
    if cfg.proxyStructured then
      if (cfg.proxyMessageRegex or null) != null then
        ''(${rawProxyUnitExpr}) && ((.SYSLOG_IDENTIFIER == ${builtins.toJSON connLogIdent}) || { raw_m = strip_whitespace(string(.message) ?? ""); if starts_with(raw_m, "{") { true } else { norm_m = if match(raw_m, r'\x1b') { strip_whitespace(strip_ansi_escape_codes(raw_m)) } else { raw_m }; match(norm_m, r'${structuredTextSignalRe}') || match(norm_m, r'${cfg.proxyMessageRegex}') } })''
      else
        rawProxyUnitExpr
    else if (cfg.proxyMessageRegex or null) != null then
      ''(${rawProxyUnitExpr}) && .SYSLOG_IDENTIFIER != ${builtins.toJSON connLogIdent} && match(strip_whitespace(strip_ansi_escape_codes(string(.message) ?? "")), r'${cfg.proxyMessageRegex}')''
    else
      ''(${rawProxyUnitExpr}) && .SYSLOG_IDENTIFIER != ${builtins.toJSON connLogIdent}'';
  proxyNsStr = if hasProxyNs then cfg.proxyJournalNamespace else "";
  proxySourceLabel = if hasProxy then "journald:${lib.removeSuffix ".service" proxyUnitStr}" else "";
  proxySourcesCsv = lib.concatStringsSep "," proxySourceLabels;
  structuredProxySourcesCsv = if hasStructuredProxy then proxySourcesCsv else "";

  # One unfiltered source per journal (R3-2): checkpoints always advance on
  # unfiltered entries so quiet filtered units never trigger false journal_gaps.
  journalProbes =
    lib.optional hasDefaultJournal {
      journal = "system";
      checkpoint_dir = "journald_system";
      namespace = "";
    }
    ++ lib.optional hasProxyNs {
      journal = "ns:${proxyNsStr}";
      checkpoint_dir = "journald_proxy";
      namespace = proxyNsStr;
    };

  journalProbesJson = builtins.toJSON journalProbes;
  hbPath = lib.makeBinPath extraRuntimePath;

  hbEnv = {
    PATH = hbPath;
    OBS_HOST = if hostFromHostname then "" else cfg.host;
    OBS_HOST_FROM_HOSTNAME = if hostFromHostname then "1" else "0";
    OBS_CLASS = cfg.class;
    OBS_HB_INTERVAL_SECS = toString cfg.heartbeatIntervalSecs;
    OBS_METRICS_URL = "http://${localhost}:${toString cfg.metricsPort}/metrics";
    OBS_JOURNAL_PROBES = journalProbesJson;
    OBS_DATA_DIR = cfg.dataDir;
    OBS_BUFFER_MAX_BYTES = toString cfg.bufferMaxBytes;
    OBS_PROXY_ENABLED = if hasProxy then "1" else "0";
    OBS_PROXY_STRUCTURED = if hasStructuredProxy then "1" else "0";
    OBS_PROXY_UNIT = proxyUnitStr;
    OBS_PROXY_NAMESPACE = proxyNsStr;
    OBS_PROXY_SOURCE = proxySourceLabel;
    OBS_PROXY_SOURCES = proxySourcesCsv;
    OBS_STRUCTURED_SOURCES = structuredProxySourcesCsv;
    OBS_PROXY_MULTI = if multiProxy then "1" else "0";
    OBS_AUDIT_FILE = lib.optionalString hasAudit (builtins.head effectiveAuditPaths);
    OBS_AUDIT_FILES = lib.concatStringsSep ":" effectiveAuditPaths;
    OBS_ENABLE_AUTH = if cfg.enableAuth then "1" else "0";
    OBS_ENABLE_KFW = if cfg.enableKfw then "1" else "0";
    OBS_ENABLE_GUEST = if cfg.enableGuest then "1" else "0";
    OBS_CANARY_EXPECTED = if canaryEnabled then "1" else "0";
  };

  sources = {
    internal_metrics = {
      type = "internal_metrics";
      scrape_interval_secs = 10;
    };

    hb_exec = {
      type = "exec";
      mode = "scheduled";
      scheduled.exec_interval_secs = cfg.heartbeatIntervalSecs;
      include_stderr = false;
      command = [ "${obsHbEmit}/bin/obs-hb-emit" ];
      environment = hbEnv;
    };
  }
  // lib.optionalAttrs hasProxyNs {
    journald_proxy = {
      type = "journald";
      current_boot_only = cfg.currentBootOnly;
      since_now = cfg.sinceNow;
      journal_namespace = cfg.proxyJournalNamespace;
      batch_size = 64;
    };
  }
  // lib.optionalAttrs hasDefaultJournal {
    journald_system = {
      type = "journald";
      current_boot_only = cfg.currentBootOnly;
      since_now = cfg.sinceNow;
      exclude_units = [ "vector.service" ];
      batch_size = 64;
    };
  }
  // lib.optionalAttrs hasAudit {
    file_audit = {
      type = "file";
      include = lib.concatMap (p: [
        p
        "${p}.1"
        "${p}.2"
        "${p}.3"
        "${p}.4"
      ]) effectiveAuditPaths;
      read_from = "beginning";
      fingerprint.strategy = "device_and_inode";
      rotate_wait_secs = 5;
      glob_minimum_cooldown_ms = 500;
      max_line_bytes = 8192;
    };
  };

  # Kernel-trusted journald routing conditions (prevents unprivileged `logger -t`
  # spoofing and avoids Vector journald include_matches OR-semantics).
  systemRoutes =
    lib.optionalAttrs cfg.enableKfw {
      kfw = ''._TRANSPORT == "kernel"'';
    }
    // lib.optionalAttrs cfg.enableGuest {
      guest = ''._SYSTEMD_UNIT == "init.scope" && ._UID == "0" && (._PID == "1" || ._COMM == "systemd") && .SYSLOG_IDENTIFIER == "systemd"'';
    }
    // lib.optionalAttrs cfg.enableAuth {
      auth = ''(._UID == "0" && (.SYSLOG_IDENTIFIER == "sshd" || .SYSLOG_IDENTIFIER == "sshd-session")) || .SYSLOG_IDENTIFIER == "sudo"'';
    }
    // lib.optionalAttrs cfg.enableJournaldSuppressed {
      suppressed = ''(.SYSLOG_IDENTIFIER == "systemd-journald" || .SYSLOG_IDENTIFIER == "systemd-journal") && ._SYSTEMD_UNIT == "systemd-journald.service" && ._UID == "0"'';
    }
    // lib.optionalAttrs canaryEnabled {
      canary = ''.SYSLOG_IDENTIFIER == "obs-canary" && ._SYSTEMD_UNIT == "obs-canary.service"'';
    }
    // lib.optionalAttrs (hasProxy && !hasProxyNs) {
      proxy = proxyUnitExpr;
    };

  proxyNsRoutes = {
    proxy = proxyUnitExpr;
  }
  // lib.optionalAttrs cfg.enableJournaldSuppressed {
    suppressed = ''._UID == "0" && (.SYSLOG_IDENTIFIER == "systemd-journald" || .SYSLOG_IDENTIFIER == "systemd-journal") && (._SYSTEMD_UNIT == ${builtins.toJSON "systemd-journald@${proxyNsStr}.service"} || ._SYSTEMD_UNIT == "systemd-journald.service")'';
  };

  parsedMetricInputs =
    lib.optional hasProxy "proxy_route.parsed"
    ++ lib.optional cfg.enableAuth "auth_route.parsed"
    ++ lib.optional cfg.enableKfw "kfw_route.parsed"
    ++ lib.optional cfg.enableGuest "guest_route.parsed"
    ++ lib.optional hasAudit "audit_route.parsed";

  droppedExpectedMetricInputs =
    lib.optional hasProxy "proxy_route.dropped_expected"
    ++ lib.optional cfg.enableAuth "auth_route.dropped_expected"
    ++ lib.optional cfg.enableKfw "kfw_route.dropped_expected"
    ++ lib.optional cfg.enableGuest "guest_route.dropped_expected";

  rejectedMetricInputs = [
    "outbound_guard.rejected"
    "hb_route.rejected"
  ]
  ++ lib.optional hasProxy "proxy_route.rejected"
  ++ lib.optional hasProxy "conn_route.rejected"
  ++ lib.optional cfg.enableAuth "auth_route.rejected"
  ++ lib.optional cfg.enableKfw "kfw_route.rejected"
  ++ lib.optional cfg.enableGuest "guest_route.rejected"
  ++ lib.optional hasAudit "audit_route.rejected"
  ++ lib.optional canaryEnabled "canary_route.rejected";

  outboundInputs = [
    "hb_route.emit"
  ]
  ++ lib.optional hasProxy "conn_route.emit"
  ++ lib.optional cfg.enableAuth "auth_route.emit"
  ++ lib.optional cfg.enableKfw "kfw_route.emit"
  ++ lib.optional cfg.enableGuest "guest_route.emit"
  ++ lib.optional hasAudit "audit_route.emit"
  ++ lib.optional canaryEnabled "canary_route.emit";

  connFinalizeInputs = if cfg.proxyStructured then [ "proxy_dns_cache" ] else [ "proxy_reduce" ];

  transforms = {
    # Keep only the internal metric families obs-hb-emit reads so
    # flush_period_secs = 0 does not accumulate thousands of unused series.
    prom_internal_filter = {
      type = "filter";
      inputs = [ "internal_metrics" ];
      condition = ''includes(["buffer_byte_size", "buffer_size_bytes", "buffer_max_byte_size", "buffer_max_size_bytes", "buffer_size_events", "buffer_events", "component_sent_events_total", "component_received_events_total", "component_discarded_events_total", "component_errors_total", "buffer_discarded_events_total", "buffer_corrupted_events_total"], .name)'';
    };

    hb_parse = {
      type = "remap";
      inputs = [ "hb_exec" ];
      source = readVrl "parse_hb.vrl";
    };

    hb_route = {
      type = "route";
      inputs = [ "hb_parse" ];
      route = {
        emit = ''._hb_kind == "emit"'';
        rejected = ''._hb_kind != "emit"'';
      };
    };

    # Outbound schema/size validation pass on every outbound event.
    mask_out = {
      type = "remap";
      inputs = outboundInputs;
      source = readVrl "mask.vrl";
    };

    # Isolate any event that fails outbound size or stream-allowlist checks
    # before ship_seq and sinks.store so rejected events never consume a
    # ship_seq and never poison a batch with HTTP 400/413.
    outbound_guard = {
      type = "route";
      inputs = [ "mask_out" ];
      route = {
        ok = "!exists(._outbound_reject_reason)";
        rejected = "exists(._outbound_reject_reason)";
      };
    };

    # Per-run monotonic sequence tagger (contract § 3, § 4.13, § 6.1).
    # Constant memory O(#streams); upstream of sinks.store so HTTP retries
    # preserve identical (ship_run, ship_seq, event_id).
    ship_seq = {
      type = "lua";
      version = "2";
      inputs = [ "outbound_guard.ok" ];
      hooks.process = "process";
      source = readVrl "ship_seq.lua";
    };

    post_seq_arrays = {
      type = "remap";
      inputs = [ "ship_seq" ];
      source = readVrl "post_seq_arrays.vrl";
    };

    m_input_rejected = {
      type = "log_to_metric";
      inputs = rejectedMetricInputs;
      metrics = [
        {
          type = "counter";
          field = "_metric_source";
          name = "obs_input_rejected_total";
          tags.source = "{{ _metric_source }}";
        }
      ];
    };
  }
  // lib.optionalAttrs hasDefaultJournal {
    system_route = {
      type = "route";
      inputs = [ "journald_system" ];
      route = systemRoutes;
    };
  }
  // lib.optionalAttrs hasProxyNs {
    proxy_ns_route = {
      type = "route";
      inputs = [ "journald_proxy" ];
      route = proxyNsRoutes;
    };
  }
  // lib.optionalAttrs (parsedMetricInputs != [ ]) {
    m_input_parsed = {
      type = "log_to_metric";
      inputs = parsedMetricInputs;
      metrics = [
        {
          type = "counter";
          field = "_metric_source";
          name = "obs_input_parsed_total";
          tags.source = "{{ _metric_source }}";
        }
      ];
    };
  }
  // lib.optionalAttrs (droppedExpectedMetricInputs != [ ]) {
    m_input_dropped_expected = {
      type = "log_to_metric";
      inputs = droppedExpectedMetricInputs;
      metrics = [
        {
          type = "counter";
          field = "_metric_source";
          name = "obs_input_dropped_expected_total";
          tags.source = "{{ _metric_source }}";
        }
      ];
    };
  }
  // lib.optionalAttrs hasProxy {
    proxy_parse = {
      type = "remap";
      inputs = [ (if hasProxyNs then "proxy_ns_route.proxy" else "system_route.proxy") ];
      source = readVrl (if cfg.proxyStructured then "parse_proxy_structured.vrl" else "parse_proxy.vrl");
    };

    proxy_route = {
      type = "route";
      inputs = [ "proxy_parse" ];
      route =
        if cfg.proxyStructured then
          {
            to_dns_cache = ''._proxy_kind == "structured_conn" || ._proxy_kind == "dns_answer"'';
            parsed = ''._proxy_kind == "structured_conn" || ._proxy_kind == "dns_answer"'';
            dropped_expected = ''._proxy_kind == "dns_answer"'';
            rejected = ''._proxy_kind == "rejected"'';
            connlog_drop = ''._proxy_kind == "connlog_warn" && (int(.connlog_dropped_delta) ?? 0) > 0'';
            connlog_err = ''._proxy_kind == "connlog_warn" && (int(.connlog_write_error) ?? 0) > 0'';
            dial_err_corr = ''._proxy_kind == "text_open" || ._proxy_kind == "structured_conn" || ._proxy_kind == "text_dial_error" || (._proxy_kind == "rejected" && ._corr_dial_err == true)'';
          }
        else
          {
            to_dns_cache = ''._proxy_kind == "conn_line" || ._proxy_kind == "dns_answer"'';
            parsed = ''._proxy_kind == "conn_line" || ._proxy_kind == "dns_answer" || ._proxy_kind == "expected_drop"'';
            dropped_expected = ''._proxy_kind == "dns_answer" || ._proxy_kind == "expected_drop"'';
            rejected = ''._proxy_kind == "rejected"'';
          };
    };

    proxy_dns_cache = {
      type = "lua";
      version = "2";
      inputs = [ "proxy_route.to_dns_cache" ];
      hooks.process = "process";
      source = readVrl "dns_cache.lua";
    };

    conn_finalize = {
      type = "remap";
      inputs = connFinalizeInputs;
      source = readVrl "finalize_conn.vrl";
    };

    conn_route = {
      type = "route";
      inputs = [ "conn_finalize" ];
      route = {
        emit = "._drop_event != true && ._conn_rejected != true";
        rejected = "._conn_rejected == true";
      };
    };
  }
  // lib.optionalAttrs hasStructuredProxy {
    m_connlog_dropped = {
      type = "log_to_metric";
      inputs = [ "proxy_route.connlog_drop" ];
      metrics = [
        {
          type = "counter";
          field = "connlog_dropped_delta";
          increment_by_value = true;
          name = "obs_connlog_dropped_total";
        }
      ];
    };

    m_connlog_errors = {
      type = "log_to_metric";
      inputs = [ "proxy_route.connlog_err" ];
      metrics = [
        {
          type = "counter";
          field = "connlog_write_error";
          increment_by_value = true;
          name = "obs_connlog_errors_total";
        }
      ];
    };

    proxy_dial_err_corr = {
      type = "lua";
      version = "2";
      inputs = [ "proxy_route.dial_err_corr" ];
      hooks.process = "process";
      source = readVrl "dial_err_corr.lua";
    };

    proxy_dial_err_corr_route = {
      type = "route";
      inputs = [ "proxy_dial_err_corr" ];
      route = {
        text_open = ''._corr_emit == "text_open"'';
        native_open = ''._corr_emit == "native_open"'';
        text_dial_error = ''._corr_emit == "text_dial_error"'';
      };
    };

    m_structured_text_opens = {
      type = "log_to_metric";
      inputs = [ "proxy_dial_err_corr_route.text_open" ];
      metrics = [
        {
          type = "counter";
          field = "_metric_source";
          name = "obs_structured_text_opens_total";
          tags.source = "{{ _metric_source }}";
        }
      ];
    };

    m_structured_text_dial_errors = {
      type = "log_to_metric";
      inputs = [ "proxy_dial_err_corr_route.text_dial_error" ];
      metrics = [
        {
          type = "counter";
          field = "_metric_source";
          name = "obs_structured_text_dial_errors_total";
          tags.source = "{{ _metric_source }}";
        }
      ];
    };

    m_structured_native_opens = {
      type = "log_to_metric";
      inputs = [ "proxy_dial_err_corr_route.native_open" ];
      metrics = [
        {
          type = "counter";
          field = "_metric_source";
          name = "obs_structured_native_opens_total";
          tags.source = "{{ _metric_source }}";
        }
      ];
    };
  }
  // lib.optionalAttrs (hasProxy && !cfg.proxyStructured) {
    proxy_reduce = {
      type = "reduce";
      inputs = [ "proxy_dns_cache" ];
      group_by = [
        "host"
        "boot_id"
        "_proxy_unit"
        "_inv_id"
        "conn_id"
        "_open_ts_us"
        "_corr_gen"
      ];
      expire_after_ms = cfg.reduceExpireMs;
      flush_period_ms = 250;
      max_events = 8;
      ends_when = "._is_out == true";
      merge_strategies = {
        # In Vector reduce, "discard" keeps the first line's value.
        _time = "discard";
        _ts_s = "discard";
        _proxy_unit = "discard";
        inbound = "discard";
        inbound_user = "discard";
        src_ip = "discard";
        src_port = "discard";
        dst_ip = "discard";
        _dst_ip_canon = "discard";
        dst_port = "discard";
        dst_name = "discard";
        dst_name_source = "discard";
        _dst_name_port = "discard";
        _dns_dst_name = "discard";
        _dns_lookup_ip = "discard";
        process_path = "retain";
        os_user = "retain";
        _standalone_os_user = "retain";
        profile = "retain";
        outbound = "retain";
        _has_in = "retain";
        _has_in_from = "retain";
        _has_in_to = "retain";
        _has_packet_open = "retain";
        _has_out = "retain";
        _is_packet_out = "retain";
        _has_proc = "retain";
        _is_out = "retain";
        partial = "retain";
        _metric_source = "discard";
        _corr_gen = "discard";
      };
    };
  }
  // lib.optionalAttrs cfg.enableAuth {
    auth_parse = {
      type = "remap";
      inputs = [ "system_route.auth" ];
      source = readVrl "parse_auth.vrl";
    };

    auth_route = {
      type = "route";
      inputs = [ "auth_parse" ];
      route = {
        emit = ''._auth_kind == "emit"'';
        parsed = ''._auth_kind == "emit" || ._auth_kind == "expected_drop"'';
        dropped_expected = ''._auth_kind == "expected_drop"'';
        rejected = ''._auth_kind == "rejected"'';
      };
    };
  }
  // lib.optionalAttrs cfg.enableKfw {
    kfw_parse = {
      type = "remap";
      inputs = [ "system_route.kfw" ];
      source = readVrl "parse_kfw.vrl";
    };

    kfw_route = {
      type = "route";
      inputs = [ "kfw_parse" ];
      route = {
        emit = ''._kfw_kind == "emit"'';
        parsed = ''._kfw_kind == "emit" || ._kfw_kind == "expected_drop"'';
        dropped_expected = ''._kfw_kind == "expected_drop"'';
        rejected = ''._kfw_kind == "rejected"'';
      };
    };
  }
  // lib.optionalAttrs cfg.enableGuest {
    guest_parse = {
      type = "remap";
      inputs = [ "system_route.guest" ];
      source = readVrl "parse_guest.vrl";
    };

    guest_route = {
      type = "route";
      inputs = [ "guest_parse" ];
      route = {
        emit = ''._guest_kind == "emit"'';
        parsed = ''._guest_kind == "emit" || ._guest_kind == "expected_drop"'';
        dropped_expected = ''._guest_kind == "expected_drop"'';
        rejected = ''._guest_kind == "rejected"'';
      };
    };
  }
  // lib.optionalAttrs hasAudit {
    audit_parse = {
      type = "remap";
      inputs = [ "file_audit" ];
      source = readVrl "parse_audit.vrl";
    };

    audit_route = {
      type = "route";
      inputs = [ "audit_parse" ];
      route = {
        emit = ''._audit_kind == "emit"'';
        parsed = ''._audit_kind == "emit"'';
        rejected = ''._audit_kind == "rejected"'';
      };
    };
  }
  // lib.optionalAttrs cfg.enableJournaldSuppressed {
    suppressed_parse = {
      type = "remap";
      inputs = [
        "system_route.suppressed"
      ]
      ++ lib.optional hasProxyNs "proxy_ns_route.suppressed";
      source = readVrl "parse_journald_suppressed.vrl";
    };

    suppressed_keep = {
      type = "filter";
      inputs = [ "suppressed_parse" ];
      condition = "._suppressed_hit == true";
    };

    m_journald_suppressed = {
      type = "log_to_metric";
      inputs = [ "suppressed_keep" ];
      metrics = [
        {
          type = "counter";
          field = "suppressed_count";
          increment_by_value = true;
          name = "obs_journald_suppressed_total";
        }
      ];
    };
  }
  // lib.optionalAttrs canaryEnabled {
    canary_parse = {
      type = "remap";
      inputs = [ "system_route.canary" ];
      source = readVrl "parse_canary.vrl";
    };

    canary_route = {
      type = "route";
      inputs = [ "canary_parse" ];
      route = {
        emit = ''._canary_kind == "emit"'';
        rejected = ''._canary_kind != "emit"'';
      };
    };
  };

  promInputs = [
    "prom_internal_filter"
    "m_input_rejected"
  ]
  ++ lib.optional (parsedMetricInputs != [ ]) "m_input_parsed"
  ++ lib.optional (droppedExpectedMetricInputs != [ ]) "m_input_dropped_expected"
  ++ lib.optional cfg.enableJournaldSuppressed "m_journald_suppressed"
  ++ lib.optional hasStructuredProxy "m_connlog_dropped"
  ++ lib.optional hasStructuredProxy "m_connlog_errors"
  ++ lib.optional hasStructuredProxy "m_structured_text_opens"
  ++ lib.optional hasStructuredProxy "m_structured_text_dial_errors"
  ++ lib.optional hasStructuredProxy "m_structured_native_opens";

  storeSink = {
    type = "http";
    inputs = [ "post_seq_arrays" ];
    uri = if storeUrlFromEnv then "\${OBS_STORE_URL}" else cfg.storeUrl;
    inherit (cfg) compression;
    encoding.codec = "json";
    framing.method = "newline_delimited";
    acknowledgements.enabled = true;
    batch = {
      max_bytes = cfg.batchMaxBytes;
      timeout_secs = cfg.batchTimeoutSecs;
    };
    buffer = {
      type = "disk";
      max_size = cfg.bufferMaxBytes;
      when_full = "block";
    };
    request = {
      # Strict sequential HTTP delivery so ship_seq order holds at the store.
      concurrency = 1;
      timeout_secs = cfg.storeTimeoutSecs or 45;
      retry_initial_backoff_secs = 1;
      retry_max_duration_secs = 60;
    };
  }
  // lib.optionalAttrs (cfg.tokenFile != null) {
    auth = {
      strategy = "bearer";
      token = "\${OBS_STORE_TOKEN}";
    };
  }
  // lib.optionalAttrs (cfg.tlsCaFile != null) {
    tls.ca_file = toString cfg.tlsCaFile;
  };

  # Vector >= 0.58 accepts flush_period_secs = 0 to disable set expiry;
  # Vector 0.57 rejects 0 ("Flush period for sets must be greater or equal to 1 secs").
  # Fail closed to a 365-day ceiling when package.version is absent (e.g. wrapper derivations)
  # so Vector 0.57 never fails startup and idle counters do not reset after 24h.
  promFlushPeriodSecs =
    if lib.versionAtLeast ((cfg.package or pkgs.vector).version or "0.0.0") "0.58.0" then 0 else 31536000;

  vectorSettings = {
    data_dir = cfg.dataDir;
    inherit sources;
    inherit transforms;
    sinks = {
      prom = {
        type = "prometheus_exporter";
        inputs = promInputs;
        address = "${localhost}:${toString cfg.metricsPort}";
        flush_period_secs = promFlushPeriodSecs;
        suppress_timestamp = true;
      };
      store = storeSink;
    };
  };

  checkedVectorSettings = lib.foldl' (
    acc: a:
    assert lib.assertMsg a.assertion a.message;
    acc
  ) vectorSettings assertions;

  tomlFormat = pkgs.formats.toml { };
  rawVectorConfig = tomlFormat.generate "obs-shipper-vector.toml" checkedVectorSettings;

  # Validate TOML and every VRL/Lua transform at build time using dummy env vars
  # and a writable temporary data_dir inside the Nix sandbox.
  validatedVectorConfig =
    pkgs.runCommand "validate-obs-shipper-vector-conf"
      {
        nativeBuildInputs = [ cfg.package ];
      }
      ''
        tmp_data=$(mktemp -d)
        tmp_conf=$(mktemp --suffix=.toml)
        sed "s|^data_dir = .*|data_dir = \"$tmp_data\"|" "${rawVectorConfig}" > "$tmp_conf"
        OBS_HOST=${lib.escapeShellArg cfg.host} \
        OBS_CLASS=${lib.escapeShellArg cfg.class} \
        OBS_BOOT_ID="00000000-0000-4000-8000-000000000000" \
        OBS_PROXY_SOURCE=${lib.escapeShellArg proxySourceLabel} \
        OBS_PROXY_MULTI=${if multiProxy then "1" else "0"} \
        OBS_CONN_LOG_IDENT=${lib.escapeShellArg connLogIdent} \
        OBS_RETENTION_PERIOD_SEC=${toString retentionPeriodSec} \
        OBS_STORE_TOKEN="validate-dummy-token" \
        OBS_STORE_URL=${lib.escapeShellArg cfg.storeUrl} \
        VECTOR_DANGEROUSLY_ALLOW_ENV_VAR_INTERPOLATION="true" \
          vector validate --no-environment "$tmp_conf"
        ln -s "${rawVectorConfig}" "$out"
      '';

  vectorLaunch = pkgs.writeShellScript "obs-shipper-vector-start" ''
    set -euo pipefail
    export OBS_HOST=${
      if hostFromHostname then
        ''"$(tr -d '\r\n' < /proc/sys/kernel/hostname)"''
      else
        lib.escapeShellArg cfg.host
    }
    export OBS_CLASS=${lib.escapeShellArg cfg.class}
    export OBS_BOOT_ID="$(cat /proc/sys/kernel/random/boot_id)"
    export OBS_PROXY_SOURCE=${lib.escapeShellArg proxySourceLabel}
    export OBS_PROXY_MULTI=${if multiProxy then "1" else "0"}
    export OBS_CONN_LOG_IDENT=${lib.escapeShellArg connLogIdent}
    export OBS_RETENTION_PERIOD_SEC=${toString retentionPeriodSec}
    export OBS_SUDO_EXE=${lib.escapeShellArg "${sudoPkg}/bin/sudo"}
    export OBS_JOURNAL_STARTS="$(OBS_DATA_DIR=${lib.escapeShellArg cfg.dataDir} OBS_JOURNAL_PROBES=${lib.escapeShellArg journalProbesJson} ${obsHbEmit}/bin/obs-hb-emit --read-starts)"
    export VECTOR_DANGEROUSLY_ALLOW_ENV_VAR_INTERPOLATION="true"
    ${lib.optionalString storeUrlFromEnv ''export OBS_STORE_URL="''${OBS_STORE_URL:-${cfg.storeUrl}}"''}
    ${tokenEnvScript}
    exec ${lib.getExe cfg.package} \
      --threads ${toString cfg.threads} \
      --config ${validatedVectorConfig} \
      --graceful-shutdown-limit-secs ${toString cfg.gracefulShutdownLimitSecs}
  '';
in
{
  inherit
    assertions
    hasProxy
    obsCanary
    rawVectorConfig
    validatedVectorConfig
    vectorLaunch
    ;
  vectorSettings = checkedVectorSettings;
}
