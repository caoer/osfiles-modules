# modules/obs/audit.nix — U16 desk-local audit file opt-in marker and
# non-secret sing-box binding snapshot (modules/obs/contract.md § 8.1, § 4.6).
#
# The hosts that receive /etc/obs-fleet/audit-enabled are listed explicitly by
# name so a new machine class (or ZT's Macs / colleague boxes) never gets audit
# recording by default.
#
# obs-singbox-bindings.service reads /var/lib/sing-box-ucc-ucc/config.json as
# root and writes ONLY non-secret {profile -> {exit_tag, exit_ip}} to
# /run/obs-fleet/singbox-bindings.json (mode 0644) without touching or
# restarting sing-box-ucc-ucc.service.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  enabledHosts = [
    "devstation-ag-1"
    "devstation-ag-2"
    "devstation-ag-3"
    "devstation-ag-4"
    "devstation-ag-5"
    "devstation-iad-1"
    "devstation-iad-2"
    "devstation-lax-1"
    "devstation-lax-2"
    "devstation-mia-1"
    "devstation-mia-2"
    "devstation-nyc-1"
    "devstation-sh-1"
    "devstation-sh-2"
    "devstation-yul-1"
    "devstation-yul-2"
  ];
  enabled = lib.elem config.networking.hostName enabledHosts;

  exportBindingsScript = pkgs.writeShellScript "obs-singbox-bindings-export" ''
    set -euo pipefail
    src="/var/lib/sing-box-ucc-ucc/config.json"
    out_dir="/run/obs-fleet"
    out="$out_dir/singbox-bindings.json"
    mkdir -p -m 0755 "$out_dir"
    [ -r "$src" ] || exit 0
    tmp="$(mktemp "$out_dir/.singbox-bindings.XXXXXX")"
    trap 'rm -f "$tmp"' EXIT
    ${pkgs.jq}/bin/jq '
      (.outbounds // [] | map(select(.tag != null) | {key: .tag, value: .}) | from_entries) as $outs
      | [
          (.route.rules // [])[]
          | select((.type | not) and (.action == null or .action == "route") and (.outbound | type) == "string" and (.domain_suffix == null) and (.process_path_regex | type) == "array")
          | .outbound as $tag
          | .process_path_regex[]
          | capture("/profiles/(?<p>[^/]+)/")?
          | {
              key: .p,
              value: (
                ($outs[$tag] // {}) as $o
                | (
                    if ($o.server | type) == "string" then $o.server
                    elif ($o.outbounds | type) == "array" and ($o.outbounds | length) > 0 then
                      (($outs[$o.outbounds[0]] // {}).server // null)
                    else null
                    end
                  ) as $ip
                | { exit_tag: $tag }
                  + (if ($ip | type) == "string" and ($ip | test("^[0-9a-fA-F:.]+$")) then { exit_ip: $ip } else {} end)
              )
            }
        ]
      | from_entries
    ' "$src" > "$tmp"
    chmod 0644 "$tmp"
    mv -f "$tmp" "$out"
  '';
in
{
  config = lib.mkIf enabled {
    environment.etc."obs-fleet/audit-enabled" = {
      text = "class=desk\n";
      mode = "0444";
    };

    systemd.tmpfiles.rules = [
      "d /run/obs-fleet 0755 root root -"
    ];

    systemd.services.obs-singbox-bindings = {
      description = "Export non-secret profile->exit_tag bindings for U16 audit file";
      after = [ "sing-box-ucc-ucc.service" ];
      wantedBy = [ "multi-user.target" ];
      serviceConfig = {
        Type = "oneshot";
        ExecStart = exportBindingsScript;
      };
    };

    systemd.paths.obs-singbox-bindings = {
      description = "Watch sing-box-ucc-ucc config for U16 binding export";
      wantedBy = [ "multi-user.target" ];
      pathConfig = {
        PathChanged = "/var/lib/sing-box-ucc-ucc/config.json";
        Unit = "obs-singbox-bindings.service";
      };
    };
  };
}
