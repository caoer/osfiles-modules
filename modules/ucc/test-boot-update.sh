#!/usr/bin/env bash
# modules/ucc/test-boot-update.sh — automated test suite for mkInstallerScript
# in modules/ucc/lib.nix (the boot ucc-update-<user> script).
#
# Extracts the real mkInstallerScript shell text from modules/ucc/lib.nix,
# substitutes the Nix paths for a temp home/bin/secret fixture, and executes it
# against stubbed curl, cccd/ccc-statusd, mrd and node binaries.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
LIB_NIX="$SCRIPT_DIR/lib.nix"

SCRATCH_ROOT="${SCRATCH_DIR:-${XDG_RUNTIME_DIR:-${HOME}/.cache}/ucc-boot-update-test-$$}"
mkdir -p "$SCRATCH_ROOT"
WORK_DIR="$(mktemp -d "${SCRATCH_ROOT%/}/run.XXXXXX")"
trap 'rm -rf "$WORK_DIR"' EXIT

PASS_COUNT=0
pass() {
  PASS_COUNT=$((PASS_COUNT + 1))
  printf 'PASS [%02d]: %s\n' "$PASS_COUNT" "$1"
}
fail() {
  printf 'FAIL: %s\n' "$1" >&2
  exit 1
}
assert_eq() {
  local got="$1" want="$2" label="$3"
  if [ "$got" != "$want" ]; then
    fail "$label: got='$got' want='$want'"
  fi
}
assert_contains() {
  local hay="$1" needle="$2" label="$3"
  case "$hay" in
    *"$needle"*) ;;
    *) fail "$label: expected substring '$needle' in:\n$hay" ;;
  esac
}

if command -v nix-instantiate >/dev/null 2>&1; then
  for f in "$LIB_NIX" "$SCRIPT_DIR/ucc.nixos.nix" "$SCRIPT_DIR/ucc.sm.nix"; do
    nix-instantiate --parse "$f" >/dev/null || fail "nix-instantiate --parse $(basename "$f") failed"
  done
  pass "nix-instantiate --parse lib.nix, ucc.nixos.nix, ucc.sm.nix clean"
fi

# Extract the real mkInstallerScript body from modules/ucc/lib.nix.
extract_script() {
  local home="$1" tok="$2" pw="$3" out="$4" curlhome="${5:-$WORK_DIR/default-curl-home}"
  mkdir -p "$curlhome"
  # Extract defaultCurlHome .curlrc content if defined in lib.nix.
  awk '
    /defaultCurlHome = pkgs\.writeTextDir "\.curlrc" \x27\x27/ { f=1; next }
    f && /^      \x27\x27;$/ { exit }
    f { sub(/^        /, ""); print }
  ' "$LIB_NIX" > "$curlhome/.curlrc"
  awk '
    /pkgs\.writeShellScript "ucc-update-\$\{name\}" \x27\x27/ { f=1; next }
    f && /^    \x27\x27;$/ { exit }
    f { print }
  ' "$LIB_NIX" \
  | sed -e 's/^      //' \
        -e "s|\${tokenSecretPath}|$tok|g" \
        -e "s|\${passwordSecretPath}|$pw|g" \
        -e "s|\${home}|$home|g" \
        -e "s|\${localBin}|$home/.local/bin|g" \
        -e "s|\${uccShare}|$home/.local/share/ucc/shared|g" \
        -e "s|\${uccUser}|zitao|g" \
        -e "s|\${installerOrigin}|https://get-ucc.sui.pics|g" \
        -e "s|\${installerBaseUrl}|https://get-ucc.sui.pics/installer|g" \
        -e "s|\${defaultCurlHome}|$curlhome|g" \
        -e "s|\${pkgs\.jq}/bin/jq|$(command -v jq)|g" \
        -e "s|''\\\${|\${|g" \
  > "$out"
  [ -s "$out" ] || fail "failed to extract mkInstallerScript from $LIB_NIX"
  chmod +x "$out"
  bash -n "$out" || fail "extracted mkInstallerScript failed bash -n"
}

# Run a scenario with stubbed binaries and curl.
# Args: name disk_daemon_ver disk_engine_pin disk_mrd_sha wire_release fallback_script_ver extra_setup
run_case() {
  local name="$1" disk_ver="$2" engine_pin="$3" mrd_sha="$4" wire_rel="$5" script_ver="$6" extra="${7:-}"
  local dir="$WORK_DIR/$name"
  local home="$dir/home"
  local stubbin="$dir/stubbin"
  mkdir -p "$home/.local/bin" "$home/.local/share/ucc/shared/node/bin" "$stubbin" "$dir/tmp"

  printf 'tok-test\n' > "$dir/token"
  printf 'pw-test\n' > "$dir/password"

  # Stub node
  cat > "$home/.local/share/ucc/shared/node/bin/node" <<'EOF'
#!/usr/bin/env bash
echo "v24.7.0"
EOF
  chmod +x "$home/.local/share/ucc/shared/node/bin/node"

  # Stub installed cccd + ccc-statusd symlink when disk_ver != NONE
  if [ "$disk_ver" != "NONE" ]; then
    cat > "$home/.local/bin/cccd" <<EOF
#!/usr/bin/env bash
if [ "\${1:-}" = "version" ] && [ "\${2:-}" = "--json" ]; then
  printf '{"daemon_version":"%s","git_describe":"%s","engine_version":"%s"}\n' "$disk_ver" "$disk_ver" "$engine_pin"
  exit 0
fi
printf 'ccc-statusd version %s (deadbeef) (compatible with Claude Code 2.1.337)\n' "$disk_ver"
EOF
    chmod +x "$home/.local/bin/cccd"
    ln -sfn cccd "$home/.local/bin/ccc-statusd"
  fi

  # Stub installed mrd when mrd_sha != NONE
  if [ "$mrd_sha" != "NONE" ]; then
    cat > "$home/.local/bin/mrd" <<EOF
#!/usr/bin/env bash
printf 'mrd 1.2.0 (git %s)\n' "$mrd_sha"
EOF
    chmod +x "$home/.local/bin/mrd"
  fi

  # Stub curl: handles /w/release and installer download; records calls.
  : > "$dir/curl.log"
  : > "$dir/installer-ran.log"
  cat > "$stubbin/curl" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$dir/curl.log"
out=""
url=""
while [ "\$#" -gt 0 ]; do
  case "\$1" in
    -o) out="\$2"; shift 2 ;;
    -H|-G|--max-time|--data-urlencode)
      if [ "\$1" = "-G" ]; then shift; else shift 2; fi ;;
    http://*|https://*) url="\$1"; shift ;;
    *) shift ;;
  esac
done
case "\$url" in
  */w/release*)
    if [ "$wire_rel" = "ERR" ]; then exit 22; fi
    if [ "$wire_rel" = "NULL" ]; then printf '{"release":null}\n'; exit 0; fi
    printf '{"release":"%s"}\n' "$wire_rel"
    exit 0
    ;;
  *)
    cat > "\$out" <<INNER
#!/usr/bin/env bash
DAEMON_VERSION="\\\${CCC_INSTALL_DAEMON_VERSION:-$script_ver}"
printf 'RAN url=%s daemon=%s keep_engine=%s\n' "\$url" "\\\$DAEMON_VERSION" "\\\${CCC_INSTALL_KEEP_ENGINE:-0}" >> "$dir/installer-ran.log"
if [ ! -x "$home/.local/bin/ccc-statusd" ]; then
  cat > "$home/.local/bin/cccd" <<'FRESH'
#!/usr/bin/env bash
printf 'ccc-statusd version $script_ver (deadbeef) (compatible with Claude Code 2.1.337)\n'
FRESH
  chmod +x "$home/.local/bin/cccd"
  ln -sfn cccd "$home/.local/bin/ccc-statusd"
fi
INNER
    exit 0
    ;;
esac
EOF
  chmod +x "$stubbin/curl"

  if [ -n "$extra" ]; then
    eval "$extra"
  fi

  extract_script "$home" "$dir/token" "$dir/password" "$dir/ucc-update.sh"

  local rc=0
  HOME="$home" TMPDIR="$dir/tmp" \
    MRD_REPO="${MRD_REPO_OVERRIDE:-$dir/no-mrd-repo}" \
    STATUSD_REPO="${STATUSD_REPO_OVERRIDE:-$dir/no-statusd-repo}" \
    PATH="$stubbin:$PATH" \
    bash "$dir/ucc-update.sh" >"$dir/stdout.log" 2>"$dir/stderr.log" || rc=$?
  printf '%s\n' "$rc" > "$dir/rc"
}

# T1: Disk ahead of ring release (1.12.452 vs v1.12.451) -> MUST NOT run installer
run_case t1_ahead "1.12.452" "da0a098c" "da0a098c" "v1.12.451" "1.12.451"
assert_eq "$(cat "$WORK_DIR/t1_ahead/rc")" "0" "T1 exit code"
assert_eq "$(wc -l < "$WORK_DIR/t1_ahead/installer-ran.log" | tr -d ' ')" "0" "T1 installer must NOT run when disk is ahead of ring"
if grep -q '/pin/v1.12.451/installer' "$WORK_DIR/t1_ahead/curl.log"; then
  fail "T1 must not even fetch older ring installer"
fi
pass "T1: disk 1.12.452 ahead of ring v1.12.451 -> skipped without fetching or running installer"

# T2: Disk dev build past tag (1.12.451-3-gabcdef0) vs ring v1.12.451 -> MUST NOT run installer
run_case t2_dev_ahead "1.12.451-3-gabcdef0" "da0a098c" "da0a098c" "v1.12.451" "1.12.451"
assert_eq "$(cat "$WORK_DIR/t2_dev_ahead/rc")" "0" "T2 exit code"
assert_eq "$(wc -l < "$WORK_DIR/t2_dev_ahead/installer-ran.log" | tr -d ' ')" "0" "T2 dev build past tag must NOT downgrade to bare tag"
pass "T2: disk dev build 1.12.451-3-gabcdef0 ahead of ring v1.12.451 -> skipped"

# T3: /w/release errors/null (fallback to /installer) whose rendered script is older (1.12.451 < 1.12.453) -> MUST NOT execute installer
run_case t3_fallback_older "1.12.453" "da0a098c" "da0a098c" "ERR" "1.12.451"
assert_eq "$(cat "$WORK_DIR/t3_fallback_older/rc")" "0" "T3 exit code"
assert_eq "$(wc -l < "$WORK_DIR/t3_fallback_older/installer-ran.log" | tr -d ' ')" "0" "T3 /installer fallback with older DAEMON_VERSION must NOT run"
pass "T3: /w/release error fallback to /installer carrying older 1.12.451 vs disk 1.12.453 -> skipped before bash"

# T4: Disk behind ring release (1.12.451 vs v1.12.452) -> installs normally without KEEP_ENGINE
run_case t4_behind "1.12.451" "26798321" "26798321" "v1.12.452" "1.12.452"
assert_eq "$(cat "$WORK_DIR/t4_behind/rc")" "0" "T4 exit code"
assert_contains "$(cat "$WORK_DIR/t4_behind/installer-ran.log")" "daemon=1.12.452 keep_engine=0" "T4 newer ring release installs normally"
pass "T4: disk 1.12.451 behind ring v1.12.452 -> installs v1.12.452 normally"

# T5: Equal release (1.12.451 == v1.12.451) with matching paired mrd -> installs normally without KEEP_ENGINE
run_case t5_equal_same_mrd "1.12.451" "26798321" "26798321" "v1.12.451" "1.12.451"
assert_eq "$(cat "$WORK_DIR/t5_equal_same_mrd/rc")" "0" "T5 exit code"
assert_contains "$(cat "$WORK_DIR/t5_equal_same_mrd/installer-ran.log")" "daemon=1.12.451 keep_engine=0" "T5 equal release with matching mrd runs normally"
pass "T5: equal release 1.12.451 with paired mrd -> runs normally (keep_engine=0)"

# T6: Equal release (1.12.451 == v1.12.451) with NEWER/different mrd on disk -> runs with CCC_INSTALL_KEEP_ENGINE=1
run_case t6_equal_newer_mrd "1.12.451" "26798321" "da0a098c" "v1.12.451" "1.12.451"
assert_eq "$(cat "$WORK_DIR/t6_equal_newer_mrd/rc")" "0" "T6 exit code"
assert_contains "$(cat "$WORK_DIR/t6_equal_newer_mrd/installer-ran.log")" "daemon=1.12.451 keep_engine=1" "T6 equal release with newer mrd must keep engine"
pass "T6: equal release 1.12.451 with newer mrd on disk -> keeps engine (CCC_INSTALL_KEEP_ENGINE=1)"

# T7: Equal release with different mrd BUT .mrd.new staged (deferred swap) -> does NOT set KEEP_ENGINE
run_case t7_equal_staged_mrd "1.12.451" "26798321" "old11111" "v1.12.451" "1.12.451" 'touch "$home/.local/bin/.mrd.new"'
assert_eq "$(cat "$WORK_DIR/t7_equal_staged_mrd/rc")" "0" "T7 exit code"
assert_contains "$(cat "$WORK_DIR/t7_equal_staged_mrd/installer-ran.log")" "daemon=1.12.451 keep_engine=0" "T7 staged .mrd.new lets installer finish swap"
pass "T7: equal release with staged .mrd.new -> allows engine swap (keep_engine=0)"

# T8: Fresh host (no cccd on disk) -> installs ring release normally
run_case t8_fresh "NONE" "" "NONE" "v1.12.451" "1.12.451"
assert_eq "$(cat "$WORK_DIR/t8_fresh/rc")" "0" "T8 exit code"
assert_contains "$(cat "$WORK_DIR/t8_fresh/installer-ran.log")" "daemon=1.12.451 keep_engine=0" "T8 fresh host installs normally"
pass "T8: fresh host with no cccd -> installs ring release normally"

# T9: Unstamped dev build (ccc-statusd version dev ... Claude Code 2.1.337) -> must NOT read 2.1.337 as daemon version
run_case t9_unstamped_dev "dev" "" "26798321" "v1.12.451" "1.12.451"
assert_eq "$(cat "$WORK_DIR/t9_unstamped_dev/rc")" "0" "T9 exit code"
assert_contains "$(cat "$WORK_DIR/t9_unstamped_dev/installer-ran.log")" "daemon=1.12.451 keep_engine=0" "T9 unstamped dev must not read Claude Code 2.1.337 as daemon version"
pass "T9: unstamped dev build does not mistake Claude Code 2.1.337 for daemon version"

# T10: Multi-digit semver (1.12.10 ahead of v1.12.9 -> skips; 1.12.9 behind v1.12.10 -> installs)
run_case t10a_semver_ahead "1.12.10" "aaa" "aaa" "v1.12.9" "1.12.9"
assert_eq "$(wc -l < "$WORK_DIR/t10a_semver_ahead/installer-ran.log" | tr -d ' ')" "0" "T10a 1.12.10 ahead of 1.12.9"
run_case t10b_semver_behind "1.12.9" "aaa" "aaa" "v1.12.10" "1.12.10"
assert_contains "$(cat "$WORK_DIR/t10b_semver_behind/installer-ran.log")" "daemon=1.12.10 keep_engine=0" "T10b 1.12.9 behind 1.12.10"
pass "T10: numeric semver comparison handles 1.12.10 vs 1.12.9 cleanly"

# T11: Local meridian-rs git checkout proves disk mrd older -> allows upgrade; newer -> keeps engine
MRD_GIT="$WORK_DIR/fake-mrd-git"
git init -q "$MRD_GIT"
git -C "$MRD_GIT" config user.email test@example.com
git -C "$MRD_GIT" config user.name test
echo 1 > "$MRD_GIT/a"; git -C "$MRD_GIT" add a; git -C "$MRD_GIT" commit -q -m old
OLD_SHA="$(git -C "$MRD_GIT" rev-parse HEAD)"
echo 2 > "$MRD_GIT/a"; git -C "$MRD_GIT" add a; git -C "$MRD_GIT" commit -q -m pin
PIN_SHA="$(git -C "$MRD_GIT" rev-parse HEAD)"
echo 3 > "$MRD_GIT/a"; git -C "$MRD_GIT" add a; git -C "$MRD_GIT" commit -q -m new
NEW_SHA="$(git -C "$MRD_GIT" rev-parse HEAD)"

MRD_REPO_OVERRIDE="$MRD_GIT" run_case t11a_mrd_git_older "1.12.451" "$PIN_SHA" "$OLD_SHA" "v1.12.451" "1.12.451"
assert_contains "$(cat "$WORK_DIR/t11a_mrd_git_older/installer-ran.log")" "daemon=1.12.451 keep_engine=0" "T11a git-proven older mrd upgrades"

MRD_REPO_OVERRIDE="$MRD_GIT" run_case t11b_mrd_git_newer "1.12.451" "$PIN_SHA" "$NEW_SHA" "v1.12.451" "1.12.451"
assert_contains "$(cat "$WORK_DIR/t11b_mrd_git_newer/installer-ran.log")" "daemon=1.12.451 keep_engine=1" "T11b git-proven newer mrd stays"
pass "T11: local meridian-rs git ancestry upgrades proven-older mrd and keeps proven-newer mrd"

# T12: Ring release NEWER than disk daemon while desk runs a newer mrd than
# that release carries -> keep engine unless the release's own engine is newer.
MRD_GIT2="$WORK_DIR/fake-mrd-git2"
git init -q "$MRD_GIT2"
git -C "$MRD_GIT2" config user.email test@example.com
git -C "$MRD_GIT2" config user.name test
echo 0 > "$MRD_GIT2/a"; git -C "$MRD_GIT2" add a; git -C "$MRD_GIT2" commit -q -m m0
M_OLD="$(git -C "$MRD_GIT2" rev-parse HEAD)"
echo 1 > "$MRD_GIT2/a"; git -C "$MRD_GIT2" add a; git -C "$MRD_GIT2" commit -q -m m1
M_451="$(git -C "$MRD_GIT2" rev-parse HEAD)"
echo 2 > "$MRD_GIT2/a"; git -C "$MRD_GIT2" add a; git -C "$MRD_GIT2" commit -q -m m2
M_MID="$(git -C "$MRD_GIT2" rev-parse HEAD)"
echo 3 > "$MRD_GIT2/a"; git -C "$MRD_GIT2" add a; git -C "$MRD_GIT2" commit -q -m m3
M_452="$(git -C "$MRD_GIT2" rev-parse HEAD)"
echo 4 > "$MRD_GIT2/a"; git -C "$MRD_GIT2" add a; git -C "$MRD_GIT2" commit -q -m m4
M_454="$(git -C "$MRD_GIT2" rev-parse HEAD)"

STATUSD_GIT="$WORK_DIR/fake-statusd-git"
git init -q "$STATUSD_GIT"
git -C "$STATUSD_GIT" config user.email test@example.com
git -C "$STATUSD_GIT" config user.name test
printf 'MRD_COMMIT=%s\n' "$M_451" > "$STATUSD_GIT/.mrd-pin"
git -C "$STATUSD_GIT" add .mrd-pin; git -C "$STATUSD_GIT" commit -q -m v1.12.451; git -C "$STATUSD_GIT" tag v1.12.451
printf 'MRD_COMMIT=%s\n' "$M_452" > "$STATUSD_GIT/.mrd-pin"
git -C "$STATUSD_GIT" add .mrd-pin; git -C "$STATUSD_GIT" commit -q -m v1.12.452; git -C "$STATUSD_GIT" tag v1.12.452

# T12a: disk 1.12.451 + mrd M_454 (newer than v1.12.452's M_452) -> keep engine!
MRD_REPO_OVERRIDE="$MRD_GIT2" STATUSD_REPO_OVERRIDE="$STATUSD_GIT" \
  run_case t12a_newer_ring_disk_mrd_newer "1.12.451" "$M_451" "$M_454" "v1.12.452" "1.12.452"
assert_contains "$(cat "$WORK_DIR/t12a_newer_ring_disk_mrd_newer/installer-ran.log")" "daemon=1.12.452 keep_engine=1" "T12a newer ring must keep even-newer disk mrd"

# T12b: disk 1.12.451 + mrd M_MID (between M_451 and M_452) -> release's M_452 is newer -> upgrade!
MRD_REPO_OVERRIDE="$MRD_GIT2" STATUSD_REPO_OVERRIDE="$STATUSD_GIT" \
  run_case t12b_newer_ring_release_mrd_newer "1.12.451" "$M_451" "$M_MID" "v1.12.452" "1.12.452"
assert_contains "$(cat "$WORK_DIR/t12b_newer_ring_release_mrd_newer/installer-ran.log")" "daemon=1.12.452 keep_engine=0" "T12b release mrd newer than disk mrd upgrades"

# T12c: disk 1.12.451 + mrd M_454 (proven newer than M_451), target tag v1.12.453 missing from local statusd -> keep engine!
MRD_REPO_OVERRIDE="$MRD_GIT2" STATUSD_REPO_OVERRIDE="$STATUSD_GIT" \
  run_case t12c_newer_ring_unknown_target_pin "1.12.451" "$M_451" "$M_454" "v1.12.453" "1.12.453"
assert_contains "$(cat "$WORK_DIR/t12c_newer_ring_unknown_target_pin/installer-ran.log")" "daemon=1.12.453 keep_engine=1" "T12c disk mrd proven ahead of daemon pin kept when target pin unverified"

# T12d: disk 1.12.451 + mrd M_OLD (proven older than M_451) -> upgrade!
MRD_REPO_OVERRIDE="$MRD_GIT2" STATUSD_REPO_OVERRIDE="$STATUSD_GIT" \
  run_case t12d_newer_ring_disk_mrd_older "1.12.451" "$M_451" "$M_OLD" "v1.12.452" "1.12.452"
assert_contains "$(cat "$WORK_DIR/t12d_newer_ring_disk_mrd_older/installer-ran.log")" "daemon=1.12.452 keep_engine=0" "T12d disk mrd older than daemon pin upgrades"
pass "T12: newer ring release keeps newer disk mrd and upgrades when release mrd is newer"

# T13: Boot curl retry (curl exit 35 TLS reset + CURL_HOME for downloaded installer).
# Verifies both:
#   (a) mkInstallerScript exports CURL_HOME (with retry-all-errors + timeouts)
#       and passes --retry / --retry-delay / --retry-all-errors on its own
#       /w/release and installer-fetch curls;
#   (b) real curl with those exact retry flags recovers from a real curl exit 35
#       (TCP RST during TLS handshake) on attempt 1 and succeeds on attempt 2.
T13_DIR="$WORK_DIR/t13_curl_retry"
mkdir -p "$T13_DIR"
extract_script "$T13_DIR/home" "$T13_DIR/tok" "$T13_DIR/pw" "$T13_DIR/ucc-update.sh" "$T13_DIR/curlhome"
assert_contains "$(cat "$T13_DIR/curlhome/.curlrc")" "retry-all-errors" "T13a defaultCurlHome .curlrc must set retry-all-errors"
assert_contains "$(cat "$T13_DIR/curlhome/.curlrc")" "connect-timeout" "T13a defaultCurlHome .curlrc must set connect-timeout"
assert_contains "$(cat "$T13_DIR/ucc-update.sh")" "export CURL_HOME=" "T13a mkInstallerScript must export CURL_HOME"

# Assert stubbed curl saw --retry and --retry-all-errors on both /w/release and installer fetch.
assert_contains "$(grep '/w/release' "$WORK_DIR/t4_behind/curl.log")" "--retry-all-errors" "T13a /w/release curl must pass --retry-all-errors"
assert_contains "$(grep '/pin/v1.12.452/installer' "$WORK_DIR/t4_behind/curl.log")" "--retry-all-errors" "T13a installer fetch curl must pass --retry-all-errors"
assert_contains "$(grep '/pin/v1.12.452/installer' "$WORK_DIR/t4_behind/curl.log")" "--retry " "T13a installer fetch curl must pass --retry"

if command -v openssl >/dev/null 2>&1 && command -v python3 >/dev/null 2>&1 && command -v curl >/dev/null 2>&1; then
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
    -keyout "$T13_DIR/key.pem" -out "$T13_DIR/cert.pem" \
    -days 1 -subj "/CN=127.0.0.1" -addext "subjectAltName=IP:127.0.0.1" >/dev/null 2>&1
  python3 - "$T13_DIR/cert.pem" "$T13_DIR/key.pem" "$T13_DIR/port" "$T13_DIR/hits" <<'PY' &
import os, socket, ssl, struct, sys

cert, key, port_file, hits_file = sys.argv[1:5]
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(cert, key)
srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", 0))
srv.listen(8)
srv.settimeout(15)
with open(port_file + ".tmp", "w") as f:
    f.write(str(srv.getsockname()[1]))
os.replace(port_file + ".tmp", port_file)

# Connection 1: control (no retry) -> RST during TLS handshake -> real curl exit 35.
# Connection 2: retry attempt 1 -> RST during TLS handshake -> curl exit 35.
# Connection 3: retry attempt 2 -> valid TLS + HTTP 200.
hits = 0
try:
    for i in range(3):
        conn, _ = srv.accept()
        hits += 1
        if i < 2:
            conn.settimeout(2)
            try:
                conn.recv(64)
            except OSError:
                pass
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            conn.close()
        else:
            with ctx.wrap_socket(conn, server_side=True) as tls:
                tls.settimeout(2)
                tls.recv(4096)
                tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\nConnection: close\r\n\r\nOK\n")
finally:
    with open(hits_file, "w") as f:
        f.write(str(hits))
    srv.close()
PY
  SRV_PID=$!
  for _ in $(seq 50); do [ -f "$T13_DIR/port" ] && break; sleep 0.05; done
  PORT="$(cat "$T13_DIR/port")"

  # Control: bare curl -fsSL without CURL_HOME/retry fails with exact exit 35.
  CTRL_RC=0
  CURL_HOME="$T13_DIR/empty" curl -fsSL --cacert "$T13_DIR/cert.pem" "https://127.0.0.1:$PORT/" >/dev/null 2>"$T13_DIR/ctrl.err" || CTRL_RC=$?
  assert_eq "$CTRL_RC" "35" "T13b control bare curl must fail with exit 35 on TLS handshake reset"

  # With defaultCurlHome (.curlrc), real curl recovers from curl 35 on attempt 1 and gets 200 on attempt 2.
  BODY=$(CURL_HOME="$T13_DIR/curlhome" curl -fsSL --retry-delay 1 --cacert "$T13_DIR/cert.pem" "https://127.0.0.1:$PORT/" 2>"$T13_DIR/retry.err")
  wait "$SRV_PID"
  assert_eq "$BODY" "OK" "T13b real curl with defaultCurlHome recovers from TLS reset (exit 35)"
  assert_eq "$(cat "$T13_DIR/hits")" "3" "T13b server saw 1 control reset + 1 retried reset + 1 recovered TLS 200"
fi
pass "T13: boot curl retry flags + CURL_HOME recover from real curl exit 35 (TLS handshake reset)"

# T14: Systemd unit guards in ucc.nixos.nix and ucc.sm.nix:
#   - installerUserUnit sets X-SwitchMethod = "keep-old" so home-manager
#     sd-switch never cancels an in-flight boot ucc-update.service or spawns a
#     concurrent second copy; and does NOT set Restart= (system unit owns retry).
#   - system ucc-update-<user> (ucc.nixos.nix) and Foreign ucc-update (ucc.sm.nix)
#     set Restart = lib.mkDefault "on-failure", RestartSec, StartLimitBurst, and
#     StartLimitIntervalSec.
USER_UNIT_BLOCK=$(awk '/^  installerUserUnit =/,/^  # The daemon'\''s home:/' "$SCRIPT_DIR/ucc.nixos.nix")
assert_contains "$USER_UNIT_BLOCK" 'X-SwitchMethod = "keep-old";' "T14a installerUserUnit must set X-SwitchMethod = keep-old"
case "$USER_UNIT_BLOCK" in
  *Restart\ =*) fail "T14a installerUserUnit must NOT set Restart= (would race with system ucc-update-<user>)" ;;
esac

SYS_UNIT_BLOCK=$(awk '/^  installerUnits =/,/^  # Opted-in accounts only/' "$SCRIPT_DIR/ucc.nixos.nix")
assert_contains "$SYS_UNIT_BLOCK" 'Restart = lib.mkDefault "on-failure";' "T14b ucc.nixos.nix system unit must set Restart = lib.mkDefault on-failure"
assert_contains "$SYS_UNIT_BLOCK" 'RestartSec = lib.mkDefault ' "T14b ucc.nixos.nix system unit must set RestartSec = lib.mkDefault ..."
assert_contains "$SYS_UNIT_BLOCK" 'StartLimitBurst = lib.mkDefault ' "T14b ucc.nixos.nix system unit must set StartLimitBurst = lib.mkDefault ..."
assert_contains "$SYS_UNIT_BLOCK" 'StartLimitIntervalSec = lib.mkDefault ' "T14b ucc.nixos.nix system unit must set StartLimitIntervalSec = lib.mkDefault ..."

SM_UNIT_SRC=$(cat "$SCRIPT_DIR/ucc.sm.nix")
assert_contains "$SM_UNIT_SRC" 'Restart = lib.mkDefault "on-failure";' "T14c ucc.sm.nix must set Restart = lib.mkDefault on-failure"
assert_contains "$SM_UNIT_SRC" 'RestartSec = lib.mkDefault ' "T14c ucc.sm.nix must set RestartSec = lib.mkDefault ..."
assert_contains "$SM_UNIT_SRC" 'StartLimitBurst = lib.mkDefault ' "T14c ucc.sm.nix must set StartLimitBurst = lib.mkDefault ..."
assert_contains "$SM_UNIT_SRC" 'StartLimitIntervalSec = lib.mkDefault ' "T14c ucc.sm.nix must set StartLimitIntervalSec = lib.mkDefault ..."
pass "T14: ucc.nixos.nix (keep-old on user unit + mkDefault retry on system unit) and ucc.sm.nix unit guards present"

printf '\nALL %d TESTS PASSED\n' "$PASS_COUNT"
