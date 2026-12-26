# modules/obs/proxy-journal.nix — Dedicated systemd journal namespace for the
# local proxy unit (fleet observability U12).
#
# Moves a host's proxy unit (`sing-box-ucc-ucc.service` on desks) into its own
# persistent systemd journal namespace (`LogNamespace = "proxy"` by default) so
# high-volume proxy traffic and other units / user journals never evict each
# other. Off by default (`osf.obs.proxyJournal.enable = false`): importing this
# module changes zero derivations until a host explicitly enables it.
#
# Compatibility for tools that read the proxy's journal without `--namespace`:
#   1. `scan-cut-seats.py` (cc-continuity harness-watch) and operator/agent
#      commands (`journalctl -u sing-box-ucc-ucc`) invoke `journalctl` on PATH;
#      a `lib.hiPrio` wrapper appends `--namespace=+<ns>` only when `-u` /
#      `--unit` / `_SYSTEMD_UNIT=` selects the proxy unit and `--namespace` was
#      not already passed.
#   2. `sing-box-ucc-ucc-update` (from osfiles-modules, invoked by
#      `sing-box-ucc-ucc-update.service` and `sing-box-ucc-ucc-fleet.service`)
#      hardcodes `${pkgs.systemd}/bin/journalctl` for SIGHUP reload confirmation;
#      `BindReadOnlyPaths` exposes the same wrapper inside those two units while
#      exposing the real ELF at `/run/obs-proxy-journal/journalctl-real`.
#   3. `modules/obs/shipper.nix` (Vector + `obs-hb-emit.py`) passes
#      `--namespace=<ns>` explicitly, which the wrapper leaves untouched.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.osf.obs.proxyJournal;
  proxyUnit = if lib.hasSuffix ".service" cfg.unit then cfg.unit else "${cfg.unit}.service";
  proxyUnitBase = lib.removeSuffix ".service" proxyUnit;
  nsConfPath = "systemd/journald@${cfg.namespace}.conf";
  realJournalctl = "${config.systemd.package}/bin/journalctl";
  realJournalctlBind = "/run/obs-proxy-journal/journalctl-real";

  uccEnabled = config.osf.uccSingbox.enable or false;
  uccUnitBase = "sing-box-ucc-${config.osf.uccSingbox.instanceName or "ucc"}";
  uccCompatActive = cfg.uccSingboxCompat && uccEnabled && proxyUnitBase == uccUnitBase;
  uccFleetActive = uccCompatActive && (config.osf.uccSingbox.fleet or false);

  wrappedJournalctl = pkgs.writeShellScriptBin "journalctl" ''
    real=${lib.escapeShellArg realJournalctl}
    if [ -x ${lib.escapeShellArg realJournalctlBind} ]; then
      real=${lib.escapeShellArg realJournalctlBind}
    fi

    unit_full=${lib.escapeShellArg proxyUnit}
    unit_base=${lib.escapeShellArg proxyUnitBase}
    ns=${lib.escapeShellArg cfg.namespace}

    has_ns=0
    want_proxy=0
    expect_unit=0
    end_opts=0

    is_proxy_unit() {
      case "$1" in
        "$unit_full" | "$unit_base") return 0 ;;
        *) return 1 ;;
      esac
    }

    for arg in "$@"; do
      if [ "$expect_unit" = 1 ]; then
        expect_unit=0
        if is_proxy_unit "$arg"; then
          want_proxy=1
        fi
        continue
      fi

      if [ "$end_opts" = 0 ]; then
        case "$arg" in
          --)
            end_opts=1
            ;;
          --namespace | --namespace=* | --list-namespaces)
            has_ns=1
            ;;
          -u | --unit)
            expect_unit=1
            ;;
          --unit=*)
            if is_proxy_unit "''${arg#--unit=}"; then
              want_proxy=1
            fi
            ;;
          -u=*)
            if is_proxy_unit "''${arg#-u=}"; then
              want_proxy=1
            fi
            ;;
          -u*)
            if is_proxy_unit "''${arg#-u}"; then
              want_proxy=1
            fi
            ;;
          -*u)
            # Combined short flags ending in -u (e.g. -fu, -qu, -bu).
            case "$arg" in
              --* | *=*) ;;
              *)
                rest="''${arg#-}"
                rest="''${rest%u}"
                case "$rest" in
                  *[!afqrxemkblNoSp]*) ;;
                  *) expect_unit=1 ;;
                esac
                ;;
            esac
            ;;
          _SYSTEMD_UNIT=* | UNIT=*)
            val="''${arg#*=}"
            if is_proxy_unit "$val"; then
              want_proxy=1
            fi
            ;;
        esac
      else
        case "$arg" in
          _SYSTEMD_UNIT=* | UNIT=*)
            val="''${arg#*=}"
            if is_proxy_unit "$val"; then
              want_proxy=1
            fi
            ;;
        esac
      fi
    done

    if [ "$want_proxy" = 1 ] && [ "$has_ns" = 0 ]; then
      exec "$real" "--namespace=+$ns" "$@"
    fi
    exec "$real" "$@"
  '';

  serviceBindPaths = [
    "${realJournalctl}:${realJournalctlBind}"
    "${wrappedJournalctl}/bin/journalctl:${realJournalctl}"
  ];
in
{
  options.osf.obs.proxyJournal = {
    enable = lib.mkEnableOption "dedicated systemd journal namespace for the local proxy unit (U12)";

    unit = lib.mkOption {
      type = lib.types.str;
      default = "sing-box-ucc-ucc.service";
      description = "Systemd service unit moved into the dedicated journal namespace.";
    };

    namespace = lib.mkOption {
      type = lib.types.str;
      default = "proxy";
      description = "Systemd journal namespace name (`LogNamespace=` and `/etc/systemd/journald@<name>.conf`).";
    };

    maxUse = lib.mkOption {
      type = lib.types.str;
      default = "16G";
      description = "SystemMaxUse for the proxy journal namespace (target 14 days where disk allows).";
    };

    keepFree = lib.mkOption {
      type = lib.types.str;
      default = "30G";
      description = "SystemKeepFree for the proxy journal namespace.";
    };

    maxFiles = lib.mkOption {
      type = lib.types.ints.positive;
      default = 2000;
      description = "SystemMaxFiles for the proxy journal namespace so SystemMaxUse, not file count, binds.";
    };

    maxRetentionSec = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Optional MaxRetentionSec for the proxy journal namespace (null = space-bounded only).";
    };

    rateLimitIntervalSec = lib.mkOption {
      type = lib.types.str;
      default = "0";
      description = "RateLimitIntervalSec for the proxy journal namespace (0 disables rate-limit drops).";
    };

    rateLimitBurst = lib.mkOption {
      type = lib.types.ints.unsigned;
      default = 0;
      description = "RateLimitBurst for the proxy journal namespace (0 disables rate-limit drops).";
    };

    wrapJournalctl = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Install a PATH journalctl wrapper that adds `--namespace=+<ns>` when querying the proxy unit without `--namespace`.";
    };

    uccSingboxCompat = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Expose the namespace-aware journalctl inside `sing-box-ucc-*-{update,fleet}.service` so SIGHUP hot-reload confirmation reads the namespace.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = builtins.match "[a-z0-9][a-z0-9-]*" cfg.namespace != null;
        message = "osf.obs.proxyJournal.namespace must match [a-z0-9][a-z0-9-]* (got '${cfg.namespace}').";
      }
    ];

    environment.etc.${nsConfPath}.text = ''
      [Journal]
      Storage=persistent
      SystemMaxUse=${cfg.maxUse}
      SystemKeepFree=${cfg.keepFree}
      SystemMaxFiles=${toString cfg.maxFiles}
      RateLimitIntervalSec=${cfg.rateLimitIntervalSec}
      RateLimitBurst=${toString cfg.rateLimitBurst}
    ''
    + lib.optionalString (cfg.maxRetentionSec != null) ''
      MaxRetentionSec=${cfg.maxRetentionSec}
    '';

    # Persistent namespace directory + wheel read ACL (so non-root admin /
    # scan-cut-seats.py reads the namespace just like the default journal) +
    # placeholder mountpoint for BindReadOnlyPaths in -update / -fleet.
    systemd.tmpfiles.rules = [
      "d /var/log/journal/%m.${cfg.namespace} 2755 root systemd-journal -"
      "a+ /var/log/journal/%m.${cfg.namespace} - - - - d:group:wheel:r-x,group:wheel:r-x"
      "d /run/obs-proxy-journal 0755 root root -"
      "f ${realJournalctlBind} 0644 root root -"
    ];

    systemd.services.${proxyUnitBase}.serviceConfig.LogNamespace = cfg.namespace;

    systemd.services."systemd-journald@${cfg.namespace}" = {
      overrideStrategy = "asDropin";
      wantedBy = [ "multi-user.target" ];
      restartTriggers = [ config.environment.etc.${nsConfPath}.source ];
      stopIfChanged = false;
    };

    environment.systemPackages = lib.optional cfg.wrapJournalctl (lib.hiPrio wrappedJournalctl);

    systemd.services."${proxyUnitBase}-update" = lib.mkIf uccCompatActive {
      serviceConfig.BindReadOnlyPaths = serviceBindPaths;
    };

    systemd.services."${proxyUnitBase}-fleet" = lib.mkIf uccFleetActive {
      serviceConfig.BindReadOnlyPaths = serviceBindPaths;
    };
  };
}
