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
