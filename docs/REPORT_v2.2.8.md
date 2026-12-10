# MusicVault v2.2.8 — Metadata Intelligence, Trust Calibration & Typed BPM Sheet Writes

**Date:** 2026-12-10  
**Base release:** `origin/release/v2.2.7.1` (`4f86d43f90917e81446f8109295736699cabd77d`)  
**Candidate branch:** `release/v2.2.8`  
**Database schema:** `SCHEMA_VERSION = 4` (unchanged)  
**Queue contract:** `QUEUE_VERSION = "v2.2.7_sheet_batch_queue"` preserved for legacy compatibility; new queues add `serialization_contract = "v2.2.8_typed_bpm"`, `allowed_fields`, `fill_only`, and typed `value_type` cell bindings.  
**Live mutations executed by agent:** **ZERO** (isolated git clone, isolated venv, read-only SQLite backup, zero Google Drive/Sheets writes, zero network calls during cached replay).

---

## 1. Executive Summary & Honest Release Gate Verdict

MusicVault `v2.2.8` improves decision quality, diagnostic accuracy, and Sheet BPM type integrity while keeping the operationally validated `v2.2.7.1` execution architecture intact (single OS lock-ownership contract, SQLite rollback manifests, bounded `<=25`-row batches, exact SHA-256 approvals, read-back verification, and provider licensing boundaries).

**Autonomy / Release Gate Status (Honest Assessment):**
- **Operational Regression Status:** **PASS (offline isolated)** — **1,549 passed, 0 failed, 0 skipped, 0 xfailed** in isolated Termux Debian PRoot (`1,529` preserved including all 20 `v2.2.7.1` OS-lock/entry-point tests + `20` new `v2.2.8` tests; see §8 and `docs/TEST_SUMMARY_v2.2.8.txt`). Live Google execution remains untested by the agent (owner-only).
- **Unattended BPM-Only Fills:** **`BLOCKED (supervised_bounded_only)`** — Only **31** unambiguous independently verified BPM reference labels are available locally (`< 100` required by the proposed acceptance gate), and exact integer BPM accuracy is **93.8% (15/16)** (`< 98%` threshold; `100.0%` [16/16] within `±1 BPM`, `0` half/double errors, `0` false writes). Keep bounded `<=25`-row supervised BPM-only fills.
- **Unattended Key / Parent Genre / Subgenre Writes & Moves:** **`BLOCKED (SUPERVISED_ONLY)`** — Forbidden in `v2.2.8` regardless of small-sample score; all require explicit owner review and digest-bound approval.

---

## 2. Frozen Baseline & Independent Reference Benchmark (`docs/benchmark_v228_reference.{csv,json}`)

Before changing any decision rule, we froze the unmodified `v2.2.7.1` baseline (`4f86d43`) across all **2,295** isolated DB tracks, reconstructed the exact post-Gate-2/pre-Gate-3 and post-Gate-3 Sheets snapshots (`716` / `691` writes, `3,694` holds — matching live production exports to the exact single cell), and reconstructed the post-Gate-4 Source routing baseline (`837` evaluated, `781` metadata/authority holds).

### Dataset Composition (142 Exact-File-ID Tracks)

| Split | Tracks | Independent? | Purpose |
|---|---:|---|---|
| `held_out_acceptance` | 21 | Yes (21) | Frozen held-out evaluation set across Hardstyle, Rawstyle, Euphoric, Hardcore, Happy Hardcore, Frenchcore, Uptempo, Hard Techno, D&B, House, Dance & Club, Pop/Alt (Source + Vault). Never tuned on. |
| `dev_calibration` | 17 | Yes (17) | Separate independently audited dev/calibration set (including Beatport/Volumo/Trackify exact duration matches & owner-confirmed Frenchcore/Frenchtempo hybrids). |
| `diagnostic_adversarial` | 15 | Partial (11) | Named brief seeds (`Coone - DUM`, `Act of Rage - Living Fast` x3, `Saving Light (Hixxy Remix)`, `Da Tweekaz - Escape`, `PEYGAN - RELOAD`) + adversarial conflict/edition/false-doubling cases. |
| `routing_regression` | 5 | **No** | Exact 5 Gate 4 live move tracks (`parent_pilot_v2271.json`); routing regression only, strictly excluded from independent genre accuracy. |
| `provisional_user_crosscheck` | 24 | **No** | Remaining Gate 3 BPM fills (1 of the 25, `Back to Oldschool - CARV`, has an independent Beatport exact duration match in `held_out_acceptance`). Excluded from independent accuracy. |
| `stratified_library_sample` | 60 | **No** | Fixed-seed (`20261210`) stratified sample across Source & Vault strata for representative coverage/abstention reporting without fabricating labels. |

**Data Availability Disclosed Explicitly:**
- No local `Saving Light (Hixxy Remix)` WAV audio file exists on `/root` or `/sdcard/Download` (verified via filesystem search); evaluated strictly from cached DB candidates and `2.2.0` acoustic analysis without fetching Drive audio.
- `Peygan & Firelite - Famous` is absent from the 2,295-track live DB (present only as a synthetic unit fixture in `musicvault/fixtures/benchmarks.py`); `RELOAD - PEYGAN, RWF.flac` (`1C-xqD3OzJvT5L586zE7F2-gN1QyLaWvb`) is included in `diagnostic_adversarial` to verify `AR-PEYGAN-001` does not unconditionally override track evidence.
- Leakage guard (`trust_benchmark._check_leakage`) automatically excludes any field prediction whose winning provenance family overlaps the reference `evidence_family`.

---

## 3. Baseline (`v2.2.7.1`) vs Candidate (`v2.2.8`) Quality Metrics (Zero-Network Replay)

### Independent Benchmark Summary (`held_out_acceptance` + `dev_calibration` + `diagnostic_adversarial`, 49 independent tracks)

| Field | Unambiguous Labels (Hybrid/Amb) | Baseline Resolved -> Candidate Resolved | Baseline Exact Acc -> Candidate Exact Acc (Wilson 95% CI) | Coverage | Write-Eligible / False Writes | Conflict Detection |
|---|---:|---:|---|---:|---:|---:|
| **BPM** | 31 (5) | 14 -> **16** (+2) | 92.9% (13/14) -> **93.8% (15/16)** `[71.7%..98.9%]` | 45.2% -> **51.6%** | 4 / **0** | **4/4 (100%)** |
| **Key** | 19 (3) | 0 -> 0 | n/a (0/0) | 0.0% | 1 / **1*** | 5/6 (83.3%) |
| **Parent Genre** | 37 (8) | 9 -> 9 | 100.0% (9/9) -> **100.0% (9/9)** `[70.1%..100.0%]` | 24.3% | 0 / **0** | **3/3 (100%)** |
| **Subgenre** | 32 (7) | 7 -> 7 | 71.4% (5/7) -> **71.4% (5/7)** `[35.9%..91.8%]` | 21.9% | 0 / **0** | n/a |

*\*Key note:* The single `false_write` on Key is `Angerfist - Bad Attitude [171-E8].wav` (`1GvzPlmGVlHNEpyRxFfgnasZXeXtJdmA3`), where an earlier manual audio audit withheld Key due to region disagreement, whereas `2.2.0` local acoustic (`1A`, `MEDIUM`, `r=0.74, margin=0.26`) agreed with embedded tag `1A` and proposed filling the empty key cell. This directly validates keeping Key strictly **`SUPERVISED_ONLY`**.

### Field-Specific Diagnostics & Split Breakdown (`v2.2.8` Candidate)

- **BPM (`v2.2.8`):**
  - Exact integer: `15/16` (`93.8%`); `±1 BPM`: **`16/16` (`100.0%`)** (single `-1 BPM` delta is `Cake By The Ocean - DNCE`: ref `120` vs acoustic `119`, matching the manual audit note `"Tag 120, measured kick ~119"`).
  - Unresolved half/double errors: **`0`** (`0.0%`).
  - Split accuracy: `held_out_acceptance` `7/8 (87.5%, 95% CI 52.9%..97.8%)`; `dev_calibration` `4/4 (100.0%, 95% CI 51.0%..100.0%)`; `diagnostic_adversarial` `4/4 (100.0%, 95% CI 51.0%..100.0%)`.
  - Improvements vs baseline: **`+2`** (`Coone - Chaos & Crime.wav` and `Coone - Hyena.wav` rescued from false `153.8` 10ms-tag `tempo_conflict` -> exact `155 BPM`), **`0` regressions**.
  - Confidence calibration: `MEDIUM` `n=16`, `correct=15`, empirical `93.8%` (`95% CI [71.7%, 98.9%]`).
- **Key (`v2.2.8`):**
  - Under current policy (`SonoVault` disabled, `Audiometa` terms-not-cleared), `0/19` unambiguous independent keys resolve because `2.2.0` acoustic key intentionally abstains on low-certainty tracks and stale `2.0.7` acoustic keys are held (`49` library-wide).
  - Added `adjacent_camelot` diagnostic mismatch class in `key_benchmark.py` (strictly not counted as correct) and spelled-out sharp/flat enharmonic normalization in `matcher.py`.
- **Parent Genre (`v2.2.8`):**
  - `9/9 (100.0%)` exact parent accuracy, `0` cross-family errors, `100%` taxonomy consistency.
  - Split accuracy: `held_out_acceptance` `6/6 (100.0%, 95% CI 61.0%..100.0%)`; `dev_calibration` `1/1`; `diagnostic_adversarial` `2/2`.
  - Confidence calibration: `HIGH` `2/2 (100%, CI 34.2%..100%)`, `MEDIUM` `7/7 (100%, CI 64.6%..100%)`.
- **Subgenre (`v2.2.8`):**
  - Exact unambiguous accuracy `5/7 (71.4%, CI 35.9%..91.8%)`; **allowed hybrid match accuracy improved from `66.7%` (6/9) -> `75.0%` (6/8)** because wrong-recording `ISRC conflict` HDRR promotion (`Mainstream Hardcore` on `Hyperverb & Bumloco - Is This A Dream (Bumloco Remix)`) was eliminated!
  - Parent compatibility rate: **`100.0%`**. All existing owner `Frenchtempo / Hybrid (review)` overrides preserved.
- **Stratified Library Sample (60 tracks, fixed seed `20261210`):**
  - Resolved coverage: BPM `15/60 (25.0%)`, Key `2/60 (3.3%)`, Parent Genre `20/60 (33.3%)`, Subgenre `4/60 (6.7%)`. Dominant abstention reasons remain honest policy/evidence limits (`unresolved`, `provider_disabled_by_policy`, `provider_terms_not_cleared`).

---

## 4. Investigation of 160 BPM Clustering

Auditing all `1,154` `acoustic_analyses` rows in the frozen DB (`243` completed rows with integer `bpm == 160`):
- **No clamping or preferred-bin quantization exists in `acoustic.py`.** The analyzer evaluates `60..215 BPM` at `0.25 BPM` resolution with quadratic ACF peak interpolation.
- Top library integer BPM distribution reflects the hard-dance catalog naturally: `160 (243)`, `155 (136)`, `150 (113)`, `170 (58)`, `128 (50)`, `174 (29)`, `165 (29)`, `200 (24)`, `140 (22)`, `158 (18)`.
- Raw BPM breakdown among the `243` `bpm == 160` rows: `160.0` (186), `159.75` (39), `160.25` (12), `160.5` (4), `159.5` (1), `80.0` (1 — `Kind of Sick of Life - BoyWithUke`, Pop).
- `105` of those `243` rows have `embedded_bpm = 80` (half-time modern Rawstyle/Hardstyle tags) and `127` are already classified Hardstyle on the Sheet.
- **Confirmed genuine defect uncovered during investigation:** `acoustic.py:1783` (`2x pulse-subdivision prominence`) had previously doubled 5 Pop/Country tracks (`Beer Never Broke My Heart` 77->154, `Kind of Sick of Life` 80->160, `Haha, Hi` 85->170, `I Won't Let You Go` 76->152, `Kick The Dust Up` 86->172). `v2.2.8` guards `acoustic.py:1783` against uncorroborated 2x doubling on slow/non-DJ parent genres AND classifies existing uncorroborated octave jumps honestly as `half_double_ambiguity` (held for review, never auto-written).

---

## 5. Full 2,295-Track Decision Diff & 837-Track Source Routing Diff (`v2.2.7.1` -> `v2.2.8`)

### Full 2,295-Track Cached Authority Diff (Zero Network Calls)

| Field | Transition | Count | Root Cause & Verification |
|---|---|---:|---|
| `bpm` | `tempo_conflict -> VAL` | **38** | Exact 10ms-quantized `embedded_tag` beat-period agreement (`153.8 <-> 155`, `171.4 <-> 170`); `tempo_conflict` reduced `50 -> 12` while keeping all 5 Pop/Country false doublings & 7 genuine conflicts held. |
| `subgenre` | `VAL -> UNRES` | **6** | Wrong-recording `HDRR` candidates with local-file `ISRC conflict` stopped leaking through `candidate_field_values()` and `evaluate_hdrr_subgenre_policy()` (`Clockartz`, `D-Sturb & Warface`, `Hyperverb & Bumloco`, `Kronos`, `Rejecta`, `Manifest Destiny`). |
| `genre` | `UNRES -> VAL` | **1** | `One Last Midnight - Phuture Noize.flac` (`1KwbMuFl6v6d07cU6i4Mx6uTle32c1JUG`) resolved to `Hardstyle` via cleared `MusicBrainz` verified ISRC cross-verification. |
| `genre` | `provider_terms_not_cleared -> UNRES` | **6** | Clean attribution after `ISRC conflict` HDRR rejection. |

### Post-Gate-3 Live Sheet Plan Comparison

| Metric | `v2.2.7.1` Baseline (All 4 Fields) | `v2.2.8` Candidate (All 4 Fields) | `v2.2.8` Recommended (`--field bpm --fill-only`) |
|---|---:|---:|---:|
| Proposed writes | 691 (`648` BPM, `31` Key, `12` Subgenre) | 722 (`680` BPM, `31` Key, `11` Subgenre) | **680** (`680` BPM only; `42` non-BPM writes filtered out before digest, preserved in `full_ledger`) |
| Fill / Correction / Placeholder | 679 / 0 / 12 | 711 / 0 / 11 | **680 / 0 / 0** (`28` bounded batches `<=25` rows) |
| `tempo_conflict` holds | 50 | **12** | **12** |
| No-ops | 4,795 | 4,811 | 1,113 (BPM scope; 4,811 full 4-field) |
| Holds | 3,694 | 3,647 | 502 (BPM scope; 3,647 full 4-field) |

### Post-Gate-4 Source Routing Hold Comparison (837 Source Tracks)

| Hold Category | `v2.2.7.1` Baseline | `v2.2.8` Candidate | Explanation |
|---|---:|---:|---|
| `parent_genre_disputed` | **251** | **51** (-200) | Eliminated substring bug matching `"conflict"` inside fallback reason `"missing or conflicting"` on tracks with zero genre evidence. Genuine multi-parent conflicts (`Happy Hardcore + Hardcore`, etc.) remain disputed. |
| `parent_genre_unresolved` | 94 | **288** (+194) | Broad/empty embedded-tag tracks (`Dance`, `Electronic`, `DJ Library`) now honestly attributed as unresolved rather than disputed. |
| `parent_evidence_pending_provider` | 7 | **13** (+6) | Tracks awaiting pending genre authority no longer masked by false dispute. |
| `recording_identity_not_verified` | 201 | 201 | Unchanged — no identity relaxation. |
| `parent_evidence_excluded` | 134 | 134 | Unchanged — no licensing/disabled-provider relaxation. |
| `parent_genre_confidence_low` | 94 | 94 | Unchanged. |
| Ready to route (`eligible`) | 34 (+1 ambig dest) | 34 (+1 ambig dest) | Zero safety gate weakening. |

---

## 6. BPM-Only Field Filter, Typed Numeric BPM Writes & BPM Type Audit

1. **Pre-Digest Field Allowlist & Fill-Only Policy:** `musicvault sheet-batches --action prepare --field bpm --fill-only` (and menu option `60`, default safe path) filters executable cells **before** batching and SHA-256 digest computation while keeping the complete 4-field audit in `full_ledger` / `full_counts`. A mixed-field row contributes ONLY its allowed BPM cell. Queue manifest/digest/approval/preflight all bind `allowed_fields` and `fill_only`; `verify_queue_integrity()` and batch-digest approval binding refuse tampered queues or batch digests before any write.
2. **True Integer Numeric BPM Serialization (`numberValue`):** New v2.2.8 BPM `cell_writes` carry `value_type="number"` and serialize via `serialize_cell_value()` as Python `int` (`[[170]]`) under `valueInputOption="RAW"` so Google Sheets stores `userEnteredValue.numberValue`. Key/genre/subgenre remain `str` (`stringValue`). Post-write verification uses `read_cells_user_entered()` / `UNFORMATTED_VALUE` to verify BOTH canonical value and raw `numberValue` type (failing with `type_mismatch` if stored as string). Rollback restores original raw cell types (`empty` / `number` / `string`).
3. **Legacy Queue & Manifest Safety:** Existing `v2.2.7_sheet_batch_queue` payloads (lacking `value_type`) keep their historical digests, string semantics, and rollback compatibility without mutating a single legacy byte.
4. **Read-Only BPM Raw Cell Type Audit & Optional Repair Proposal:** `musicvault bpm-type-audit` (menu option `64`) audits raw BPM cell types read-only (`numeric_integer`, `string_integer`, `empty`, `formula`, `protected`, `numeric_float`, `string_non_integer`). Optional `--propose-repair` creates a separate bounded (`<=25` rows/batch), digest-bound type-only repair queue targeting ONLY unprotected non-formula `string_integer` cells, preserving exact integer values and restoring `stringValue` on rollback. Never executed automatically.
5. **Drive Per-Invocation vs Historical/Cumulative Counts:** `execute_parent_route_batch_plan` and `execute_master_parent_plan` keep cumulative journal `counts` intact (`historical_cumulative_counts`) while adding `invocation_counts` (`attempted_this_run`, `moved_this_run`, `skipped_already_moved`, `already_correct_this_run`, `held_or_failed_this_run`), printed explicitly in CLI output so repeat runs clearly show `moved=0, skipped_already_moved=5` alongside `Historical/cumulative moved: 5`.

---

## 7. Operator Checklist & Concise Workflow Summary

- **Recommended safe Sheet path:** `musicvault sheet-batches --action prepare --field bpm --fill-only --max-rows 25 --label bpm_pilot --file-id <EXACT_ID>` -> `--action preview` -> `--action approve --confirm-sha256 <DIGEST> --batch-id <BATCH_ID>` -> `--action run --batch-id <BATCH_ID>` -> verify `type_verified=True` and raw `numberValue` in Sheets -> `--action reconcile`.
- **Separate BPM type audit:** `musicvault bpm-type-audit --export` (read-only); optionally add `--propose-repair` for a separate digest-bound type-only repair queue.
- **Offline trust benchmark:** `musicvault trust-benchmark --export` (zero network, read-only).
- **DRY_RUN note:** Consistent with `v2.2.7.1`, guarded `sheet-batches --action run` relies on explicit digest-bound approval files independently of global `DRY_RUN=True`. This contract is preserved and explicitly documented rather than silently altered.

---

## 8. Regression Suite & Intentional Test Evolution Summary

- **Full isolated test suite:** **1,549 passed, 0 failed, 0 skipped, 0 xfailed, 0 errors** across all 111 test files (`388.76s` across 5 strictly disjoint isolated shards on the exact final code, plus focused `40 passed` run covering all 20 `v2.2.7.1` OS-lock/entry-point regressions + all 20 `v2.2.8` tests; see `docs/TEST_SUMMARY_v2.2.8.txt`).
- **New v2.2.8 test modules (20 tests):**
  - `tests/test_v228_metadata_intelligence_and_benchmark.py` (12 tests)
  - `tests/test_v228_bpm_filter_numeric_writes_and_drive_counts.py` (8 end-to-end tests using an API-shaped Google Sheets v4 fake transport with exact `userEnteredValue` semantics, fake Drive transport, default menu option `60` BPM-only fill-only check, and subprocess CLI entry-point checks)
- **Intentional test evolution (2 files, zero assertions weakened or skipped):**
  1. `tests/test_stage1_installer.py`: Updated version assertion `2.2.7.1` -> `2.2.8` for the release version bump.
  2. `tests/test_v225_rc2_integration.py` (`FakeSheets` helper only): Extended `FakeSheets` to maintain `self.raw_grid` (typed `int`/`str` returned by `UNFORMATTED_VALUE`) alongside `self.grid` (formatted `str` returned by `FORMATTED_VALUE`/`get_cell`), matching actual Google Sheets API v4 behavior without changing or weakening a single assertion across all 1,529 preserved tests.

---

## 9. Production Zero-Mutation Verification & Owner Termux Handoff

Pre-work and post-work SHA-256 verification of `/root/.config/musicvault/musicvault.db`, the five untracked production files, production `HEAD` (`4f86d43f90917e81446f8109295736699cabd77d`), and existing queues/approvals/rollback manifests/legacy journals confirmed **zero production mutation**:

| Production File | Pre-Work & Post-Work SHA-256 (Identical) |
|---|---|
| `/root/.config/musicvault/musicvault.db` (35,840,000 bytes) | `9369de6331b2a4758d02f3f13fb6fe0d6644bf000a483fcdca55f0c037b0db24` |
| `/root/Music-Organiser-Google-Drive-/35.` | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| `/root/Music-Organiser-Google-Drive-/completion_pre_223.csv` | `c58b960716d5522efab074780fc62e63bbabce6c288434bfd75b1a52859bd31c` |
| `/root/Music-Organiser-Google-Drive-/completion_pre_223.json` | `5c003579c7966de516b015df3047e381c70bc8384bbc261900d66736247ee8de` |
| `/root/Music-Organiser-Google-Drive-/metadata_report_222.json` | `e75008f9f05b9897686b355242b61a3d2dda4a0d1049620ace176c2519ae5a97` |
| `/root/Music-Organiser-Google-Drive-/parent_route_plan_222.json` | `5fe73055d7c231d53267e466811e0974090af76a6ba9197b0cfd8f2676b96e93` |

### Exact Verified Termux Owner Handoff Commands (DO NOT EXECUTE LIVE BY AGENT)

> Use **only** `.venv/bin/musicvault` (never `/usr/local/bin/musicvault`). Keep `.env` untouched (`DRY_RUN=True`); pass `DRY_RUN=False` inline ONLY on a single owner-approved live batch command.

```bash
# 1. Consistent read-only SQLite backup on current v2.2.7.1 + hash record
cd /root/Music-Organiser-Google-Drive-
.venv/bin/musicvault backup --label pre_v228
sha256sum ~/.config/musicvault/musicvault.db ~/.config/musicvault/musicvault.db.pre_v228_*.sqlite

# 2. Fetch and detach-checkout the pinned release/v2.2.8 candidate commit (after reviewing diff)
git fetch origin release/v2.2.8
git rev-parse origin/release/v2.2.8   # Confirm exact published release/v2.2.8 SHA
git checkout --detach origin/release/v2.2.8

# 3. Editable install into authoritative venv and verify version/status (read-only)
.venv/bin/pip install --no-build-isolation --no-deps -e .
(cd /tmp && /root/Music-Organiser-Google-Drive-/.venv/bin/musicvault --version)
.venv/bin/musicvault status

# 4. Read-only offline trust benchmark & read-only live Sheet BPM raw cell type audit
.venv/bin/musicvault trust-benchmark --export
.venv/bin/musicvault bpm-type-audit --tab Tracks --export

# 5. First production pilot: small exact-ID BPM-only fill-only numeric batch (e.g. 2-3 reviewed IDs)
.venv/bin/musicvault sheet-batches --action prepare --field bpm --fill-only \
  --label v228_bpm_pilot --tab Tracks --export \
  --file-id <EXACT_ID_1> --file-id <EXACT_ID_2>
.venv/bin/musicvault sheet-batches --action preview \
  --queue-path <QUEUE_JSON> --batch-id v228_bpm_pilot-b001 --tab Tracks
.venv/bin/musicvault sheet-batches --action approve \
  --queue-path <QUEUE_JSON> --confirm-sha256 <QUEUE_SHA256> --batch-id v228_bpm_pilot-b001

# Owner-authorized single-batch live run (check raw numberValue + unrelated-cell snapshot):
DRY_RUN=False .venv/bin/musicvault sheet-batches --action run \
  --queue-path <QUEUE_JSON> --batch-id v228_bpm_pilot-b001 --tab Tracks

# Repeat-run zero-write verification + read-only reconcile + verify raw numberValue in Sheets:
DRY_RUN=False .venv/bin/musicvault sheet-batches --action run \
  --queue-path <QUEUE_JSON> --batch-id v228_bpm_pilot-b001 --tab Tracks
.venv/bin/musicvault sheet-batches --action reconcile --queue-path <QUEUE_JSON> --tab Tracks
.venv/bin/musicvault bpm-type-audit --tab Tracks
```

- **Separate optional type-only repair pilot (only if owner explicitly approves later):** `.venv/bin/musicvault bpm-type-audit --tab Tracks --propose-repair --file-id <EXACT_ID> --export`, then preview/approve/run separately from empty-cell BPM fills.
- **No automatic execution of remaining nominal BPM fills (`648` -> `680`)** until owner signs off on the small exact-ID numeric pilot, raw `numberValue` read-back, unrelated-cell snapshot, and a separate bounded `<=25`-row pilot approval.
- **Key / Parent Genre / Subgenre:** Read-only review only in `v2.2.8`; explicit owner review and digest-bound approval required before any writes or folder moves. Live rollback testing only by separate explicit owner authorization.
