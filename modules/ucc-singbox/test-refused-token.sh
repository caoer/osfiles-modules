#!/usr/bin/env bash
# modules/ucc-singbox/test-refused-token.sh — the refused-token guard under real
# systemd (a transient --user unit): a start whose fetch the API answers 403
# records "<boot_id> <token sha256>", the restart that follows is skipped by
# ExecCondition (no loop), a new token gets exactly one more fetch, and a
# successful fetch clears the record. The condition script and the start
# script's refused branch are cut from ucc-singbox.nixos.nix with the nix
# interpolations replaced, so the test runs the module's own shell text.
set -euo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
MODULE_NIX="$SCRIPT_DIR/ucc-singbox.nixos.nix"
command -v systemd-run >/dev/null && systemctl --user show-environment >/dev/null 2>&1 \
  || { echo "SKIP: no systemd --user session"; exit 0; }

W="$(mktemp -d "${XDG_RUNTIME_DIR:-$HOME/.cache}/ucc-singbox-refused-test.XXXXXX")"
UNIT="ucc-singbox-refused-test-$$"
cleanup() { systemctl --user stop "$UNIT" >/dev/null 2>&1 || true; systemctl --user reset-failed "$UNIT" >/dev/null 2>&1 || true; rm -rf "$W"; }
trap cleanup EXIT
fail() { echo "FAIL: $*" >&2; journalctl --user -u "$UNIT" --no-pager -n 30 >&2 || true; exit 1; }
pass() { echo "PASS: $*"; }

STATE="$W/state"; TOK="$W/token"; mkdir -p "$STATE"; echo tok-A > "$TOK"
HASH_CMD="sha256sum < \"$TOK\" 2>/dev/null | cut -c1-64"

# refusedCondition body, from the module
awk '/refusedCondition = pkgs.writeShellScript/{f=1;next} f&&/^  '"''"';$/{exit} f' "$MODULE_NIX" \
  | sed -e "s|\${stateDir}|$STATE|g" -e "s#\${tokenHash}#$HASH_CMD#g" -e 's|\${serviceName}|test|g' \
  > "$W/cond.body"
grep -q 'exit 1' "$W/cond.body" || fail "could not cut refusedCondition from the module"
{ echo '#!/usr/bin/env bash'; cat "$W/cond.body"; } > "$W/cond.sh"

# the start script's refused branch, from the module
awk '/returned error: 40\[13\]/{f=1} f{print} f&&/^      fi$/{exit}' "$MODULE_NIX" \
  | sed -e 's|\${pkgs.gnugrep}/bin/grep|grep|' -e "s#\${tokenHash}#$HASH_CMD#g" > "$W/branch.body"
grep -q 'refused' "$W/branch.body" || fail "could not cut the refused branch from the module"
cat > "$W/start.sh" <<EOF
#!/usr/bin/env bash
set -eu
state="$STATE"; work="$W/work"; mkdir -p "\$work"
boot="\$(cat /proc/sys/kernel/random/boot_id)"
say() { echo "test: \$*" >&2; }
echo fetch >> "$W/fetches"
if [ -f "$W/api-ok" ]; then rm -f "\$state/refused"; exit 0; fi
echo "curl: (22) The requested URL returned error: 403" > "\$work/err"
$(sed 's/^      //' "$W/branch.body")
exit 1
EOF
chmod +x "$W/cond.sh" "$W/start.sh"
SLEEP="$(command -v sleep)"

run_unit() {
  systemd-run --user --unit="$UNIT" -p "ExecCondition=$W/cond.sh" -p "ExecStartPre=$W/start.sh" \
    -p Restart=on-failure -p RestartSec=1 "$SLEEP" 600 >/dev/null 2>&1 || true
  sleep 5
}
fetches() { wc -l < "$W/fetches" 2>/dev/null || echo 0; }

run_unit
[ "$(fetches)" -eq 1 ] || fail "403: want 1 fetch, got $(fetches)"
# (systemd zeroes NRestarts on a condition skip, so the journal is the witness)
journalctl --user -u "$UNIT" --no-pager | grep -q "Skipped due to 'exec-condition'" || fail "403: restart was not skipped by ExecCondition"
[ "$(journalctl --user -u "$UNIT" --no-pager | grep -c 'Scheduled restart job')" -eq 1 ] || fail "403: want exactly one scheduled restart"
[ "$(systemctl --user show -p ActiveState --value "$UNIT")" = inactive ] || fail "403: unit not inactive"
[ "$(cat "$STATE/refused")" = "$(cat /proc/sys/kernel/random/boot_id) $(sha256sum < "$TOK" | cut -c1-64)" ] || fail "record shape"
pass "a 403 with nothing stored: one fetch, one restart, then skipped by ExecCondition"

systemctl --user reset-failed "$UNIT" >/dev/null 2>&1 || true
run_unit
[ "$(fetches)" -eq 1 ] || fail "same token: want no new fetch, got $(fetches)"
pass "a manual start with the same refused token is skipped (no fetch)"

echo tok-B > "$TOK"; systemctl --user reset-failed "$UNIT" >/dev/null 2>&1 || true
run_unit
[ "$(fetches)" -eq 2 ] || fail "new token: want exactly 1 more fetch, got $(fetches)"
pass "a new token gets exactly one more fetch, then is skipped again"

# A stored config.json allows start even if a stale refused record exists
echo '{}' > "$STATE/config.json"
"$W/cond.sh" || fail "stored config.json must not be blocked by refusedCondition"
rm -f "$STATE/config.json"
if "$W/cond.sh" 2>/dev/null; then fail "without config.json, refusedCondition must still skip tok-B"; fi
pass "a stored config.json is not blocked by a stale refused record"

touch "$W/api-ok"; echo tok-C > "$TOK"; systemctl --user reset-failed "$UNIT" >/dev/null 2>&1 || true
run_unit
[ ! -e "$STATE/refused" ] || fail "a successful fetch must clear the record"
[ "$(systemctl --user show -p ActiveState --value "$UNIT")" = active ] || fail "unit should run after a good fetch"
pass "a successful fetch clears the record and the unit runs"

# --- Fleet unit refused-token guard (Restart=always + ExecCondition) ---
FUNIT="ucc-singbox-fleet-refused-test-$$"
cleanup_all() {
  systemctl --user stop "$FUNIT" >/dev/null 2>&1 || true
  systemctl --user reset-failed "$FUNIT" >/dev/null 2>&1 || true
  cleanup
}
trap cleanup_all EXIT

awk '/fleetRefusedCondition = pkgs.writeShellScript/{f=1;next} f&&/^  '"''"';$/{exit} f' "$MODULE_NIX" \
  | sed -e "s|\${stateDir}|$STATE|g" -e "s#\${tokenHash}#$HASH_CMD#g" -e 's|\${serviceName}|test|g' \
  > "$W/fcond.body"
grep -q 'fleet-refused' "$W/fcond.body" || fail "could not cut fleetRefusedCondition from the module"
{ echo '#!/usr/bin/env bash'; cat "$W/fcond.body"; } > "$W/fcond.sh"

# Fake curl for fleet probe: returns the HTTP code stored in $W/probe-code
cat > "$W/fake-curl" <<EOF
#!/usr/bin/env bash
cat >/dev/null
cat "$W/probe-code"
EOF
chmod +x "$W/fake-curl" "$W/fcond.sh"

sed -n '/# BEGIN UCC_SINGBOX_FLEET_REFUSED_CHECK/,/# END UCC_SINGBOX_FLEET_REFUSED_CHECK/p' "$MODULE_NIX" \
  | sed -e "s#\${tokenHash}#$HASH_CMD#g" \
        -e "s|\${config.sops.secrets.\${cfg.tokenSecret}.path}|$TOK|g" \
        -e "s|\${cfg.apiUrl}|https://example.invalid|g" \
        -e "s|\${apiPreset}|tun-us|g" \
        -e "s|\${pkgs.curl}/bin/curl|$W/fake-curl|g" \
  > "$W/fcheck.body"
grep -q 'fleet-refused' "$W/fcheck.body" || fail "could not cut fleet refused check from the module"

cat > "$W/fleet.sh" <<EOF
#!/usr/bin/env bash
set -u
state="$STATE"
say() { echo "test-fleet: \$*" >&2; }
echo connect >> "$W/fconnects"
got_rev="\$(cat "$W/got-rev" 2>/dev/null || echo 0)"
$(sed 's/^    //' "$W/fcheck.body")
EOF
chmod +x "$W/fleet.sh"

fconnects() { [ -f "$W/fconnects" ] && wc -l < "$W/fconnects" || echo 0; }
run_fleet() {
  systemctl --user stop "$FUNIT" >/dev/null 2>&1 || true
  systemctl --user reset-failed "$FUNIT" >/dev/null 2>&1 || true
  systemd-run --user --unit="$FUNIT" -p "ExecCondition=$W/fcond.sh" \
    -p Restart=always -p RestartSec=1 "$W/fleet.sh" >/dev/null 2>&1 || true
  sleep 4
}

# 6. $state/refused with no config.json blocks -fleet before any connect
rm -f "$STATE/config.json" "$STATE/refused" "$STATE/fleet-refused" "$W/fconnects"
echo tok-F1 > "$TOK"
printf '%s %s\n' "$(cat /proc/sys/kernel/random/boot_id)" "$(sha256sum < "$TOK" | cut -c1-64)" > "$STATE/refused"
run_fleet
[ "$(fconnects)" -eq 0 ] || fail "fleet with \$state/refused: want 0 connects, got $(fconnects)"
pass "fleet unit skips start when main refused record exists without config.json"

# 7. With stored config.json, 0-rev close + 401 probe records fleet-refused and stops Restart=always loop
echo '{}' > "$STATE/config.json"
echo 0 > "$W/got-rev"
echo 401 > "$W/probe-code"
run_fleet
[ "$(fconnects)" -eq 1 ] || fail "fleet 401: want 1 connect, got $(fconnects)"
journalctl --user -u "$FUNIT" --no-pager | grep -q "Skipped due to 'exec-condition'" || fail "fleet 401: restart was not skipped by ExecCondition"
[ "$(systemctl --user show -p ActiveState --value "$FUNIT")" = inactive ] || fail "fleet 401: unit not inactive"
[ "$(cat "$STATE/fleet-refused")" = "$(cat /proc/sys/kernel/random/boot_id) $(sha256sum < "$TOK" | cut -c1-64)" ] || fail "fleet-refused record shape"
pass "fleet 0-rev close + 401 probe stops Restart=always loop via ExecCondition"

# 8. Transient 503 outage does NOT record fleet-refused
echo tok-F2 > "$TOK"
echo 503 > "$W/probe-code"
rm -f "$W/fconnects" "$STATE/fleet-refused" "$STATE/refused"
run_fleet
[ ! -e "$STATE/fleet-refused" ] || fail "transient 503 must not write fleet-refused"
[ "$(fconnects)" -ge 2 ] || fail "transient 503 should keep retrying, got $(fconnects)"
systemctl --user stop "$FUNIT" >/dev/null 2>&1 || true
pass "transient 503 outage does not trip fleet-refused guard"

# 9. New token passes fleetRefusedCondition even when old token is in fleet-refused, and got_rev=1 clears it
echo tok-F1 > "$TOK"
printf '%s %s\n' "$(cat /proc/sys/kernel/random/boot_id)" "$(sha256sum < "$TOK" | cut -c1-64)" > "$STATE/fleet-refused"
if "$W/fcond.sh" 2>/dev/null; then fail "tok-F1 must be skipped by fleetRefusedCondition"; fi
echo tok-F3 > "$TOK"
"$W/fcond.sh" || fail "rotated token tok-F3 must pass fleetRefusedCondition"
echo 1 > "$W/got-rev"
"$W/fleet.sh"
[ ! -e "$STATE/fleet-refused" ] || fail "receiving a rev frame must clear fleet-refused"
pass "token rotation passes fleetRefusedCondition and rev frame clears fleet-refused"
