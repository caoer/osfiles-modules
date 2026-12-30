# modules/obs/shipper.nix — Fleet observability log shipper.
#
# Turns a NixOS host's journals (one consolidated default-journal source routed
# by kernel-trusted metadata for sshd/sudo `auth`, hypervisor kernel firewall
# `kfw`, hypervisor systemd guest lifecycle `guest`, journald suppression
# notices, and optional hourly `canary`, plus one or more proxy units with an
# optional existing journal namespace), optional audit files (`audit.jsonl`),
# and 60s heartbeat into schema_v = 1 NDJSON events shipped over HTTP/HTTPS+zstd
# to obs-fleet-door with a bounded disk buffer (`when_full = "block"`,
# end-to-end acknowledgements on).
#
# Defines `systemd.services.vector` directly (without `services.vector`, which
# mutates `environment.systemPackages` and triggers unrelated `dbus-broker` /
# `polkit` reloads). Never modifies, reloads, or restarts any proxy unit or
# journal namespace.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.osf.obs.shipper;

  allAuditFiles = lib.optional (cfg.auditFile != null) cfg.auditFile ++ cfg.auditFiles;
  hasAudit = allAuditFiles != [ ];
  singleLegacyAudit = cfg.auditFile != null && cfg.auditFiles == [ ];
  # Bind-mounted read-only into Vector's mount namespace so DynamicUser=true can
  # read 0640 audit.jsonl even when /home/<user> is mode 0700 (as on desks).
  auditMounts =
    if !hasAudit then
      [ ]
    else if singleLegacyAudit then
      [
        {
          dir = builtins.dirOf cfg.auditFile;
          mountDir = "/run/obs-audit";
          mountPath = "/run/obs-audit/${builtins.baseNameOf cfg.auditFile}";
        }
      ]
    else
      lib.imap0 (idx: p: {
        dir = builtins.dirOf p;
        mountDir = "/run/obs-audit/${toString idx}";
        mountPath = "/run/obs-audit/${toString idx}/${builtins.baseNameOf p}";
      }) allAuditFiles;
  auditMountPaths = map (m: m.mountPath) auditMounts;
  auditBindPaths = map (m: "-${m.dir}:${m.mountDir}") auditMounts;

  suppGroups = [
    "systemd-journal"
  ]
  ++ lib.optional (hasAudit && cfg.auditGroup != null) cfg.auditGroup;

  built = import ./mk-shipper-config.nix {
    inherit
      lib
      pkgs
      cfg
      auditMountPaths
      ;
    sudoPkg = config.security.sudo.package;
    tokenEnvScript = lib.optionalString (cfg.tokenFile != null) ''
      export OBS_STORE_TOKEN="$(tr -d '\r\n' < "$CREDENTIALS_DIRECTORY/store-token")"
    '';
  };
in
{
  imports = [
    (lib.mkRenamedOptionModule
      [ "osf" "obs" "shipper" "connLogIdent" ]
      [ "osf" "obs" "shipper" "proxyConnLogIdentifier" ]
    )
  ];

  options.osf.obs.shipper = {
    enable = lib.mkEnableOption "fleet observability Vector log shipper";

    package = lib.mkPackageOption pkgs "vector" { };

    host = lib.mkOption {
      type = lib.types.str;
      default = config.networking.hostName;
      description = "Canonical host identifier stamped on emitted events (also forced by the store door).";
    };

    hostFromHostname = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "When true (golden images whose hostname is set at boot), read the canonical host name from /proc/sys/kernel/hostname at runtime.";
    };

    class = lib.mkOption {
      type = lib.types.enum [
        "desk"
        "member-box"
        "cos"
        "hypervisor"
        "exit"
        "relay"
        "gateway"
        "cfip"
        "mac"
      ];
      default = "desk";
      description = "Host class in the observability schema.";
    };

    storeUrl = lib.mkOption {
      type = lib.types.str;
      default = "https://fleet-logs.0xdao.app/insert/jsonline";
      description = "VictoriaLogs / obs-fleet-door JSON-line ingest endpoint URL.";
    };

    storeUrlFromEnv = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "When true (golden images shared across sites), read the store sink URI from OBS_STORE_URL (falling back to storeUrl).";
    };

    environmentFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Optional systemd EnvironmentFile (prefixed with '-' so missing files do not fail start) loaded into vector.service.";
    };

    tokenFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Path to file containing the host's bearer write token (loaded via systemd LoadCredential).";
    };

    tlsCaFile = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "Optional custom CA bundle for the store HTTPS sink (used in tests or private CAs).";
    };

    enableProxy = lib.mkOption {
      type = lib.types.bool;
      default = cfg.class != "hypervisor";
      description = "Ship proxy journald lines into `conn` (defaults false on proxy-free hypervisors).";
    };

    proxyUnit = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = if cfg.class == "desk" then "sing-box-ucc-ucc.service" else null;
      description = "Proxy systemd unit name for single-unit hosts (desks).";
    };

    extraProxyUnits = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Additional proxy systemd unit names shipped into `conn` alongside proxyUnit.";
    };

    proxyMessageRegex = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Optional VRL regex matched against ANSI-stripped .message on proxy units (e.g. to select child sing-box lines inside cfip.service where inherited journald stream sockets stamp parent _COMM=cfip).";
    };

    proxyJournalNamespace = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Optional existing systemd journal namespace for proxyUnit.";
    };

    proxyStructured = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "When true, parse structured JSON proxy lines directly instead of running the 4-line reduce window.";
    };

    proxyConnLogIdentifier = lib.mkOption {
      type = lib.types.str;
      default = "sing-box-conn";
      description = "SYSLOG_IDENTIFIER written by U17 sing-box conn_log native journald sink (dispatched in parse_proxy_structured.vrl for structured units and excluded in route transforms for reduced units).";
    };

    reduceExpireMs = lib.mkOption {
      type = lib.types.ints.positive;
      default = 2000;
      description = "Proxy connection reduce window in milliseconds (default 2000ms).";
    };

    auditFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Path to an audit NDJSON file (must be set explicitly by the host).";
    };

    auditFiles = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Additional audit NDJSON file paths (for multi-user team boxes).";
    };

    auditGroup = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = "users";
      description = "Supplementary group granting Vector read access to the 0640 audit file.";
    };

    enableAuth = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Ship sshd and sudo journald entries into the `auth` stream.";
    };

    enableKfw = lib.mkOption {
      type = lib.types.bool;
      default = cfg.class == "hypervisor";
      description = "Ship hypervisor kernel firewall logs (`no-direct-anthropic` / `anthropic-block`) into the `kfw` stream (contract § 4.10).";
    };

    enableGuest = lib.mkOption {
      type = lib.types.bool;
      default = cfg.class == "hypervisor";
      description = "Ship hypervisor systemd guest lifecycle events (`microvm@*`, `ch-*`, `spine-vm@*`, `qemu-vm@*`, `boxctl*`) into the `guest` stream (contract § 4.11).";
    };

    enableJournaldSuppressed = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Track systemd-journald rate-limit suppression notices in `hb.journald_suppressed`.";
    };

    currentBootOnly = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Passed to Vector journald sources (false on systemd >= 258 so post-reboot catch-up works).";
    };

    sinceNow = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Start at the journal tail on first start with no checkpoint (no multi-day backfill storm; set false in tests).";
    };

    dataDir = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/vector";
      description = "Vector state directory holding checkpoints, disk buffer WAL, and startup gap records.";
    };

    dynamicUser = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Run vector.service with DynamicUser=true; set false on impermanent hosts persisting /var/lib/vector directly without /var/lib/private.";
    };

    requiresMountsFor = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Optional systemd RequiresMountsFor paths (e.g. persistent state directory on impermanent hosts).";
    };

    threads = lib.mkOption {
      type = lib.types.ints.positive;
      default = 2;
      description = "Number of Tokio worker threads passed to Vector via --threads.";
    };

    memoryMax = lib.mkOption {
      type = lib.types.str;
      default = "512M";
      description = "systemd MemoryMax limit for vector.service.";
    };

    allowedCPUs = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Optional systemd AllowedCPUs cpuset matching the host's cpu-weights.nix fence.";
    };

    cpuWeight = lib.mkOption {
      type = lib.types.nullOr lib.types.ints.positive;
      default = null;
      description = "Optional systemd CPUWeight matching the host's cpu-weights.nix limits.";
    };

    cpuQuota = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Optional systemd CPUQuota for vector.service.";
    };

    ioWeight = lib.mkOption {
      type = lib.types.nullOr lib.types.ints.positive;
      default = null;
      description = "Optional systemd IOWeight for vector.service.";
    };

    bufferMaxBytes = lib.mkOption {
      type = lib.types.ints.between 268435488 107374182400;
      default = 2147483648;
      description = "Vector disk buffer max_size in bytes (minimum 268435488 = 256 MiB + 32 B header; default 2 GiB).";
    };

    batchMaxBytes = lib.mkOption {
      type = lib.types.ints.positive;
      default = 524288;
      description = "Maximum uncompressed batch size in bytes for the store HTTP sink.";
    };

    batchTimeoutSecs = lib.mkOption {
      type = lib.types.ints.positive;
      default = 5;
      description = "Maximum seconds to wait before flushing a partial batch to the store.";
    };

    storeTimeoutSecs = lib.mkOption {
      type = lib.types.ints.positive;
      default = 45;
      description = "HTTP request timeout in seconds for the obs-fleet-door sink (default 45s, above the door's 40s write budget).";
    };

    compression = lib.mkOption {
      type = lib.types.enum [
        "zstd"
        "none"
      ];
      default = "zstd";
      description = "HTTP Content-Encoding compression for the store sink (contract § 2.1: zstd).";
    };

    heartbeatIntervalSecs = lib.mkOption {
      type = lib.types.ints.positive;
      default = 60;
      description = "Heartbeat emission interval in seconds (contract § 4.13: 60).";
    };

    metricsPort = lib.mkOption {
      type = lib.types.port;
      default = 9598;
      description = "Local loopback port for Vector's Prometheus exporter scraped by obs-hb-emit.";
    };

    gracefulShutdownLimitSecs = lib.mkOption {
      type = lib.types.ints.positive;
      default = cfg.storeTimeoutSecs + 10;
      description = "Graceful shutdown limit passed to Vector (defaults above storeTimeoutSecs so an in-flight door POST can finish cleanly).";
    };

    retentionPeriodSec = lib.mkOption {
      type = lib.types.ints.between 86400 3216758399;
      default = 47520000;
      description = "VictoriaLogs retention period in seconds (default 550d) used by outbound_guard _time window validation.";
    };

    canary = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = cfg.enableProxy;
        description = "Enable the hourly synthetic canary probe (`canary` stream, contract § 4.14; defaults false when no proxy is shipped).";
      };

      targetHost = lib.mkOption {
        type = lib.types.str;
        default = "obs-canary.0xdao.app";
        description = "Fixed FQDN dialed by the hourly canary probe.";
      };

      targetPort = lib.mkOption {
        type = lib.types.port;
        default = 443;
        description = "Fixed TCP port dialed by the hourly canary probe.";
      };

      interval = lib.mkOption {
        type = lib.types.str;
        default = "*-*-* *:00:00 UTC";
        description = "systemd OnCalendar schedule (in UTC) for the canary timer.";
      };
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = cfg.bufferMaxBytes >= 268435488;
        message = "osf.obs.shipper.bufferMaxBytes must be >= 268435488 (Vector disk buffer v2 minimum).";
      }
      {
        assertion = !cfg.enableProxy || built.hasProxy;
        message = "osf.obs.shipper.enableProxy is true but neither proxyUnit nor extraProxyUnits is set.";
      }
    ] ++ built.assertions;

    users = lib.mkIf (!cfg.dynamicUser) {
      groups.vector = { };
      users.vector = {
        isSystemUser = true;
        group = "vector";
        extraGroups = suppGroups;
      };
    };

    systemd = {
      services = {
        vector = {
          description = "Vector fleet observability log shipper";
          wantedBy = [ "multi-user.target" ];
          after = [ "network-online.target" ];
          wants = [ "network-online.target" ];
          unitConfig = {
            StartLimitIntervalSec = 0;
          }
          // lib.optionalAttrs (cfg.requiresMountsFor != [ ]) {
            RequiresMountsFor = cfg.requiresMountsFor;
          };
          serviceConfig = {
            ExecStart = "${built.vectorLaunch}";
            Restart = "always";
            RestartSec = "5s";
            StateDirectoryMode = "0750";
            UMask = "0027";
            NoNewPrivileges = true;
            OOMScoreAdjust = 900;
            MemoryHigh = "256M";
            MemoryMax = cfg.memoryMax;
            TimeoutStopSec = cfg.gracefulShutdownLimitSecs + 15;
          }
          // (
            if cfg.dynamicUser then
              {
                DynamicUser = true;
                SupplementaryGroups = suppGroups;
              }
            else
              {
                User = "vector";
                Group = "vector";
                SupplementaryGroups = suppGroups;
              }
          )
          // lib.optionalAttrs (cfg.dataDir == "/var/lib/vector") {
            StateDirectory = "vector";
          }
          // lib.optionalAttrs (cfg.allowedCPUs != null) {
            AllowedCPUs = cfg.allowedCPUs;
          }
          // lib.optionalAttrs (cfg.cpuWeight != null) {
            CPUWeight = cfg.cpuWeight;
          }
          // lib.optionalAttrs (cfg.cpuQuota != null) {
            CPUQuota = cfg.cpuQuota;
          }
          // lib.optionalAttrs (cfg.ioWeight != null) {
            IOWeight = cfg.ioWeight;
          }
          // lib.optionalAttrs hasAudit {
            BindReadOnlyPaths = auditBindPaths;
          }
          // lib.optionalAttrs (cfg.environmentFile != null) {
            EnvironmentFile = [ "-${cfg.environmentFile}" ];
          }
          // lib.optionalAttrs (cfg.tokenFile != null) {
            LoadCredential = [ "store-token:${cfg.tokenFile}" ];
          };
        };

        obs-canary = lib.mkIf (cfg.enableProxy && cfg.canary.enable) {
          description = "Fleet observability hourly canary probe";
          after = [ "network-online.target" ];
          wants = [ "network-online.target" ];
          serviceConfig = {
            Type = "oneshot";
            DynamicUser = true;
            SyslogIdentifier = "obs-canary";
            TimeoutStartSec = "30s";
            ExecStart = "${built.obsCanary}/bin/obs-canary";
            Environment = [
              (if cfg.hostFromHostname then "OBS_HOST_FROM_HOSTNAME=1" else "OBS_HOST=${cfg.host}")
              "OBS_CLASS=${cfg.class}"
              "OBS_CANARY_TARGET_HOST=${cfg.canary.targetHost}"
              "OBS_CANARY_TARGET_PORT=${toString cfg.canary.targetPort}"
            ];
          };
        };
      };

      timers.obs-canary = lib.mkIf (cfg.enableProxy && cfg.canary.enable) {
        description = "Hourly fleet observability canary timer";
        wantedBy = [ "timers.target" ];
        timerConfig = {
          OnCalendar = cfg.canary.interval;
          Persistent = false;
        };
      };
    };
  };
}
