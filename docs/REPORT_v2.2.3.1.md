# MusicVault v2.2.3.1 — BPM measurement contract hotfix

Targeted production hotfix on top of `release/v2.2.3` (commit
`25890671173807ef45398b2871e9da9fea984c6b`). Published to `release/v2.2.3.1`.
`main` and the previous release branches are untouched. No Sheet write and no Drive movement were
performed by this release.

## Confirmed failure

Menu option 6 ("Targeted metadata recovery plan"), scope `all`:

```
TypeError: float() argument must be a string or a real number, not 'dict'
```

Traceback path: `musicvault/core/evidence_recovery.py` → `classify_evidence_reuse()` →
`_classify_track()` → `_disagreement_values()` (line 308 in v2.2.3).

## Root cause

`musicvault/core/rules.py` `cluster_bpm_candidates()` (lines 929–932 in v2.2.3) returns
`raw_measurements` as **structured measurements**:

```python
raw_measurements = [
    {"family": fam, "raw_bpm": v_num, "verification": v_st}
    for v_num, fam, v_st in matched
]
```

That contract is consumed by `build_track_proposal()` (`bpm_raw_measurements`), coverage, and pinned
by existing tests (`test_v203_remediation.py`, `test_v204_spreadsheet_intelligence.py`,
`test_v205_evidence_and_replay.py`).

`evidence_recovery._disagreement_values()` instead treated each entry as a bare number:

```python
values = sorted({str(int(round(float(v)))) for v in info.get("raw_measurements") or [] ...})
```

`float({...})` therefore raised `TypeError` on the first measurement. The branch is reached for a
`(track, field)` pair with **no accepted BPM value**, i.e. precisely the tracks whose BPM candidates
conflict. Any library containing one such track — the normal reason a BPM sits in the backlog —
crashed the whole preview, so scope `all` failed deterministically.

## Fix

1. **One documented contract and accessor** (`musicvault/core/rules.py`):
   `BPM_MEASUREMENT_VALUE_KEY = "raw_bpm"` and

   ```python
   def bpm_measurement_value(measurement) -> Optional[float]
   ```

   It returns the numeric BPM of a structured measurement, still accepts a bare number or numeric
   string written by an older release, and returns `None` for a mapping without `raw_bpm`, `None`,
   a non-numeric string, booleans, `NaN` and infinity. `cluster_bpm_candidates`' docstring now states
   the contract explicitly.

2. **Recovery reads numbers, not entries** (`musicvault/core/evidence_recovery.py`):
   `_disagreement_values()` iterates measurements, calls `bpm_measurement_value()`, and returns
   `(values, corroborated, excluded)`. A malformed entry is described (index, value type, a bounded
   representation) and excluded, never coerced.

3. **Explicit reporting**:
   - per entry: `excluded_measurements` count and a `malformed_bpm_measurement` block;
   - per report/plan: `excluded_measurements` list, `counts.excluded_bpm_measurements`;
   - CLI/menu plan output prints `Excluded measurements:` when non-zero.

4. **Per-track isolation**: `classify_evidence_reuse()` wraps `_classify_track()`. A track whose
   stored evidence cannot be evaluated becomes a reported exclusion
   (`errors`, `counts.excluded_tracks`, `CATEGORY_CLASSIFICATION_ERROR` hold with
   `blocks: classification_error_excluded`) instead of aborting the library pass. The error type and
   message are stored in the plan; nothing is written and no value is proposed for that track.

5. **Version**: `musicvault.__version__` = `2.2.3.1`, matching `setup.py` and the `install.sh`
   banners (the version-consistency test enforces this).

### Preserved behaviour

- BPM output stays an **integer** display value (`bpm_info["display_int"]`, `format_display_bpm`).
- Half/double-tempo corroboration is unchanged: `octave_adjusted`, `direct_families`, raw float
  measurements and family provenance are preserved; the resolved tempo is still `MEDIUM` unless two
  direct families agree.
- `EVIDENCE_RECOVERY_VERSION` deliberately stays `"v2.2.3"`: the plan schema and digest basis are
  unchanged, so an approved v2.2.3 plan still validates and applies. New keys are additive and are
  not part of `compute_recovery_plan_sha256`.
- Apply remains local-only (`field_decisions`), never touches `tracks` tags, Sheet, Drive, provider
  calls, research state or caches. Manual locks and `USER_LOCKED`/`HIGH_LOCKED`/`VERIFIED`
  decisions stay protected.
- No schema migration, no research reset, no migration of existing databases, journals or
  checkpoints.

## Consumer audit (`raw_measurements` / `bpm_raw_measurements`)

| Consumer | State |
| --- | --- |
| `evidence_recovery._disagreement_values` | **Defective** — `float(entry)`; fixed to use `bpm_measurement_value` |
| `rules.field_decision` (line ~1630) | Truthiness check only (`bpm_info["raw_measurements"]`); safe |
| `coverage._resolve_col_provenance` | Read `m["family"]` behind an `isinstance` guard; now additionally requires a numeric `raw_bpm` |
| `coverage.decisions` | Passes `bpm_raw_measurements` through as `raw_measurements` in the field view; no numeric coercion |
| `rules.build_track_proposal` | Publishes `bpm_raw_measurements` unchanged; no numeric coercion |
| `tempo_audit`, `key_recovery_audit` | Use analyzer-analysis fields (`raw_bpm` of the acoustic record), not this contract |

No other module performed arithmetic on measurement entries, so there was a single defect site.

## Option 36 (key-only recovery)

Option 36 calls `run_key_only_recovery` → `key_recovery_audit.plan_key_only_recovery`, which builds
its own key-hold audit. Inspection and a regression test confirm that module does not import
`evidence_recovery`, does not call `_disagreement_values` and contains no `raw_measurements`
reference; its summary reports `bpm_values_touched: 0`. Option 36 was not affected and remains
BPM-preserving.

## Verification

Environment: Python 3.12.3, `pytest 9.2.0`, isolated temporary HOME/config/DB per test, external
sockets blocked. The two tests that build FLAC fixtures need ffmpeg; the CI/dev host image used here
has none, so the baseline was run with `FFMPEG_BINARY` pointing at a capability-validated static
binary (otherwise those two fail with "This test needs a working ffmpeg" — an environment gap, not a
code failure).

- **Full suite**: `1,181 passed` — the complete existing `1,159`-test baseline plus `22` new
  regression tests. Exit status `0`.
- **New regression tests** (`tests/test_v2231_bpm_measurement_contract.py`):
  - structured measurements and the `raw_bpm` accessor;
  - conflicting BPM candidates produce a plan instead of a crash;
  - half/double-tempo resolution keeps integer BPM, confidence and provenance;
  - malformed measurements are excluded, reported and never invented;
  - one unclassifiable track is excluded while the plan completes;
  - whole-library recovery preview (`scope="all"`) reports holds/recovery and leaves the database
    untouched;
  - the real CLI subcommand `metadata-recovery-plan --scope all` runs end to end;
  - the real interactive menu option 6 runs end to end;
  - option 36 does not share the affected path.
- **Manual end-to-end check** against a seeded library with one conflicting-BPM track, one clean
  track and one track with no evidence:
  - CLI: `metadata-recovery-plan --scope all` → exit `0`, 3 tracks evaluated, 2 holds, digest
    `9575fa3c4340c9e2…`;
  - interactive: menu option 6 with scope `all` → same 3 tracks, 2 holds, identical plan digest
    `9575fa3c4340c9e2…`, no `failed` line;
  - the conflicting track is held under `bpm` (unresolved provider disagreement) — the exact input
    that crashed v2.2.3.

## Known limitations

- The fix reads the number, it does not repair bad stored data. A measurement that has no usable
  `raw_bpm` (e.g. `null`, `"n/a"`, `NaN`, `inf`) is excluded and counted; if it was the only
  measurement for a field, that field simply stays unresolved.
- `excluded_measurements` reports the *shape* of the malformed entry (index, type, bounded
  representation), not which provider wrote it when the entry no longer carries a family.
- A track excluded by the per-track guard is reported with the error type/message but its fields are
  neither classified nor proposed; rerun after correcting the stored record.
- Option 6 is still read-only: approving and applying a plan remains a separate, digest-confirmed
  step, and apply continues to write only the local metadata authority.
- Acoustic-analysis `raw_bpm` (tempo audit) is a different record and was not changed.

## Upgrade instructions

1. Fetch the hotfix branch/tag and check out `release/v2.2.3.1` (or pull the tag) over the existing
   v2.2.3 installation:
   ```
   git fetch origin
   git checkout release/v2.2.3.1
   pip install -e .        # or ./install.sh on Termux, which re-verifies dependencies
   ```
2. No database migration, no re-scan and no research reset are required. The existing
   `musicvault.db`, journals/rollback manifests, manual locks, artist rules and cached candidates
   are used as-is.
3. Re-run menu 6 (or `musicvault metadata-recovery-plan --scope all`) — the previously crashing
   library should now produce a plan. Read `Excluded measurements:` / `Excluded tracks:` and the
   plan JSON's `excluded_measurements` / `errors` before approving a digest.
4. Any plan JSON produced by v2.2.3 remains valid; its digest basis did not change, so an already
   approved plan can still be applied with `metadata-recovery-apply --confirm-sha256`.
5. Rollback is a plain checkout of `release/v2.2.3` / the previous commit; this hotfix changes no
   schema and no stored data by itself.

Hotfix commit: `a8e958ddf4c5305495133c154964f0eb83e2d78e` on `release/v2.2.3.1`
(parent `25890671173807ef45398b2871e9da9fea984c6b`).
