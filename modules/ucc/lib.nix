# modules/ucc/lib.nix — shared builders for the agent profile, used by BOTH
# the NixOS module (modules/ucc) and the Foreign system-manager module
# (modules/paseo). ONE source of truth for the UCC installer (the release the
# host's ring has reached, else get-ucc's published default) and the paseo
# config render; the platform
# modules differ only in how they wire secrets, PATH, systemd options, and
# the per-platform agentPath tail around these.
{ pkgs }:
let
  installerOrigin = "https://get-ucc.sui.pics";
  installerBaseUrl = "${installerOrigin}/installer";

  # Model presets — catalogs of known third-party providers that expose
  # Anthropic-compatible APIs. Presets carry the model list + display metadata;
  # credentials and API endpoints live in the ucc-* wrapper (managed by the
  # UCC installer, not by Nix).
  #
  # A pinned profile (ANTHROPIC_MODEL in its .env) is offered its pin, not its
  # catalog: the launcher refuses every other id. mkPaseoConfigGenScript reads
  # the pin on the host, so a new model needs no entry here; for such a profile
  # a catalog gives only disallowedTools and the label of an id it lists.
  modelPresets = {
    # No isDefault, for the reason the zenmux catalog below spells out: one
    # catalog serves every glm-* provider (glm-zai, glm-flash-zai, glm-cos,
    # glm-flash-cos, glm-vol, …) and each wrapper already pins its own family
    # via ANTHROPIC_MODEL, so a shared default overrides the pinned model on
    # launch — the same failure as grok-zenmux-* launching opus.
    # ids are lowercase: z.ai accepts either case (GLM-5.3-Flash and
    # glm-5.3-flash both answer 200) and bigmodel.dev.coscene.tech serves the
    # lowercase spelling, so one string covers both endpoints.
    glm = {
      label = "ZAI (GLM)";
      disallowedTools = [ "WebSearch" ];
      models = [
        { id = "glm-5-turbo"; label = "GLM 5 Turbo"; }
        { id = "glm-5v-turbo"; label = "GLM 5V Turbo"; }
        { id = "glm-5.1[1m]"; label = "GLM 5.1 (1M)"; }
        { id = "glm-5.2[1m]"; label = "GLM 5.2 (1M)"; }
        { id = "glm-5.3[1m]"; label = "GLM 5.3 (1M)"; }
        { id = "glm-5.3-flash[1m]"; label = "GLM 5.3 Flash (1M)"; }
      ];
    };
    qwen = {
      label = "Qwen (Alibaba)";
      disallowedTools = [ "WebSearch" ];
      models = [
        { id = "qwen3.5-plus"; label = "Qwen 3.5 Plus"; isDefault = true; }
        { id = "qwen3-coder-next"; label = "Qwen 3 Coder Next"; }
      ];
    };
    # MiniMax (https://api.minimax.io) — Anthropic-compatible coding plan.
    # WebSearch is Anthropic server-side only; MiniMax agents get web_search via
    # the minimax-coding-plan-mcp injected by the UCC launcher (MINIMAX_API_KEY /
    # MINIMAX_API_HOST on the profile). Auto-matches minimax-us / minimax-vol / …
    # by the minimax- prefix (longest-key segment rules still prefer zenmux when
    # both match, e.g. minimax/minimax-m3 inside the zenmux catalog is just a
    # model id, not a provider name).
    # No isDefault, for the glm/zenmux reason: this catalog serves minimax-us
    # and minimax-vol, and each wrapper pins its own model via ANTHROPIC_MODEL.
    # MiniMax-M3.1-Flash is served by the coding plan (minimax-us) only; the
    # Volcengine plan answers that id with minimax-m3.
    minimax = {
      label = "MiniMax";
      disallowedTools = [ "WebSearch" ];
      models = [
        { id = "MiniMax-M3.1-Flash[1m]"; label = "MiniMax M3.1 Flash (1M)"; }
        { id = "MiniMax-M3[1m]"; label = "MiniMax M3 (1M)"; }
        { id = "minimax-m3"; label = "MiniMax M3"; }
      ];
    };
    # ZenMux (https://zenmux.ai) — multi-provider router with an
    # Anthropic-compatible endpoint; model ids are vendor-prefixed
    # (anthropic/claude-opus-4.8, not claude-opus-4.8). Catalog: the 1M-context
    # subset of scripts/fetch-zenmux-models.sh output — every entry carries the
    # [1m] suffix so the statusline resolves a 1M window instead of the 200k
    # floor; the launcher strips it before the id reaches the router. Sub-1M
    # models are deliberately absent rather than listed without the suffix.
    # No isDefault on purpose: this one catalog serves every *-zenmux-* profile,
    # and each wrapper already pins its own family via ANTHROPIC_MODEL — a shared
    # default would override the pinned model on launch (grok-zenmux-* launching
    # opus).
    zenmux = {
      label = "ZenMux";
      disallowedTools = [ "WebSearch" ];
      models = [
        { id = "openai/gpt-5.6-luna[1m]"; label = "OpenAI: GPT-5.6 Luna (1M)"; }
        { id = "openai/gpt-5.6-sol[1m]"; label = "OpenAI: GPT-5.6 Sol (1M)"; }
        { id = "openai/gpt-5.6-terra[1m]"; label = "OpenAI: GPT-5.6 Terra (1M)"; }
        { id = "google/gemini-3.7-flash[1m]"; label = "Google: Gemini 3.7 Flash (1M)"; }
        { id = "google/gemini-3.1-pro-preview[1m]"; label = "Google: Gemini 3.1 Pro Preview (1M)"; }
        { id = "google/gemini-3.1-flash-lite[1m]"; label = "Google: Gemini 3.1 Flash Lite (1M)"; }
        { id = "xiaomi/mimo-v2.5-pro[1m]"; label = "Xiaomi: MiMo-V2.5-Pro (1M)"; }
        { id = "qwen/qwen3.8-max[1m]"; label = "Qwen: Qwen3.8-Max (1M)"; }
        { id = "qwen/qwen3.7-plus[1m]"; label = "Qwen: Qwen3.7-Plus (1M)"; }
        { id = "anthropic/claude-opus-5.5[1m]"; label = "Anthropic: Claude Opus 5.5 (1M)"; }
        { id = "anthropic/claude-sonnet-5[1m]"; label = "Anthropic: Claude Sonnet 5 (1M)"; }
        { id = "anthropic/claude-fable-5[1m]"; label = "Anthropic: Claude Fable 5 (1M)"; }
        { id = "anthropic/claude-fable-5-1[1m]"; label = "Anthropic: Claude Fable 5.1 (1M)"; }
        { id = "deepseek/deepseek-v4-pro[1m]"; label = "DeepSeek: DeepSeek V4 Pro (1M)"; }
        { id = "deepseek/deepseek-v4-flash[1m]"; label = "DeepSeek: DeepSeek V4 Flash (1M)"; }
        { id = "meituan/longcat-2.0[1m]"; label = "Meituan: LongCat-2.0 (1M)"; }
        { id = "minimax/minimax-m3[1m]"; label = "MiniMax: MiniMax M3 (1M)"; }
        { id = "z-ai/glm-5.3[1m]"; label = "Z.AI: GLM 5.3 (1M)"; }
        { id = "z-ai/glm-5.3-flash[1m]"; label = "Z.AI: GLM 5.3 Flash (1M)"; }
        { id = "moonshotai/kimi-k3.1-pro[1m]"; label = "Moonshot: Kimi K3.1 Pro (1M)"; }
      ];
    };
  };
in
{
  inherit modelPresets;

  # UCC installer pulls the release the host's ring has reached on the fleet
  # wire (get-ucc /pin/<release>/installer), else the default get-ucc.sui.pics
  # publishes (the worker bakes DAEMON_VERSION into the rendered installer).
  # No nix pin — the ring, not a lock bump, moves a host. The installer itself
  # skips daemon/node/bundle/native when they already match that release.
  # CLI tools (curl, bash, coreutils, gnugrep, …) come from the caller's
  # systemd unit PATH — NixOS via `path`, Foreign via Environment PATH.
  # Secrets are read from on-host paths the caller wires (sops-nix on NixOS,
  # foreign.secrets on Foreign), so this builder is platform-neutral.
  installerBaseUrl = "https://get-ucc.sui.pics/installer";

  # The one settings.json writer for both module paths (the
  # agent-claude-settings-<user> unit in ucc.nixos.nix, the HM activation in
  # ucc.nix): merge the nix-declared OVERRIDES onto each profile's file, then
  # let the daemon lay its policy back on top.
  #
  # The profile's file is the base — it is what `ucc-cli update` wrote — and
  # nix contributes only the keys it declares (objects merge key by key, arrays
  # replace). Never declare a key the installer owns: the fleet settings POLICY
  # (theme, tui, askUserQuestionTimeout, the permissions mode, the timeout env
  # — ccc-statusd cmd/config/policy.go, mirrored by the installer's
  # SETTINGS_FORCED), `hooks` and `statusLine`. Such a key would be set by the
  # installer, set back here, and flip on alternating runs. The daemon's own
  # verb — `config generate`, the same per-profile call the installer makes —
  # runs after the merge, so a conflicting key can only ever lose, and on any
  # hooks event nix names, the daemon's entry comes back
  # in front of it. A missing or failing daemon is reported and non-fatal.
  mkSettingsSyncScript =
    {
      name,
      home,
      settingsFile,
    }:
    let
      claudeJsonPatch = builtins.toJSON {
        autoUpdates = false;
        autoCompactEnabled = false;
      };
    in
    pkgs.writeShellScript "ucc-settings-sync-${name}" ''
      set -euo pipefail
      profiles="${home}/.local/share/ucc/profiles"
      if [ ! -d "$profiles" ]; then
        echo "ucc-settings-sync: no profiles yet (ucc not installed?) — nothing to do"
        exit 0
      fi
      statusd="${home}/.local/bin/ccc-statusd"
      [ -x "$statusd" ] || echo "ucc-settings-sync: ccc-statusd absent — installer policy (theme, tui, …) not applied; run ucc-cli update"
      count=0
      for pf in "$profiles"/*/settings.json; do
        [ -f "$pf" ] || continue
        dir=$(dirname "$pf")
        ${pkgs.jq}/bin/jq -s '.[0] * .[1]' "$pf" ${settingsFile} > "$pf.tmp" && mv "$pf.tmp" "$pf"
        if [ -x "$statusd" ]; then
          (cd "${home}" && CLAUDE_CONFIG_DIR="$dir" "$statusd" config generate >/dev/null) \
            || echo "ucc-settings-sync: config generate FAILED for $dir (non-fatal) — installer policy not applied"
        fi
        # Merge the .claude.json patch in place — preserve the rest (mcpServers, oauth, …).
        cj="$dir/.claude.json"
        if [ -f "$cj" ]; then
          ${pkgs.jq}/bin/jq '. * ${claudeJsonPatch}' "$cj" > "$cj.tmp" && mv "$cj.tmp" "$cj"
        else
          echo '${claudeJsonPatch}' > "$cj"
        fi
        count=$((count + 1))
      done
      echo "ucc-settings-sync: ${name}: $count profile(s)"
    '';

  mkInstallerScript =
    {
      name,
      home,
      uccUser,
      tokenSecretPath,
      passwordSecretPath,
    }:
    let
      localBin = "${home}/.local/bin";
      uccShare = "${home}/.local/share/ucc/shared";
      # Boot-time curl defaults for both this wrapper and the downloaded UCC
      # installer: guard against stalled flows and retry TLS handshake resets
      # (curl 35, which --retry alone treats as permanent) while network and
      # proxy paths settle at boot. Exported with ''${CURL_HOME:-...} so a host
      # override (e.g. hosts/xy-lax/agent.nix) keeps precedence.
      defaultCurlHome = pkgs.writeTextDir ".curlrc" ''
        connect-timeout = 20
        speed-limit = 51200
        speed-time = 30
        retry = 4
        retry-delay = 2
        retry-all-errors
      '';
    in
    pkgs.writeShellScript "ucc-update-${name}" ''
      set -euo pipefail

      export CURL_HOME="''${CURL_HOME:-${defaultCurlHome}}"

      UCC_TOKEN=$(cat ${tokenSecretPath})
      ENCRYPTION_PASSWORD=$(cat ${passwordSecretPath})

      # The release this host's ring has reached (contracts wire/v9 § boot),
      # asked of the fleet wire object at the daemon's own origin and under its
      # own host key, both read from the env chain the daemon's unit sources.
      # Any answer but a release — null, an error, a timeout — installs
      # get-ucc's published default, so a reboot never installs a release its
      # ring has not reached. An env file that fails reads as unset.
      uccEnv() (
        set +eu
        for f in default-env.sh user-env.sh user-override.sh; do
          [ -f "${home}/.local/share/ucc/$f" ] && . "${home}/.local/share/ucc/$f" >/dev/null 2>&1
        done
        printf '%s' "''${!1:-}"
      )
      PAGES=$(uccEnv CCC_PAGES_URL || true)
      PAGES=''${PAGES:-https://page.sui.pics}
      HOST=$(uccEnv MACHINE_NAME || true)
      if [ -z "$HOST" ]; then
        HOST=$(uname -n)
        HOST=''${HOST,,}
        HOST=''${HOST%%.*}
      fi

      # Installed daemon binary: regular (non-symlink) ccc-statusd first, else
      # cccd, else ccc-statusd symlink — matching installer-template.sh.
      installed_daemon_path() {
        if [ -f "${localBin}/ccc-statusd" ] && [ ! -L "${localBin}/ccc-statusd" ] && [ -x "${localBin}/ccc-statusd" ]; then
          printf '%s\n' "${localBin}/ccc-statusd"
          return 0
        fi
        if [ -x "${localBin}/cccd" ]; then
          printf '%s\n' "${localBin}/cccd"
          return 0
        fi
        if [ -x "${localBin}/ccc-statusd" ]; then
          printf '%s\n' "${localBin}/ccc-statusd"
          return 0
        fi
        return 1
      }

      # Labelled daemon release field from `ccc-statusd version <ver> ...`,
      # preserving optional git-describe tail (`-<n>-g<sha>`). Never greps an
      # arbitrary triple, so `(compatible with Claude Code X.Y.Z)` is never
      # mistaken for the daemon version on an unstamped dev build.
      version_field_of() {
        local line="$1" field
        case "$line" in
          "ccc-statusd version "*) ;;
          *) return 0 ;;
        esac
        field=''${line#ccc-statusd version }
        field=''${field%% *}
        printf '%s\n' "$field" | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+' || return 0
        printf '%s' "$field"
      }

      installed_daemon_release() {
        local bin="$1" out door f
        for door in version --version; do
          out=$("$bin" "$door" 2>/dev/null | head -1 || true)
          f=$(version_field_of "$out")
          if [ -n "$f" ]; then
            printf '%s' "$f"
            return 0
          fi
        done
        return 0
      }

      # "v1.12.451" -> "1 12 451 0"; "1.12.451-3-gabcdef0+dirty" -> "1 12 451 3".
      version_fields() {
        local v="''${1#v}"
        v="''${v%%+*}"
        local base="''${v%%-*}"
        local dist=0
        if [ "$base" != "$v" ]; then
          local tail="''${v#*-}"
          case "$tail" in
            *-g?*) dist="''${tail%%-g*}" ;;
            *) return 1 ;;
          esac
        fi
        [ -n "$dist" ] || return 1
        case "$dist" in *[!0-9]*) return 1 ;; esac
        local IFS=.
        # shellcheck disable=SC2086
        set -- $base
        [ "$#" -eq 3 ] || return 1
        [ -n "$1" ] && [ -n "$2" ] && [ -n "$3" ] || return 1
        case "$1$2$3" in *[!0-9]*) return 1 ;; esac
        printf '%s %s %s %s\n' "$1" "$2" "$3" "$dist"
      }

      # Exit 0 when $1 is strictly older than $2. Unorderable returns 1.
      release_is_older() {
        local a b a1 a2 a3 a4 b1 b2 b3 b4 pair
        a=$(version_fields "$1") || return 1
        b=$(version_fields "$2") || return 1
        # shellcheck disable=SC2086
        set -- $a; a1=$1 a2=$2 a3=$3 a4=$4
        # shellcheck disable=SC2086
        set -- $b; b1=$1 b2=$2 b3=$3 b4=$4
        for pair in "$a1 $b1" "$a2 $b2" "$a3 $b3" "$a4 $b4"; do
          # shellcheck disable=SC2086
          set -- $pair
          [ "$1" -lt "$2" ] && return 0
          [ "$1" -gt "$2" ] && return 1
        done
        return 1
      }

      release_is_equal() {
        local a b
        a=$(version_fields "$1") || return 1
        b=$(version_fields "$2") || return 1
        [ "$a" = "$b" ]
      }

      script_daemon_version() {
        sed -nE 's/^DAEMON_VERSION="(\$\{CCC_INSTALL_DAEMON_VERSION:-)?v?([0-9]+\.[0-9]+\.[0-9]+(-[0-9]+-g[0-9a-f]+)?)\}?"$/\2/p' "$1" | head -1
      }

      disk_mrd_sha() {
        [ -x "${localBin}/mrd" ] || return 0
        "${localBin}/mrd" --version 2>/dev/null | sed -nE 's/.*\(git ([0-9a-f]+)\).*/\1/p' | head -1 || true
      }

      verify_install() {
        if ! installed_daemon_path >/dev/null 2>&1; then
          echo "ucc: FATAL: ccc-statusd not found after install" >&2
          exit 1
        fi
        if ! "${uccShare}/node/bin/node" --version >/dev/null 2>&1; then
          echo "ucc: FATAL: node binary at ${uccShare}/node/bin/node cannot execute (dynamic linking?)" >&2
          exit 1
        fi
      }

      DAEMON_BIN=$(installed_daemon_path || true)
      CURRENT=""
      if [ -n "$DAEMON_BIN" ]; then
        CURRENT=$(installed_daemon_release "$DAEMON_BIN")
      fi

      RELEASE=$(curl -fsS --connect-timeout 10 --max-time 15 --retry 3 --retry-delay 2 --retry-all-errors -G --data-urlencode "host=$HOST" \
        -H "Authorization: Bearer ${uccUser}:$UCC_TOKEN" "''${PAGES%/}/w/release" 2>/dev/null \
        | ${pkgs.jq}/bin/jq -r '.release | strings' 2>/dev/null || true)

      # Boot never rolls back to a release older than the ccc-statusd on disk:
      # /pin/<release>/installer carries RELEASE_PIN so deliberate wire/manual
      # rollbacks work, and renders that older release's frozen template. A
      # desk ahead of its ring keeps its daemon and mrd untouched at boot.
      RING_VER=""
      if [[ "$RELEASE" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
        RING_VER="''${RELEASE#v}"
        if [ -n "$CURRENT" ] && release_is_older "$RING_VER" "$CURRENT"; then
          echo "ucc: keeping installed v$CURRENT (ahead of ring release $RELEASE of $HOST); skipping boot install"
          verify_install
          exit 0
        fi
        UCC_INSTALLER_URL="${installerOrigin}/pin/$RELEASE/installer?user=${uccUser}&token=$UCC_TOKEN"
        TARGET="$RELEASE (the ring release of $HOST)"
      else
        UCC_INSTALLER_URL="${installerBaseUrl}?user=${uccUser}&token=$UCC_TOKEN"
        TARGET="latest"
      fi

      echo "ucc: installing $TARGET (currently ''${CURRENT:-none})"

      export ENCRYPTION_PASSWORD

      # Disk-backed temp: /tmp is tmpfs on several hosts and routinely full
      # (cos-stex-ucc 2026-07-27: 32G tmpfs at 100% → curl (23) on the
      # ~300MB claude-code bundle). The installer's mktemp calls all respect
      # TMPDIR.
      export TMPDIR="''${TMPDIR:-/var/tmp}"

      # Do not touch ~/.zshrc here. The UCC installer (ccc-statusd worker
      # template) skips nix-managed / read-only shell RCs with a warning;
      # desymlinking broke home-manager (backup clobber on next deploy).

      # Download then execute — avoids curl|bash where pipe exit codes get lost.
      TMPSCRIPT=$(mktemp "$TMPDIR/ucc-install.XXXXXX")
      trap 'rm -f "$TMPSCRIPT"' EXIT
      curl -fsSL --connect-timeout 20 --retry 5 --retry-delay 3 --retry-all-errors "$UCC_INSTALLER_URL" -o "$TMPSCRIPT"

      # Guard the /installer fallback too (when /w/release errored or returned
      # null, get-ucc renders the login's ring release with RELEASE_PIN): never
      # execute a downloaded installer older than the daemon on disk at boot.
      SCRIPT_VER=$(script_daemon_version "$TMPSCRIPT" || true)
      if [ -n "$CURRENT" ] && [ -n "$SCRIPT_VER" ] && release_is_older "$SCRIPT_VER" "$CURRENT"; then
        echo "ucc: keeping installed v$CURRENT (ahead of installer release v$SCRIPT_VER from $TARGET); skipping boot install"
        verify_install
        exit 0
      fi

      # Protect a newer mrd on disk across both equal-release and newer-release
      # boot installs when no deferred .mrd.new swap is waiting:
      # - Equal release (CURRENT == TARGET_VER): target's mrd pin IS the
      #   installed daemon's .engine_version. Keep disk mrd whenever it differs,
      #   unless local meridian-rs git ancestry proves disk mrd is strictly older.
      # - Newer release (CURRENT < TARGET_VER) with an out-of-band disk mrd
      #   (DISK_MRD != DAEMON_ENGINE_PIN): keep disk mrd when local meridian-rs
      #   proves disk mrd is ahead of DAEMON_ENGINE_PIN and does NOT prove the
      #   target release's .mrd-pin (from local ccc-statusd tag v<TARGET_VER>)
      #   is equal to or newer than disk mrd.
      TARGET_VER="''${RING_VER:-$SCRIPT_VER}"
      if [ -n "$CURRENT" ] && [ -n "$TARGET_VER" ] && [ ! -e "${localBin}/.mrd.new" ]; then
        DAEMON_ENGINE_PIN=$("$DAEMON_BIN" version --json 2>/dev/null | ${pkgs.jq}/bin/jq -r '.engine_version | strings' 2>/dev/null || true)
        DISK_MRD=$(disk_mrd_sha)
        if [ -n "$DAEMON_ENGINE_PIN" ] && [ -n "$DISK_MRD" ] && [ "$DISK_MRD" != "$DAEMON_ENGINE_PIN" ]; then
          MRD_REPO_DIR="''${MRD_REPO:-/Users/Shared/repos/meridian-rs}"
          STATUSD_REPO_DIR="''${STATUSD_REPO:-/Users/Shared/repos/ccc-statusd}"
          mrd_is_ancestor() {
            [ -d "$MRD_REPO_DIR/.git" ] \
              && git -C "$MRD_REPO_DIR" cat-file -e "$1^{commit}" 2>/dev/null \
              && git -C "$MRD_REPO_DIR" cat-file -e "$2^{commit}" 2>/dev/null \
              && git -C "$MRD_REPO_DIR" merge-base --is-ancestor "$1" "$2" 2>/dev/null
          }
          if release_is_equal "$TARGET_VER" "$CURRENT"; then
            if ! mrd_is_ancestor "$DISK_MRD" "$DAEMON_ENGINE_PIN"; then
              echo "ucc: keeping installed mrd ($DISK_MRD; daemon v$CURRENT pins $DAEMON_ENGINE_PIN)"
              export CCC_INSTALL_KEEP_ENGINE=1
            fi
          elif release_is_older "$CURRENT" "$TARGET_VER"; then
            if mrd_is_ancestor "$DAEMON_ENGINE_PIN" "$DISK_MRD"; then
              TARGET_MRD_PIN=""
              if [ -d "$STATUSD_REPO_DIR/.git" ]; then
                TARGET_MRD_PIN=$(git -C "$STATUSD_REPO_DIR" show "v$TARGET_VER:.mrd-pin" 2>/dev/null \
                  | sed -nE 's/^MRD_COMMIT=([0-9a-f]+).*/\1/p' | head -1 || true)
              fi
              if [ -n "$TARGET_MRD_PIN" ] && { [ "$DISK_MRD" = "$TARGET_MRD_PIN" ] || mrd_is_ancestor "$DISK_MRD" "$TARGET_MRD_PIN"; }; then
                :
              else
                echo "ucc: keeping installed mrd ($DISK_MRD; ahead of daemon pin $DAEMON_ENGINE_PIN, target v$TARGET_VER pin ''${TARGET_MRD_PIN:-unknown})"
                export CCC_INSTALL_KEEP_ENGINE=1
              fi
            fi
          fi
        fi
      fi

      bash "$TMPSCRIPT"

      verify_install
      DAEMON_BIN=$(installed_daemon_path)
      INSTALLED=$(installed_daemon_release "$DAEMON_BIN")
      echo "ucc: v''${INSTALLED:-unknown} installed successfully"
    '';

  # paseo config.json rendered into the store from a consumer-supplied JSON with
  # the @UCC_BIN@ placeholder replaced by the user's ucc bin dir. Both platforms
  # then materialize a WRITABLE copy at ~/.paseo/config.json via a systemd
  # ExecStartPre install (paseo's onboard / config-save writeFileSync's that
  # path; a read-only store symlink would EROFS-crash it).
  #
  # LEGACY: used by consumers that still pass a static paseoConfigFile. New
  # consumers should use mkPaseoConfigGenScript (dynamic provider discovery).
  renderPaseoConfig =
    {
      name,
      uccBinDir,
      configFile,
    }:
    pkgs.writeText "paseo-config-${name}.json" (
      builtins.replaceStrings [ "@UCC_BIN@" ] [ uccBinDir ] (builtins.readFile configFile)
    );

  # --- Dynamic paseo config generation (provider discovery) ---
  #
  # Generates a script that discovers installed ucc-* wrappers at daemon start,
  # builds the agents.providers block (model presets auto-matched by profile
  # name prefix — glm* → glm catalog), merges with a nix-generated base config,
  # and writes ~/.paseo/config.json. Eliminates duplication between R2/DO profile
  # data and the static paseo JSON — the UCC installer (which syncs from the
  # worker DO) is the single source of truth for available profiles.
  #
  # Ordering: paseo-<user>.service must After/Requires ucc-update-<user>.service
  # so wrappers are guaranteed fresh when this script runs.
  mkPaseoConfigGenScript =
    {
      name,
      home,
      uccBinDir,
      baseConfigFile,
      defaultLauncher ? null, # null = "ucc-auto"; string = profile name e.g. "opus48"
      providerOverrides ? { }, # deep-merged into discovered providers
      profilePresets ? { }, # profile name → preset name (from modelPresets)
    }:
    let
      launcher = if defaultLauncher == null then "ucc-auto" else "ucc-${defaultLauncher}";
      launcherName = if defaultLauncher == null then "auto" else defaultLauncher;
      overridesJson = builtins.toJSON providerOverrides;
      resolvedPresets = builtins.mapAttrs (_: presetName: modelPresets.${presetName}) profilePresets;
      resolvedPresetsJson = builtins.toJSON resolvedPresets;
      paseoHome = "${home}/.paseo";
      # A discovered profile provider runs through this guard: paseo starts
      # every provider's command when its daemon starts and when a client asks
      # for the provider list, and a Claude subscription profile with no live
      # login on this host only opens a session that cannot authenticate. The
      # guard refuses (exit 78) a profile whose .env and settings.json set none
      # of ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN / ANTHROPIC_BASE_URL when:
      # - .credentials.json is absent,
      # - .credsync-dead.json exists (revoked/dead token), or
      # - .credentials.json carries empty accessToken and refreshToken.
      # Checked on each start, so a fresh login is picked up immediately.
      # macOS keeps the login in the Keychain: there only .credsync-dead.json
      # blocks launch.
      loginGuard = pkgs.writeShellScript "ucc-login-guard" ''
        w=$1
        n=''${w##*/ucc-}
        d=''${w%/bin/*}/profiles/$n
        if [ -d "$d" ] && ! ${pkgs.gnugrep}/bin/grep -qsE 'ANTHROPIC_(API_KEY|AUTH_TOKEN|BASE_URL)' "$d/.env" "$d/settings.json"; then
          if [ -e "$d/.credsync-dead.json" ]; then
            echo "ucc-login-guard: profile $n is marked dead (.credsync-dead.json)" >&2
            exit 78
          fi
          if [ "$(${pkgs.coreutils}/bin/uname -s)" != Darwin ]; then
            if [ ! -e "$d/.credentials.json" ]; then
              echo "ucc-login-guard: profile $n has no login on this host" >&2
              exit 78
            fi
            if ! ${pkgs.jq}/bin/jq -e '((.claudeAiOauth.accessToken // .accessToken // "") != "") or ((.claudeAiOauth.refreshToken // .refreshToken // "") != "")' "$d/.credentials.json" >/dev/null 2>&1; then
              echo "ucc-login-guard: profile $n has empty OAuth tokens" >&2
              exit 78
            fi
          fi
        fi
        exec "$@"
      '';
    in
    pkgs.writeShellScript "paseo-gen-config-${name}" ''
      set -euo pipefail

      UCC_BIN="${uccBinDir}"
      CONFIG="${paseoHome}/config.json"
      BASE="${baseConfigFile}"

      mkdir -p "${paseoHome}"

      # --- Build providers from discovered ucc-* wrappers ---
      PROVIDERS='{}'
      # provider id → the model ids its launcher accepts, pinned profiles only
      SERVED='{}'
      # A profile gets its .env on its first launch; until then its env is only
      # in the installer config, which that first launch writes the .env from.
      UNLAUNCHED=$(${pkgs.jq}/bin/jq -c '[.profiles[]? | select((.env.ANTHROPIC_MODEL // "") != "")
        | { (.name): "\(.env.ANTHROPIC_MODEL),\(.env.UCC_SERVES_MODELS // "")" }] | add // {}' \
        "''${UCC_BIN%/bin}/.installer-config.json" 2>/dev/null) || UNLAUNCHED='{}'

      # Default claude provider
      PROVIDERS=$(echo "$PROVIDERS" | ${pkgs.jq}/bin/jq --arg cmd "$UCC_BIN/${launcher}" \
        '. + { "claude": { "enabled": true, "command": [$cmd], "env": { "TERM": "xterm-256color" } } }')

      # Discover additional wrappers → extends claude
      # Only include actual profile launchers (comment line: "Launch Claude Code with … profile").
      # Skips utilities: ucc-*-cli, ucc-*-ip, ucc-source-*, ucc-sdk, ucc-cli, ucc-codexd.
      # Also skips individual Claude subscription (OAuth) profiles: Paseo's
      # provider-snapshot-manager runs 30-minute model discovery across every
      # enabled provider on every host, which would otherwise launch 19+
      # headless Claude Code sessions per account per hour across the fleet.
      # Claude subscription work uses the default "claude" (ucc-auto) provider;
      # explicit providerOverrides still work if a host pins one.
      UCC_PROFILES="''${UCC_BIN%/bin}/profiles"
      if [ -d "$UCC_BIN" ]; then
        for wrapper in "$UCC_BIN"/ucc-*; do
          [ -x "$wrapper" ] || continue
          rawname="''${wrapper##*/ucc-}"
          wname="$rawname"
          # paseo requires provider IDs matching /^[a-z][a-z0-9-]*$/. Lowercase
          # + underscores->hyphens, then SKIP anything still invalid. A single
          # bad id (e.g. a stray path-derived profile "Users" -> "Users") makes
          # paseo reject the ENTIRE config.json, bricking the daemon — drop the
          # offender instead of letting it poison every other provider.
          wname=$(echo "$wname" | ${pkgs.coreutils}/bin/tr 'A-Z_' 'a-z-')
          if ! echo "$wname" | ${pkgs.gnugrep}/bin/grep -qE '^[a-z][a-z0-9-]*$'; then
            echo "paseo-gen-config: skipping invalid provider id '$wname' (from $wrapper)" >&2
            continue
          fi

          # Skip built-ins and the default launcher itself
          case "$wname" in
            auto|random|codex|${launcherName}) continue ;;
          esac

          # Only profile launchers — verified by the header comment the installer writes
          if ! ${pkgs.gnused}/bin/sed -n '2p' "$wrapper" | ${pkgs.gnugrep}/bin/grep -q "Launch Claude Code with"; then
            continue
          fi

          # Skip individual Claude subscription (OAuth) profiles — keep only
          # third-party / gateway profiles (those setting ANTHROPIC_BASE_URL /
          # ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN).
          pdir="$UCC_PROFILES/$rawname"
          if [ -d "$pdir" ] && ! ${pkgs.gnugrep}/bin/grep -qsE 'ANTHROPIC_(API_KEY|AUTH_TOKEN|BASE_URL)' "$pdir/.env" "$pdir/settings.json"; then
            continue
          fi

          PROVIDERS=$(echo "$PROVIDERS" | ${pkgs.jq}/bin/jq \
            --arg n "$wname" --arg guard "${loginGuard}" --arg cmd "$wrapper" \
            '. + { ($n): { "extends": "claude", "label": $n, "command": [$guard, $cmd] } }')

          # What the launcher accepts as --model (ucc config/launch.mjs § Pin):
          # ANTHROPIC_MODEL and the comma-separated UCC_SERVES_MODELS, compared
          # case-sensitively, so the ids are offered as the profile spells them.
          # Read by sourcing .env, as the wrapper does. No ANTHROPIC_MODEL = no
          # pin: the profile keeps its catalog.
          if [ ! -e "$pdir/.env" ]; then
            served=$(echo "$UNLAUNCHED" | ${pkgs.jq}/bin/jq -r --arg n "$rawname" '.[$n] // ""')
          else served=$(
            set +eu
            unset ANTHROPIC_MODEL UCC_SERVES_MODELS
            . "$pdir/.env" >/dev/null 2>&1
            [ -n "''${ANTHROPIC_MODEL:-}" ] && printf '%s,%s' "$ANTHROPIC_MODEL" "''${UCC_SERVES_MODELS:-}"
            exit 0
          ); fi
          if [ -n "$served" ]; then
            SERVED=$(echo "$SERVED" | ${pkgs.jq}/bin/jq --arg n "$wname" --arg ids "$served" '
              . + { ($n): ($ids | split(",") | map(gsub("^\\s+|\\s+$"; "")) | map(select(. != ""))
                | reduce .[] as $id ([]; if index([$id]) then . else . + [$id] end)) }')
          fi
        done
      fi

      # Static built-in providers
      PROVIDERS=$(echo "$PROVIDERS" | ${pkgs.jq}/bin/jq '. + {
        "codex": { "enabled": true },
        "copilot": { "enabled": false },
        "opencode": { "enabled": false },
        "pi": { "enabled": false }
      }')

      # Auto-match model presets by profile-name prefix or hyphen segment:
      # profiles are named <model-family>-<provider-suffix> (glm-zai, glm52-zai,
      # glm-vol, …) or <family>-<router>-<user> (glm-zenmux-zt), and preset keys
      # are model families OR routers. A preset key matches when the provider id
      # starts with it or contains it as a hyphen-bounded segment; the LONGEST
      # matching key wins, so glm-zenmux-zt gets the zenmux catalog
      # (vendor-prefixed ids the router expects), not the ZAI glm one. Provider
      # fields win over the preset (command/extends stay), and the preset's
      # label is dropped — five glm-* providers must not all read "ZAI (GLM)".
      # Explicit profilePresets below still overrides (preset-wins, incl. label).
      AUTO_PRESETS='${builtins.toJSON modelPresets}'
      PROVIDERS=$(echo "$PROVIDERS" | ${pkgs.jq}/bin/jq --argjson auto "$AUTO_PRESETS" '
        . as $base | reduce keys[] as $k ($base;
          ($auto | to_entries | map(select(.key as $p
            | ($k | startswith($p)) or ($k | contains("-" + $p + "-")) or ($k | endswith("-" + $p))))
           | sort_by(.key | length) | last) as $m
          | if $m then .[$k] = (($m.value | del(.label)) * .[$k]) else . end
        )')

      # Apply model presets to matching discovered profiles
      PRESETS='${resolvedPresetsJson}'
      if [ "$PRESETS" != "{}" ]; then
        PROVIDERS=$(echo "$PROVIDERS" | ${pkgs.jq}/bin/jq --argjson presets "$PRESETS" '
          . as $base | $presets | to_entries | reduce .[] as $e ($base;
            if .[$e.key] then .[$e.key] = (.[$e.key] * $e.value)
            else . end
          )')
      fi

      # A pinned profile offers exactly what its launcher accepts, the pin first
      # and default (paseo starts the default, else the first entry).
      PROVIDERS=$(echo "$PROVIDERS" | ${pkgs.jq}/bin/jq --argjson served "$SERVED" --argjson catalogs "$AUTO_PRESETS" '
        ([$catalogs[].models[] | { (.id): .label }] | add) as $labels
        | reduce ($served | to_entries[]) as $e (.;
          .[$e.key].models = [$e.value | to_entries[]
            | { id: .value, label: ($labels[.value] // .value) } + (if .key == 0 then { isDefault: true } else {} end)])')

      # Apply per-provider overrides (deep merge)
      OVERRIDES='${overridesJson}'
      if [ "$OVERRIDES" != "{}" ] && [ "$OVERRIDES" != "null" ]; then
        PROVIDERS=$(echo "$PROVIDERS" | ${pkgs.jq}/bin/jq --argjson ov "$OVERRIDES" '
          . as $base | $ov | to_entries | reduce .[] as $e ($base;
            if .[$e.key] then .[$e.key] = (.[$e.key] * $e.value)
            else .[$e.key] = $e.value end
          )')
      fi

      # Merge base config + providers → final config.json. Written to a temp
      # file and renamed into place: the regen also runs beside a live daemon
      # (mkPaseoConfigApplyScript), which must never read a half-written file;
      # the rename also replaces a stale symlink rather than writing through it.
      TMP="$CONFIG.tmp.$$"
      ${pkgs.jq}/bin/jq --argjson providers "$PROVIDERS" \
        '.agents.providers = $providers' "$BASE" > "$TMP"
      chmod 0600 "$TMP"
      ${pkgs.coreutils}/bin/mv -f "$TMP" "$CONFIG"
      echo "paseo-gen-config: $(echo "$PROVIDERS" | ${pkgs.jq}/bin/jq 'length') provider(s)"
    '';

  # --- Apply a config change to a running daemon (the switch path) ---
  #
  # The daemon unit regenerates config.json only in its ExecStartPre, and it is
  # restartIfChanged=false (a restart kills its agents), so a switch alone never
  # lands a new config. This script is the ExecStart of a oneshot unit that
  # embeds the regen command: any config change changes the unit, the switch
  # re-runs it, and it regenerates config.json, then asks a running daemon to
  # re-read it (`paseo daemon reload` over the daemon's local credential; no
  # restart, agents untouched). Paths the daemon cannot apply live (listen,
  # relay endpoint, …) come back as restartRequiredPaths and apply on the next
  # deliberate restart. A daemon that is not running reads the file at start.
  # A failed regen fails the unit; a failed reload only warns: the file is on
  # disk and the next start applies it.
  mkPaseoConfigApplyScript =
    {
      name,
      paseoHome,
      regen, # shell command that writes config.json atomically
      paseoPackage,
      daemonUnit,
      systemctl,
    }:
    pkgs.writeShellScript "paseo-apply-config-${name}" ''
      set -euo pipefail
      ${regen}
      if ! ${systemctl} is-active --quiet ${daemonUnit}; then
        echo "paseo-apply-config: ${daemonUnit} not running; config.json applies at its start"
        exit 0
      fi
      if out=$(${pkgs.coreutils}/bin/env -u PASEO_PASSWORD ${paseoPackage}/bin/paseo daemon reload --home ${paseoHome} --json 2>&1); then
        echo "paseo-apply-config: reloaded: $(echo "$out" | ${pkgs.jq}/bin/jq -c '{appliedPaths, restartRequiredPaths, overrideControlledPaths}' 2>/dev/null || echo "$out")"
      else
        echo "paseo-apply-config: WARNING reload failed; config.json is on disk and applies on the next restart of ${daemonUnit}: $out" >&2
      fi
    '';

  # Generate the static base config JSON (everything except agents.providers).
  # Providers are filled at runtime by mkPaseoConfigGenScript.
  mkPaseoBaseConfig =
    {
      name,
      listen ? "127.0.0.1:6767",
      relay ? { endpoint = "paseo-relay.innopals.com:443"; useTls = true; },
      features ? { dictation = { enabled = false; }; voiceMode = { enabled = false; }; },
      browserTools ? { enabled = false; },
      enableTerminalAgentHooks ? false,
      autoArchiveAfterMerge ? false,
      authPasswordHash ? null,
      appendSystemPrompt ? "",
    }:
    pkgs.writeText "paseo-base-${name}.json" (builtins.toJSON {
      version = 1;
      daemon = {
        inherit listen;
        inherit relay;
        inherit browserTools enableTerminalAgentHooks;
        mcp = { injectIntoAgents = true; };
        inherit autoArchiveAfterMerge;
        inherit appendSystemPrompt;
        cors = { allowedOrigins = [ "https://app.paseo.sh" ]; };
      } // pkgs.lib.optionalAttrs (authPasswordHash != null) {
        auth = { password = authPasswordHash; };
      };
      app = { baseUrl = "https://app.paseo.sh"; };
      agents = { providers = { }; };
      inherit features;
    });

  # Shared paseoConfig submodule options — ONE schema for all three platform
  # modules (paseo.nixos.nix, paseo.sm.nix, paseo.nix HM). Fields map 1:1 onto
  # mkPaseoBaseConfig (daemon block) + mkPaseoConfigGenScript (providers).
  paseoConfigOptions = lib: {
    listen = lib.mkOption {
      type = lib.types.str;
      default = "127.0.0.1:6767";
      description = "daemon.listen address:port.";
    };
    relay = lib.mkOption {
      type = lib.types.attrsOf lib.types.anything;
      default = { endpoint = "paseo-relay.innopals.com:443"; useTls = true; };
      description = "Relay config (endpoint, useTls, enabled).";
    };
    autoArchiveAfterMerge = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "daemon.autoArchiveAfterMerge (auto-archive worktree agents once their PR merges).";
    };
    appendSystemPrompt = lib.mkOption {
      type = lib.types.str;
      default = "";
      description = ''
        daemon.appendSystemPrompt — text every agent the daemon starts gets
        appended to its system prompt, whatever the provider (codex receives
        it as developerInstructions, claude as --append-system-prompt).
        The place for host rules a seat without a hook plane cannot get any
        other way: where its working folder is, what /tmp is for, how much
        of the box it may take.
      '';
    };
    authPasswordHash = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = ''
        daemon.auth.password — bcrypt hash ($2a/$2b/$2y, cost 12) of the
        daemon password. Required when listen is non-loopback. Generate:
        htpasswd -nbBC 12 "" '<password>' | cut -d: -f2. null = no auth.
      '';
    };
    defaultLauncher = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = ''
        Profile name for the default claude provider. null = ucc-auto.
        E.g. "opus48" → command is ucc-opus48, and that wrapper is
        excluded from the auto-discovered extra providers.
      '';
    };
    features = lib.mkOption {
      type = lib.types.attrsOf lib.types.anything;
      default = { dictation = { enabled = false; }; voiceMode = { enabled = false; }; };
      description = "Feature flags (dictation, voiceMode).";
    };
    browserTools = lib.mkOption {
      type = lib.types.attrsOf lib.types.anything;
      default = { enabled = false; };
      description = "daemon.browserTools (agent browser automation).";
    };
    enableTerminalAgentHooks = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "daemon.enableTerminalAgentHooks (hooks for terminal-launched agents).";
    };
    providerOverrides = lib.mkOption {
      type = lib.types.attrsOf lib.types.anything;
      default = { };
      example = { glm = { additionalModels = [{ id = "glm-5.1"; label = "glm-5.1"; }]; }; };
      description = ''
        Per-provider overrides deep-merged onto discovered providers.
        Use for additionalModels, custom labels, or force-enabling a
        provider the scan would otherwise skip.
      '';
    };
    profilePresets = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      example = { zai = "glm"; qwen = "qwen"; };
      description = ''
        Maps discovered profile names to model presets (agentLib.modelPresets).
        When ucc-<name> is discovered and <name> has a preset, the preset's
        model catalog (models, label, disallowedTools) is merged in.
      '';
    };
  };
}
