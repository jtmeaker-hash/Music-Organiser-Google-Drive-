#!/usr/bin/env bash
# MusicVault v2.2.9 RC3 - Stage A owner steps (offline, strictly read-only).
#
# Branch: release/v2.2.9-rc3 (branched from origin/release/v2.2.9-rc2 @ 7afa690864137fa4c002fb3fea0a6c6cb42cbb7c)
# Stable ancestor: v2.2.8.1 (5b3f10f631d4d7c42e17c70fc23b158fc2705f27)
#
# Never touches the production checkout, production .venv, production config, token.json,
# ~/.openrouter_key, or any original ref. Copies NO credentials into the isolated config.
# Always writes a concise timestamped summary TXT to Downloads even on failure.
#
# Usage:   bash OWNER_STAGE_A_v2.2.9_RC3.sh
# Optional: MUSICVAULT_DB=/path/to/musicvault.db  EXPORT_ROOT=/sdcard/Download/MusicVault
# Stage A is NOT RUN until the owner executes it on device.

set -euo pipefail
umask 077

RC3_BRANCH="${MV_BRANCH:-release/v2.2.9-rc3}"
RC3_PIN_SHA="${MV_PIN_SHA:-}"
REPO="${MV_REPO:-https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-.git}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
WORK="${MV_WORK:-$HOME/mv229_rc3_validation}"
CFG="${MV_CFG:-$HOME/mv229_rc3_config}"
DB="${MUSICVAULT_DB:-$HOME/.config/musicvault/musicvault.db}"
BASE_EXPORT="${EXPORT_ROOT:-/sdcard/Download/MusicVault}/Exports"
[ -d "$(dirname "$BASE_EXPORT")" ] || BASE_EXPORT="$HOME/mv229_rc3_exports"
EXP="${MV_EXP:-$BASE_EXPORT/mv229_rc3_stage_a_$STAMP}"
DOWNLOADS_DIR="/sdcard/Download"
[ -d "$DOWNLOADS_DIR" ] || DOWNLOADS_DIR="$BASE_EXPORT"
SUMMARY_DL="$DOWNLOADS_DIR/MusicVault_v2.2.9_RC3_StageA_${STAMP}.txt"
LOG="$EXP/console_$STAMP.log"
CODES="$EXP/exit_codes.txt"
SNAP="$CFG/musicvault.db"
RESULT="FAILED"
FAIL_REASON=""
ACTUAL_SHA="unknown"
SNAP_BEFORE=""
SNAP_AFTER=""

write_summary() {
  mkdir -p "$EXP" 2>/dev/null || true
  {
    echo "MusicVault v2.2.9 RC3 — Stage A Offline Read-Only Validation"
    echo "timestamp_utc=$STAMP"
    echo "branch=$RC3_BRANCH"
    echo "candidate_sha=$ACTUAL_SHA"
    echo "result=$RESULT"
    [ -n "$FAIL_REASON" ] && echo "failure_reason=$FAIL_REASON"
    echo "export_dir=$EXP"
    echo "snapshot_sha256_before=$SNAP_BEFORE"
    echo "snapshot_sha256_after=$SNAP_AFTER"
    echo "release_gate=HOLD (candidate only; do not promote to stable without Stage B/C owner review)"
    echo "--- command_exit_codes ---"
    [ -f "$CODES" ] && cat "$CODES"
  } | tee "$EXP/stage_a_summary.txt" > "$SUMMARY_DL" 2>/dev/null || true
}

trap 'if [ "$RESULT" != "PASS" ]; then write_summary; fi' EXIT

say() { printf '\n=== %s ===\n' "$*"; }
fail() { FAIL_REASON="$*"; printf '\nHOLD: %s\n' "$*"; exit 1; }

say "0. Inputs and safety checks"
for tool in git python3 sha256sum diff; do
  command -v "$tool" >/dev/null || fail "missing required tool: $tool"
done
[ -f "$DB" ] || fail "database not found at $DB (set MUSICVAULT_DB=/path/to/musicvault.db)"
[ -r "$DB" ] || fail "database is not readable: $DB"
mkdir -p "$CFG"
[ -e "$EXP" ] && fail "export folder already exists: $EXP"
mkdir -p "$EXP"
: > "$CODES"

LOCK_PATH="${DB%.*}.lock"
if command -v flock >/dev/null; then
  if ! flock -n "$LOCK_PATH" true 2>/dev/null; then
    fail "another MusicVault process holds $LOCK_PATH. Stop it, then rerun."
  fi
fi

say "1. Isolated clone at $RC3_BRANCH"
if [ ! -d "$WORK/.git" ]; then
  git clone --no-hardlinks "$REPO" "$WORK"
fi
git -C "$WORK" fetch origin "$RC3_BRANCH"
if [ -n "$RC3_PIN_SHA" ]; then
  git -C "$WORK" checkout --detach "$RC3_PIN_SHA"
else
  git -C "$WORK" checkout --detach "origin/$RC3_BRANCH"
fi
ACTUAL_SHA="$(git -C "$WORK" rev-parse HEAD)"
echo "Checked out SHA: $ACTUAL_SHA"

say "2. Isolated venv"
if [ ! -x "$WORK/.venv/bin/musicvault" ]; then
  python3 -m venv "$WORK/.venv"
  "$WORK/.venv/bin/pip" install --upgrade pip >/dev/null
  "$WORK/.venv/bin/pip" install -e "$WORK"
fi
MV="$WORK/.venv/bin/musicvault"
PY="$WORK/.venv/bin/python"
"$MV" --version | tee -a "$LOG"

say "3. Read-only snapshot via SQLite online backup API"
[ -e "$SNAP" ] && fail "snapshot already exists: $SNAP (remove or set MV_CFG)"
"$PY" "$WORK/tools/stage_a_snapshot.py" backup "$DB" "$SNAP" || fail "snapshot backup failed"
"$PY" "$WORK/tools/stage_a_snapshot.py" check "$SNAP" | tee -a "$LOG"
"$PY" "$WORK/tools/stage_a_snapshot.py" counts "$SNAP" | tee "$CFG/logical_before.txt"
SNAP_BEFORE="$(sha256sum "$SNAP" | cut -d' ' -f1)"
echo "$SNAP_BEFORE  $SNAP" > "$EXP/snapshot_before.sha256"

say "4. Isolate config/export roots and clear all provider credentials"
export MUSICVAULT_CONFIG_DIR="$CFG"
export MUSICVAULT_DEFAULT_EXPORT_DIR="$EXP"
export TMPDIR="$HOME/mv229_rc3_tmp"
mkdir -p "$TMPDIR"
unset OPENROUTER_API_KEY OPENROUTER_API_KEY_FILE GETSONGBPM_API_KEY DISCOGS_TOKEN SONOVAULT_API_KEY AUDIOMETA_API_KEY || true

run() {
  local name="$1"; shift
  printf '\n--- %s ---\n' "$name" | tee -a "$LOG"
  set +e
  "$MV" "$@" 2>&1 | tee -a "$LOG"
  local rc=${PIPESTATUS[0]}
  set -e
  printf '%s exit=%s\n' "$name" "$rc" >> "$CODES"
  [ "$rc" -eq 0 ] || fail "$name exited $rc"
}

say "5. Offline read-only commands (12 commands, 0 network, 0 mutations)"
run "status" status
run "library-audit" library-audit --scope all --export-json "$EXP/library_audit.json" --export-csv "$EXP/library_audit.csv"
run "completion-report" completion-report --scope all --export-json "$EXP/completion_rc3.json" --export-csv "$EXP/completion_rc3.csv"
run "eligibility-compare" eligibility-compare --scope all --export-json "$EXP/eligibility_compare.json"
run "legacy-audit" legacy-audit --run-id "$STAMP" --export-dir "$EXP"
run "legacy-review" legacy-review --export-dir "$EXP" --limit 10
run "legacy-preview:state-registration" legacy-reconcile-preview --surface state-registration --max-rows 10 --export-dir "$EXP"
run "legacy-preview:folder-integrity" legacy-reconcile-preview --surface folder-integrity --max-rows 10 --export-dir "$EXP"
run "legacy-preview:metadata-corrections" legacy-reconcile-preview --surface metadata-corrections --max-rows 10 --export-dir "$EXP"
run "audit-reconcile" audit-reconcile --scope all --export-dir "$EXP"
run "ai-status" ai-status --export-dir "$EXP"
run "ai-verify:offline" ai-verify --field key --limit 3 --export-dir "$EXP"

say "6. Verify snapshot byte-identical & zero mutations"
"$PY" "$WORK/tools/stage_a_snapshot.py" counts "$SNAP" | tee "$CFG/logical_after.txt"
SNAP_AFTER="$(sha256sum "$SNAP" | cut -d' ' -f1)"
[ "$SNAP_BEFORE" = "$SNAP_AFTER" ] || fail "snapshot hash changed ($SNAP_BEFORE != $SNAP_AFTER)"
diff -q "$CFG/logical_before.txt" "$CFG/logical_after.txt" >/dev/null || fail "logical table counts changed"

RESULT="PASS"
write_summary
echo "PASS: Stage A offline RC3 checks complete. Summary also written to $SUMMARY_DL"
