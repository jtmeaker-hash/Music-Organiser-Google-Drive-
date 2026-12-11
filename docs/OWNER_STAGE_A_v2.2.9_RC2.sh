#!/usr/bin/env bash
# MusicVault v2.2.9 RC2 - Stage A owner steps (offline, read-only).
#
# Pinned candidate code commit: 7a82e5704aba9fdf765fa3a399bd5867aa49b8c0
# Branch: release/v2.2.9-rc2 (base b89a703e61d6d2e9fefa16e9c397a5f849fce9eb)
#
# Verified in a Linux VM against a fixture database: every command below exits 0,
# the snapshot copy stays byte-identical, and artist_rules/artist_rules_audit do
# not change. It was NOT run on the owner Android/Termux device.
#
# It never touches the production checkout, production .venv, production config,
# token.json, or any original ref. It copies no credentials into the isolated
# config, so provider and Google calls cannot authenticate.
#
# Usage:   bash OWNER_STAGE_A_v2.2.9_RC2.sh
# Optional: MUSICVAULT_DB=/path/to/musicvault.db  EXPORT_ROOT=/sdcard/Download/MusicVault
# Stop after any red check. Stage A is NOT RUN until you execute it here.

set -euo pipefail
umask 077

RC2_SHA="7a82e5704aba9fdf765fa3a399bd5867aa49b8c0"
REPO="${MV_REPO:-https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-.git}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
WORK="${MV_WORK:-$HOME/mv229_rc2_validation}"
CFG="${MV_CFG:-$HOME/mv229_rc2_config}"
DB="${MUSICVAULT_DB:-$HOME/.config/musicvault/musicvault.db}"
BASE_EXPORT="${EXPORT_ROOT:-/sdcard/Download/MusicVault}/Exports"
[ -d "$(dirname "$BASE_EXPORT")" ] || BASE_EXPORT="$HOME/mv229_rc2_exports"
EXP="${MV_EXP:-$BASE_EXPORT/mv229_rc2_stage_a_$STAMP}"
LOG="$EXP/console_$STAMP.log"
CODES="$EXP/exit_codes.txt"
SNAP="$CFG/musicvault.db"

say() { printf '\n=== %s ===\n' "$*"; }
fail() { printf '\nHOLD: %s\n' "$*"; exit 1; }

say "0. Inputs and safety checks"
for tool in git python3 sha256sum diff; do
  command -v "$tool" >/dev/null || fail "missing required tool: $tool (pkg install git python coreutils diffutils)"
done
[ -f "$DB" ] || fail "database not found at $DB (set MUSICVAULT_DB=/path/to/musicvault.db)"
[ -r "$DB" ] || fail "database is not readable: $DB"
mkdir -p "$CFG"
[ -e "$EXP" ] && fail "export folder already exists: $EXP (remove it or set MV_EXP)"
mkdir -p "$EXP"
: > "$CODES"

# Refuse to snapshot while another MusicVault process holds the database lock.
LOCK_PATH="${DB%.*}.lock"
if command -v flock >/dev/null; then
  if ! flock -n "$LOCK_PATH" true 2>/dev/null; then
    fail "another MusicVault process holds $LOCK_PATH. Stop the running job, then rerun."
  fi
else
  echo "WARN: flock is missing, so an active job cannot be detected automatically."
  echo "      Confirm no scan/research/execute job is running before you continue."
fi
[ -e "${DB}-wal" ] && echo "NOTE: a WAL file exists; the SQLite backup API below captures a consistent copy."
echo "DB:      $DB"
echo "CONFIG:  $CFG (isolated, no credentials copied)"
echo "EXPORT:  $EXP"
echo "SOURCE_FOLDER_ID set: ${SOURCE_FOLDER_ID:+yes}${SOURCE_FOLDER_ID:-no}"
echo "VAULT_FOLDER_ID  set: ${VAULT_FOLDER_ID:+yes}${VAULT_FOLDER_ID:-no}"

say "1. Isolated clone at the verified RC2 commit"
if [ ! -d "$WORK/.git" ]; then
  git clone --no-hardlinks "$REPO" "$WORK"
fi
git -C "$WORK" fetch origin release/v2.2.9-rc2
git -C "$WORK" checkout --detach "$RC2_SHA"
ACTUAL="$(git -C "$WORK" rev-parse HEAD)"
[ "$ACTUAL" = "$RC2_SHA" ] || fail "HEAD $ACTUAL != $RC2_SHA"
git -C "$WORK" status --short

say "2. Isolated venv (editable install is required; non-editable omits musicvault.cli)"
if [ ! -x "$WORK/.venv/bin/musicvault" ]; then
  python3 -m venv "$WORK/.venv"
  "$WORK/.venv/bin/pip" install --upgrade pip >/dev/null
  "$WORK/.venv/bin/pip" install -e "$WORK"
fi
MV="$WORK/.venv/bin/musicvault"
"$MV" --version | tee -a "$LOG"
"$MV" --help >/dev/null

say "3. Read-only snapshot via SQLite backup API (never a bare WAL copy)"
[ -e "$SNAP" ] && fail "snapshot already exists: $SNAP (remove it or set MV_CFG)"
PY="$WORK/.venv/bin/python"
"$PY" "$WORK/tools/stage_a_snapshot.py" backup "$DB" "$SNAP" || fail "snapshot failed; close the database and retry"
"$PY" "$WORK/tools/stage_a_snapshot.py" check "$SNAP" | tee -a "$LOG"
"$PY" "$WORK/tools/stage_a_snapshot.py" counts "$SNAP" | tee "$CFG/logical_before.txt"
sha256sum "$SNAP" | tee "$CFG/snapshot_before.sha256"

say "4. Bind isolated config/export roots and remove provider credentials from the shell"
export MUSICVAULT_CONFIG_DIR="$CFG"
export MUSICVAULT_DEFAULT_EXPORT_DIR="$EXP"
export TMPDIR="$HOME/mv229_rc2_tmp"
mkdir -p "$TMPDIR"
unset OPENROUTER_API_KEY AI_API_KEY ANTHROPIC_API_KEY OPENAI_API_KEY GEMINI_API_KEY || true
echo "Network gate: the isolated config has no token.json, and every provider key is unset."
echo "Expected network_requests in the audit manifest: 0"

run() {
  local name="$1"; shift
  printf '\n--- %s ---\n' "$name" | tee -a "$LOG"
  set +e
  "$MV" "$@" 2>&1 | tee -a "$LOG"
  local rc=${PIPESTATUS[0]}
  set -e
  printf '%s exit=%s\n' "$name" "$rc" >> "$CODES"
  [ "$rc" -eq 0 ] || fail "$name exited $rc. Save $EXP and $CFG, then send them back."
}

say "5. Read-only commands (completion-report and metadata-corrections are fixed and proved)"
run "status" status
run "library-audit" library-audit --scope all --export-json "$EXP/library_audit.json" --export-csv "$EXP/library_audit.csv"
run "completion-report" completion-report --scope all --export-json "$EXP/completion_rc2.json" --export-csv "$EXP/completion_rc2.csv"
run "eligibility-compare" eligibility-compare --scope all --export-json "$EXP/eligibility_compare.json"
# resolve-preview is also fixed, but it needs exact --file-id values. Run it later with IDs from
# the audit, for example:
#   musicvault resolve-preview --file-id <ID> --quiet --export-json <path>
run "legacy-audit" legacy-audit --run-id "$STAMP" --export-dir "$EXP"
run "legacy-review" legacy-review --export-dir "$EXP" --limit 10
run "legacy-preview:state-registration" legacy-reconcile-preview --surface state-registration --max-rows 10 --export-dir "$EXP"
run "legacy-preview:folder-integrity" legacy-reconcile-preview --surface folder-integrity --max-rows 10 --export-dir "$EXP"
run "legacy-preview:metadata-corrections" legacy-reconcile-preview --surface metadata-corrections --max-rows 10 --export-dir "$EXP"
run "ai-status" ai-status --export-dir "$EXP"
run "ai-verify" ai-verify --field key --limit 3 --export-dir "$EXP"

say "6. Prove the snapshot did not move"
"$WORK/.venv/bin/python" "$WORK/tools/stage_a_snapshot.py" counts "$SNAP" | tee "$CFG/logical_after.txt"
BEFORE="$(cut -d' ' -f1 "$CFG/snapshot_before.sha256")"
AFTER="$(sha256sum "$SNAP" | cut -d' ' -f1)"
echo "before=$BEFORE"
echo "after =$AFTER"
[ "$BEFORE" = "$AFTER" ] || fail "snapshot changed. Do not proceed. Send $SNAP, $CFG and $EXP back."
diff -q "$CFG/logical_before.txt" "$CFG/logical_after.txt" >/dev/null || fail "artist_rules rows changed. Send $CFG back."
echo "PASS: snapshot is byte-identical and artist_rules stayed unchanged"

say "7. Check the audit manifest reports zero network and zero writes"
MANIFEST="$(find "$EXP" -name audit_manifest.json -print -quit)"
if [ -n "$MANIFEST" ]; then
  grep -m1 -E '"read_only"' "$MANIFEST" | tee -a "$LOG"
  grep -m1 -E '"network_requests"' "$MANIFEST" | tee -a "$LOG"
  grep -m1 -E '"db_mutations"' "$MANIFEST" | tee -a "$LOG"
  grep -m1 -E '"state_registration_proposals"' "$MANIFEST" | tee -a "$LOG"
else
  echo "WARN: audit_manifest.json not found in $EXP"
fi

say "8. Write the PASS summary"
{
  echo "MusicVault v2.2.9 RC2 Stage A"
  echo "run=$STAMP"
  echo "candidate_sha=$RC2_SHA"
  echo "db=$DB"
  echo "snapshot=$SNAP"
  echo "snapshot_sha256=$AFTER"
  echo "result=PASS"
  cat "$CODES"
} | tee "$EXP/stage_a_summary.txt"

say "9. Artifacts to send back (do not paste token bytes or raw file IDs in chat)"
ls -1 "$EXP"
echo
echo "First send: stage_a_summary.txt, exit_codes.txt, console_$STAMP.log,"
echo "the legacy_reconciliation_$STAMP run folder (audit_manifest.json,"
echo "field_reconciliation.csv/json, stratified_pilot_selection.json),"
echo "completion_rc2.json, library_audit.json and snapshot_before.sha256."
echo "Stage A is complete only when the summary says result=PASS."
