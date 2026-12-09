# MusicVault v2.2.4 — Release report

## 1. Publication

| Item | Value |
| --- | --- |
| Release branch | `release/v2.2.4` |
| Code commit | `88f69ba3e03493ff4b4907fcbab0a48a97ca70e7` |
| Base | `release/v2.2.3.1` at `6861af643af0088a1cd9ccfaee426f526ac45618` |
| Version | `2.2.4` (`musicvault.__version__`, `setup.py`, `install.sh` banner) |
| `main` and earlier release branches | unchanged |

Full test result: **1,347 passed, exit 0** (`python -m pytest -q`, 3 min 21 s).
Baseline was 1,240 passed; this release adds **107** tests:

| File | Tests |
| --- | --- |
| `tests/test_v224_tempo_resolution.py` | 28 |
| `tests/test_v224_key_provenance.py` | 16 |
| `tests/test_v224_guided_advance.py` | 16 |
| `tests/test_v224_progress_accounting.py` | 14 |
| `tests/test_v224_suggested_subgenre.py` | 14 |
| `tests/test_v224_parent_routing.py` | 13 |
| `tests/test_v224_integration.py` | 6 |

Two older tests were deliberately changed:

- `tests/test_v223_tempo_audit.py::test_a_160_bpm_pop_track_is_a_cluster_hold_not_a_silent_rewrite`
  asserted the behaviour this release corrects (a Pop label holding a strong 160 BPM measurement). It
  now asserts `keep`, the `genre_assumption_conflict` class, `genre_used is False`, the cluster
  verdict still reported and the value unchanged.
- `tests/test_stage1_installer.py` pins the exact package version; it now pins `2.2.4`.

## 2. Root causes and fixes

### 2.1 Existing metadata was counted as a new discovery (critical)

`sheets_sync.build_tracks_write_preview` and `rules.planned_row` read only the Sheet row. Durable
`field_decisions`, `manual_field_locks` and unresolved `metadata_conflicts` were invisible, so 661 of
665 BPM proposals repeated a resolved value and were labelled "newly resolved", and four proposals
contradicted a resolved value.

Fix: the planner loads durable authority once per sheet and consumes it as authority.
`rules.planned_row(field_authority=...)` keeps the decision's own level, reason and state, so a
HIGH_LOCKED transfer is not downgraded. `field_contract.evaluate_change` classifies every allowed
write (`existing_transferred`, `newly_resolved`, `confidence_upgrade`, `correction`) and holds a
disagreeing proposal (`durable_conflict`), a manual lock, an unresolved stored conflict, an
unresolved identity and an unresolved tempo question.

The four production conflicts are held for review with their stored value, proposed value and
decision state. The engine does not decide which side is right.

### 2.2 Durable keys appeared as missing evidence

A durable key was never injected into the proposal, so a file with no current key candidate reached
`planned_row` with an empty value and got a "no evidence" review state.

Fix: `_apply_durable_proposal` fills an empty or placeholder proposal field from a usable durable
decision, and a durable transfer does not re-run new-evidence sufficiency or provider-term checks for
a value already stored under those terms. The review cell now records `durable_decision` as the
source and the decision's state.

### 2.3 Key provenance misrepresentation

`acoustic.py` labels the first-party candidate `ISRC supported` / `Duration supported` when the file
carries an ISRC or a duration. That is a statement about file identity. `key_recovery` read it as a
recording-level catalogue match, and the apply path stored `key_recovery:<provider display name>`.

Fix: first-party acoustic evidence is `exact_file`, never `identity_verified`. Provenance is a
structured label (`acoustic:local_acoustic:own_file:HIGH`, `catalogue:musicbrainz:ISRC
supported:MEDIUM`, `acoustic+catalogue:...`, `:stale_analyzer`). `key_recovery_audit` applies the same
guard. A key apply proves BPM preservation (`bpm_values_preserved`, `bpm_values_written: 0`).

### 2.4 Tempo ambiguity was one bucket

Fix: `tempo_resolution.resolve_tempo` returns an integer BPM, an action and exactly one class (weak
rhythmic evidence, half/double ambiguity, genre-assumption conflict, independent-source disagreement,
variable tempo, rounding, analyzer limitation). A correction needs independent or embedded
corroboration. A specialist category outranks a broad Pop/Dance/Club label. No universal Hardstyle
minimum, no snapping to 150/155/160.

### 2.5 Parent routing effectiveness

Fix: `parent_routing_audit.audit_parent_routing` puts every in-scope track in exactly one category and
asserts the categories sum to the track count. `reconcile_blocked_resolved` separates a legitimate
block (identity, dispute, licensing, missing folder) from an engine limitation (legacy gate, an
unrelated pending provider holding a parent decision). `plan_safe_parent_routes` proposes HIGH/MEDIUM
routes with the same thresholds and identity protection, no subgenre requirement, folder creation as a
proposal only and a stable digest.

### 2.6 Progress accounting

| Confirmed defect | Fix |
| --- | --- |
| Completion dashboard 0 processed after 2,295 tracks | `build_completion_report(progress=...)`; the dashboard reports the real denominator |
| Master Sheet planning: heartbeats only | `build_tracks_write_preview(progress=...)` and `build_master_sheet_plan(progress=...)`; the planner reports each row |
| Key recovery 4,590 processed out of 2,295 | each stage owns its counters and denominator; a stage cannot exceed its own total |
| Refused execution reported as completed | `STATE_REFUSED` and `refuse(reason, code=...)`; a recorded refusal can never finish `completed` |
| Apply used library size | apply denominators are the approved action count |

`0/2295` reports `percent: null` and `eta_seconds: null`. It never reports 100%.

## 3. Changed and added modules

Added:

- `musicvault/core/tempo_resolution.py`
- `musicvault/core/key_provenance.py`
- `musicvault/core/parent_routing_audit.py`
- `musicvault/core/suggested_subgenre.py`
- `musicvault/core/advance.py`

Changed:

- `musicvault/core/field_contract.py` — contract v2.2.4: recovery classes, provenance classes,
  fail-closed authority, `authority_lookup_failed`, `resolved_value`.
- `musicvault/core/rules.py` — `planned_row(field_authority=...)`, `usable_authority_decisions`.
- `musicvault/core/sheets_sync.py` — authority-first planning, per-field outcomes, `field_plans`,
  authority fail-closed, progress callback, durable transfer counting.
- `musicvault/core/master_sheets.py` — outcomes pass-through, `field_plans`, progress callback.
- `musicvault/core/completion.py` — `core_completion`, `sheet_writes`, authority and completion rows
  in the CSV export, progress callback.
- `musicvault/core/tempo_audit.py` — audit actions from `tempo_resolution`, `ambiguity_classes`.
- `musicvault/core/key_recovery.py` — evidence attribution, `provenance_detail`, BPM preservation.
- `musicvault/core/key_recovery_audit.py` — first-party guard, identity claim from the supporting
  evidence, `evidence_class` per plan item.
- `musicvault/core/live_progress.py` — stage scope, refusal state, counters `planned`/`applied`/
  `refused`, `set_total`.
- `musicvault/cli/v223.py` — progress wiring for Sheet plan/execute, completion and key-only stages;
  menu 46-49 entry points.
- `musicvault/cli/menu.py` — options 46-49 and the guided-advancement and key-provenance prompts.
- `musicvault/__init__.py`, `setup.py`, `install.sh`, `CHANGELOG.md`.

## 4. Schema and migration

- **No database schema change.** No new table, no column change, no migration step.
- The durable decisions, manual locks, conflicts and acoustic rows are read, not altered.
- Key provenance remediation rewrites `field_decisions.reason` text only, under a digest approval and
  a journal; no key value changes, no row is deleted.
- The live-progress record schema is `v2.2.4_live_progress`. A second-terminal reader skips records
  written by an older process; it never misreads them. Old records can be deleted safely.

## 5. Termux upgrade

```
cd ~/Music-Organiser-Google-Drive-        # your existing checkout
git fetch origin
git checkout release/v2.2.4
git pull --ff-only origin release/v2.2.4
python -m pip install -r requirements.txt
python -c "import musicvault; print(musicvault.__version__)"   # must print 2.2.4
```

No research reset, no Scan, no re-analysis and no cache deletion is required to use this release. All
previously collected evidence and checkpoints stay valid.

## 6. Production acceptance sequence

Run these in order. Every step is read-only until step 5.

1. **Backup** (§8). Do this first.
2. **Menu 44 — completion dashboard.** Confirm the progress line counts up to 2,295 (not 0) and that
   `core_completion` counts BPM + key + parent genre only. Export JSON and CSV.
3. **Menu 27 — Master Sheet preview.** Confirm the progress line counts rows (not heartbeats) and
   that the outcome block reports existing transfers, new discoveries, upgrades, corrections and
   authority holds separately. Confirm `Durable decisions transferred` is non-zero and that the four
   known conflicts appear under holds. Do not execute.
4. **Menu 47 — key provenance audit.** Expect `provenance correction required` for first-party
   acoustic decisions. Build the reason-only plan, read it, and approve only its digest.
5. **Menu 46 — guided advancement.** Read the plan, then approve the safe recovery digest. Confirm
   the run reports `applied`, `refused` and measured before/after by exact file ID. A wrong digest
   must be refused with `approval_mismatch`.
6. **Menu 48 — parent routing audit.** Confirm the categories sum to the library count and read
   `unrelated provider activity` with its family list. Do not lower a threshold.
7. **Menu 49 — Suggested Subgenre.** Confirm artist-derived suggestions are never HIGH and that
   subgenre stays optional.
8. **Menu 8 — tempo audit.** Confirm the ambiguity classes and that the named examples keep their
   measured value unless corroborated.
9. Only after 2-8 read as expected: approve a small Master Sheet field plan (menu 27 with one field)
   and execute it through menu 28 with its exact digest and a journal.

## 7. Expected report filenames

| Step | Default file |
| --- | --- |
| Completion dashboard JSON | `completion_report_223.json` (menu default; any name works) |
| Completion dashboard CSV | `completion_report_223.csv` |
| Master Sheet plan | `master_sheets_plan_223.json` (or `--export-json`) |
| Guided advancement plan/run | `guided_advance_224.json` |
| Key provenance audit/plan | `key_provenance_224.json`, `key_provenance_224_apply.json` |
| Parent routing audit | `parent_routing_audit_224.json` |
| Suggested subgenre | `suggested_subgenre_224.json` |
| Journals | `guided_advance_224.jsonl`, `key_provenance_224.jsonl`, master Sheet/parent journals |

## 8. Backup and rollback

Backup before any local apply:

```
cp ~/.config/musicvault/musicvault.db ~/musicvault_backup_$(date +%Y%m%d_%H%M%S).db
```

(Use your configured database path if it differs; the config directory is the one `MUSICVAULT_CONFIG_DIR`
points at, otherwise the default config directory.)

Rollback the release:

```
git checkout release/v2.2.3.1
python -m pip install -r requirements.txt
```

Rollback a local metadata apply: the journal written by the run names every file ID and field. A key
provenance remediation journal keeps the original reason text, so its effect can be reversed by
re-applying the original text. No rollback deletes a decision or an evidence row.

Rollback a Sheet write: use the existing rollback path (menu 29) with the manifest ID from the
execution journal. It restores the recorded before-values and verifies the readback.

## 9. Known limitations

- No live Google Drive, Sheets or production database run was made during development. This release
  was verified with unit, regression and production-shaped fixture tests only.
- The production figures in `docs/FINDINGS_v2.2.4_production.md` are explained from code paths. They
  are not re-measured, and no synthetic percentage is presented as a production improvement.
- `apply_key_provenance_remediation` corrects reason text. A decision whose key was accepted from a
  stale first-party analyzer is classified `reanalysis_required` and is left for a targeted re-analysis
  run; this release does not silently re-analyse.
- Per-field Sheet approval plans (`field_plans`) carry an advisory digest. The executable digest comes
  from rebuilding the preview with that field and the listed file IDs, which is the documented path.
- The parent safe-route plan is a plan. Applying it still needs the existing parent route batch
  approval and the existing folder-creation approval.
- A second-terminal monitor ignores records written by a pre-2.2.4 process (schema mismatch).
- `build_completion_report` still derives resolver fields from stored evidence on each run; it does not
  persist a resolver snapshot.
