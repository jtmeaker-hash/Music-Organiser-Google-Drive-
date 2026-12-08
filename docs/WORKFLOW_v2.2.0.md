# MusicVault v2.2.0 — device acceptance runbook

Run this on a device/checkout that is **not** the live v2.1.7.3 installation. Use a copy of the
live database, never the live file, until step 9 says otherwise.

## 0. Prepare an isolated checkout and environment

```bash
cd ~
git clone <repo> musicvault-v220
cd musicvault-v220
git checkout freebuff/v220-roadtrip
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
pip install pytest
python -m pytest -q          # expect 3 environment-bound failures, see step 1
```

Copy the live database to a test path:

```bash
cp /path/to/live/musicvault.db ./acceptance.db
export MUSICVAULT_DB="$PWD/acceptance.db"
```

Never point this runbook at the live Sheet, Drive folder or database.

## 1. Baseline suite

```bash
python -m pytest -q
```

Acceptance:

- All tests pass. The two `test_v206_acoustic_*` FLAC tests need `imageio-ffmpeg` (already a
  dependency used by the acoustic path), and the installer dry-run test needs no pre-installed
  packages.
- `tests/test_v220_roadtrip.py` must be 36/36 and `tests/test_v220_acceptance.py` 22/22.
- Record the exact counts in the acceptance log.

## 2. Schema migration

```bash
musicvault --db acceptance.db status 2>/dev/null || musicvault status
```

or open once through any command that initialises the database:

```bash
musicvault providers
```

Acceptance:

- The database reports schema **4**.
- A `pre_v220_schema4` backup exists next to the database.
- `schema_migrations` contains version 4 with change
  `additive_v220_key_recovery_and_folder_creation`.
- Track and research row counts are unchanged from the copy.

Rollback check: restore the backup and confirm v2.1.7.3 still opens the restored schema-3 copy.

## 3. Provider registry (no network)

```bash
musicvault providers
```

Acceptance:

- GetSongBPM: `available`, persistence `cc_by_attribution`, attribution shown, configured only when
  `GETSONGBPM_API_KEY` is set.
- AcousticBrainz: `CC0 public domain`, optional.
- Beatport: partner-required / persistence not permitted, `usable_now=false`.
- TuneBat: unavailable / no public API, `usable_now=false`.
- No secret value appears anywhere in the output.

## 4. Reliability diagnostics (read-only)

```bash
musicvault reliability
```

Acceptance:

- Stalled hydration rows are classified by cause, not lumped together.
- Phantom runs are listed only when the process table proves the process absent.
- Progress shows `unknown` (not `0%`) when there is no denominator.
- Nothing is written, no run is marked abandoned.

If a phantom run is confirmed dead, preview then apply explicitly:

```bash
musicvault reliability --abandon-run <id> --journal ./reliability.jsonl --dry-run
musicvault reliability --abandon-run <id> --journal ./reliability.jsonl --apply
```

Acceptance: the journal records the run id and reason; no process is signalled.

## 5. Key recovery plan (read-only)

```bash
musicvault key-recovery --scope all --export-json ./key-plan.json
```

Acceptance:

- Every track has one state: locked / verified / provisional / conflict / missing.
- `camelot_values` contains exactly 24 values.
- Coverage percentages are labelled as coverage, not accuracy.
- `routing_blocker` is false for every missing-key record.
- Conflicts list both values and are not auto-applied.

## 6. Key research (bounded, opt-in)

Set the key only on the isolated environment:

```bash
export GETSONGBPM_API_KEY=...   # never commit or paste this into a report
musicvault key-recovery --research --limit 20 --dry-run
musicvault key-recovery --research --limit 20 --apply \
  --approval-hash <preview hash> --journal ./key-research.jsonl
```

Acceptance:

- Only missing/provisional/conflicting, non-locked tracks are contacted.
- A rerun at the same content version does not repeat a completed lookup.
- GetSongBPM results carry CC BY 4.0 attribution metadata.
- Applying writes decisions only; a conflict remains held.
- Journal contains one line per attempt and a summary.

## 7. Manual override and lock

```bash
musicvault key-override --file-id <drive id> --key 8a --note "verified by ear"
musicvault key-override --report
musicvault key-recovery --file-id <drive id>
```

Acceptance:

- The key canonicalises to `8A`; the state is `locked`.
- A later research run does not overwrite it.
- `--clear` removes the lock without deleting research or acoustic evidence.

## 8. Acoustic reanalysis (bounded)

```bash
musicvault acoustic --limit 10 --dry-run
musicvault acoustic --limit 10 --apply --journal ./acoustic.jsonl
```

Acceptance:

- New results record analyzer version `2.2.0`.
- Previously stored 2.0.7 results are not deleted; they are reported as due for reanalysis.
- A detuned test track resolves to one key rather than two neighbours.
- Cost and duration are bounded by the limit.

## 9. Sheet key columns (opt-in, preview first)

On a **copy** of the Sheet (or after explicit approval for the real one):

```bash
musicvault sheet-setup --key-columns                       # preview
musicvault sheet-setup --key-columns --apply \
  --approval-hash <fingerprint> --journal ./sheet-setup.jsonl
```

Acceptance:

- Four key headers are appended after the existing columns; the User Key dropdown has exactly 24
  values.
- Data rows, formulas and existing validations are untouched.
- Running without `--key-columns` produces the v2.1.7.3 eight-column plan (no key columns).
- A second run is a true no-op.

## 10. Sheet key sync

```bash
musicvault key-sync --preview --export-json ./key-sync.json
musicvault key-sync --apply --approval-hash <hash> --journal ./key-sync.jsonl
```

Acceptance:

- Valid User Key values become locks; invalid values are held with a reason.
- Duplicate key headers or a missing Drive ID column hold the whole plan.
- No formula or non-key column is written.
- Existing manual edits survive.

## 11. Vault folder plan and creation (preview first)

```bash
musicvault vault-folder-plan --scope all --export-json ./folders.json
musicvault vault-folder-execute --plan ./folders.json \
  --approval-hash <hash> --journal ./folders.jsonl --dry-run
```

Acceptance (preview):

- Missing parent folders are `create_on_apply`; existing canonical folders are `exists`.
- Two existing folders with the same canonical name are `duplicate_existing_conflict` and are not
  created again.
- Subgenre is optional; a subgenre that does not belong to the parent is dropped.
- No file is proposed for a move in this step.

Apply only after review:

```bash
musicvault vault-folder-execute --plan ./folders.json \
  --approval-hash <hash> --approve-folder <key> [--approve-folder <key> ...] \
  --journal ./folders.jsonl --apply
```

Acceptance:

- Exactly the approved keys are created, one attempt each.
- Each created folder is verified by read-back before success is claimed.
- An ambiguous create is recorded as `unknown` and is not retried.
- Re-running the plan now reports the folders as `exists`.

## 12. Routing independence

```bash
musicvault route --scope all --dry-run --export-json ./routes.json
```

Acceptance:

- Tracks with a verified parent genre and no key/BPM/subgenre still receive a parent-only route.
- Subgenre-folder routing is used only when a verified subgenre exists.
- Journals, verification and rollback previews are unchanged.

## 13. Progress and completion summary

```bash
musicvault progress
```

Acceptance:

- Phase, epoch, inspected vs attempted, remaining workload, coverage and ETA are shown.
- ETA is `unknown` when there is no measured throughput.
- The monitor opens read-only and does not block the writer.

## 14. Menu walkthrough

```bash
musicvault menu
```

Acceptance:

- Every numbered entry maps to a command that exists.
- Pressing `0` exits without scanning or applying anything.
- Key recovery, Sheets, Vault, reliability and providers are reachable without a Python script.

## 15. Sign-off

Record in the acceptance log:

- Suite counts and the exact failures (with reason).
- Schema/backup verification.
- Provider verdicts.
- Key plan/apply counts and conflict count.
- Folder plan/apply counts and any `unknown` folders.
- Sheet column/dropdown counts read back.
- Any target not measured (especially real hardstyle/hardcore accuracy) and why.

Do not merge, publish or upgrade the live installation until this log has been reviewed.
