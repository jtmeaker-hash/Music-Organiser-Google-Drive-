# MusicVault v2.0.6.4 — Handover

Offline verification, routing diagnostics and resume reporting.

This note records what was **verified in the development workspace**, what was **reported by
production run 5 but not re-validated here**, and what is **deliberately deferred**. Numbers from
run 5 are quoted as reported inputs; they were not reproduced.

---

## 1. Environment and baseline

### What was available

| Item | Status |
| --- | --- |
| Engineering baseline | `origin/feature/v2.0.6` @ `97fb3c5` ("MusicVault v2.0.6.3") |
| Development branch | `freebuff/v2064-dev`, created at that commit |
| Production DB `/root/.config/musicvault/musicvault.db` | **Not accessible** (permission denied; different host) |
| Production repo `/root/Music-Organiser-Google-Drive-` | **Not accessible** |
| Backup `MusicVault_Backup_20261202_212222.tar.gz` | **Not accessible** (restoration not tested here) |
| Summary `v2063_prod_process_summary.json` | **Not accessible** |

`main` contains only `README.md`. The engine lives on the `feature/*` branches; `feature/v2.0.6`
is the v2.0.6.3 baseline. Nothing was taken from production or any other chat's worktree.

Because the database and backup were unavailable, all work in this release is either (a) a
correction proven by unit tests against fixtures, or (b) a read-only diagnostic that runs on your
machine against your own DB. **No production figures were recomputed, and no migration or data
change was applied.**

### Baseline test results

Run exactly as CI does (isolated `HOME`, isolated `MUSICVAULT_CONFIG_DIR`, no cloud keys,
external sockets blocked by `tests/conftest.py`):

```
122 passed, 3 failed        (before changes)
134 passed, 3 failed        (after changes; +12 new tests)
```

The three failures are **environmental, not regressions**, and are identical before and after:

| Test | Cause |
| --- | --- |
| `test_stage1_installer.py::test_installer_dry_run_system_editable_and_preserves_config` | `install.sh` verifies imports against the *system* interpreter; `mutagen` is only in the venv and `sudo` is unavailable here |
| `test_v206_acoustic_licensing_and_orchestration.py::test_v206_flac_midfile_seeking_...` | Calls `/usr/local/bin/ffmpeg`, which is not installed and cannot be installed without root |
| `test_v206_acoustic_licensing_and_orchestration.py::test_v206_combined_hydration_key_policy_...` | Same `ffmpeg` dependency |

These three should be re-run on Termux/Debian where `ffmpeg` and a writable system Python exist.
They were not modified to pass.

---

## 2. Changes in this release

No thresholds, algorithms, provider policy, migrations or schema were changed. No live Drive or
Sheets calls are possible from any code path touched here.

### 2.1 Duration no longer overrides an exact ISRC — `musicvault/core/matcher.py`

`verify_candidate` previously ran the duration check **before** the ISRC equality check:

```python
# before
if l_isrc and c_isrc and l_isrc != c_isrc: return "ISRC conflict"
if duration_differs:                       return "Duration conflict"   # <-- wins over ISRC
if l_isrc and c_isrc and l_isrc == c_isrc: return "ISRC supported"     # unreachable
```

A track whose local runtime differed from the catalogue (trim, encoding, tag rounding) was therefore
rejected as `Duration conflict` **even though the ISRC proved it was the same recording**. Because
`Duration conflict` candidates are excluded from `RECORDING_STATES` in `coverage.decisions()`,
`researcher`, `replay` and `artist_rules`, this suppressed genuine identity matches from every
downstream decision.

Now:

1. exact ISRC equality → `ISRC supported`
2. differing ISRC → `ISRC conflict`
3. no ISRC → the unchanged `max(3.0, 2%)` tolerance → `Duration supported` / `Duration conflict`

The numeric tolerance is untouched, so this cannot inflate acceptance: it only stops a *stronger*
piece of evidence (ISRC) from being overruled by a *weaker* one (runtime).

### 2.2 Edition divergence is labelled as an edition conflict — `musicvault/core/matcher.py`

When the local title carries an explicit length marker (`Extended Mix`, `Radio Edit`) and the
candidate does not repeat it, and the runtimes diverge, `verify_recording_candidate` now returns
`Version conflict` rather than `Duration conflict`. This matches the handover requirement to
"distinguish remixes, edits and extended mixes".

Both `Version conflict` and `Duration conflict` are non-accepted states, so routing and sheet
eligibility are unchanged — only the diagnostic label is corrected. When **both** sides carry the
same edition marker, a runtime divergence is still reported as `Duration conflict`.

### 2.3 Routing blocker breakdown — `musicvault/core/coverage.py`

The coverage summary now contains a `routing` block for each of `source`, `destination` and
`unique`:

```json
"routing": {
  "source": {
    "authority": "full_folder_inventory",
    "routes": { "review_or_incomplete": 812, "preview_ready": 1, "sheet_mapping_hold": 27, "...": 0 },
    "blockers": {
      "review_or_incomplete": {
        "tracks": 812,
        "fields": {
          "genre": { "missing_evidence": 300, "candidate_only": 512 },
          "subgenre": { "candidate_only": 700, "conflict": 12 }
        }
      }
    }
  }
}
```

* Route counts are per scope, so source-only and destination-only tracks are never combined.
* Every non-ready route reports which fields block it, bucketed as `missing_evidence`,
  `conflict`, `candidate_only` or `terms_hold`. Fields that are `verified` are omitted.
* `authority` is `degraded_no_folder_inventory` whenever the Drive folder inventory is empty (which
  is always the case for a fully offline run). In that state destination-side routes cannot be
  resolved, and the label says so instead of reporting a misleading blocker count.

This is the answer surface for "why is only one track routing-ready": run it on your DB and read
`routing.<scope>.blockers`.

### 2.4 Pause state is explained instead of generic — `musicvault/core/process.py`

Previously any of three different conditions produced `status: "paused"` with the same sentence
`"Provider work deferred or invocation limit reached."`, which is what makes
`paused` + `work_remaining: false` + `eligible_*: 0` look contradictory.

`classify_pause_state(...)` now distinguishes:

| Condition | `reason` |
| --- | --- |
| eligible hydration/research > 0 | `Immediate eligible work remains: hydration=N, research=M (invocation limit reached before completion).` |
| enrichment backlog > 0 | `N enrichment item(s) deferred by provider cooldown/quota (next due <utc>); none are due now.` |
| all providers unavailable | `Paused while all research providers were unavailable or cooling down.` |
| none of the above | `status: complete`, empty reason |

The summary also gains `progress_breakdown` with every counter
(`immediate_eligible_hydration`, `immediate_eligible_research`, `deferred_enrichment_pending`,
`deferred_next_due_utc`, `all_providers_unavailable`) so the pause decision can be reconciled
against the totals a caller already holds.

### 2.5 Version

`musicvault.__version__` → `2.0.6.4`, and the installer test's version assertion updated to match.
`ACOUSTIC_ANALYZER_VERSION` is deliberately **left at `2.0.6.3`** so this release does not mark
existing acoustic analyses as outdated (which would otherwise trigger a mass re-analysis).

---

## 3. Phase findings

These are conclusions from reading the code at `97fb3c5` plus the tests in this workspace. Where a
conclusion depends on run-5 inputs, it is marked *reported*.

### Phase 1 — Offline reconciliation

Already implemented and substantially complete in `musicvault/core/replay.py`:

* `enforce_offline_network_guard` monkey-patches `requests.Session.request`,
  `requests.Session.send` and `urllib.request.urlopen` to raise, and counts blocked attempts.
* Dry-run (default) runs on a disposable SQLite copy, so the target DB gets **0 mutations**.
* `--apply` requires a verified backup (`--create-backup` / `--backup-file`) unless
  `allow_unbacked_sandbox`.
* `replay_runs` / `replay_work` give resumable batches; reruns are idempotent by construction
  (existing rows are only updated when a value actually differs).
* Manual locks are read from `field_decisions` and preserved.

The v2.0.6.4 addition here is the duration/ISRC correction in §2.1–2.2, which changes which stored
candidates are eligible for promotion in the first place. Everything else in Phase 1 already met
the "offline, deterministic, resumable, idempotent" requirement.

### Phase 2 — Provider recovery

**SonoVault 623 disabled — this is a licensing restriction, not quota exhaustion.**
`coverage._disabled_families()` excludes families listed in `DISABLED_RESEARCH_PROVIDERS`, and
`licensing.resolve_cleared_families()` returns `False` for `sonovault` whenever
`SONOVAULT_PLAN_TIER != "paid"`:

> `"Blocked by SonoVault ToS Section 7: Free Tier permits 30-day transient cache only, not permanent sheet export"`

`PROVIDER_LICENSING_REGISTRY["sonovault"]` is `TIER_GATED_SECTION_7` with
`allows_raw_cache: false` and `allows_permanent_sheet_write: false`. Quota is a separate mechanism
(persisted quota blocks cleared explicitly by `musicvault clear-quota`). So the 623 exclusions are
evidence-use/policy exclusions and must **not** be "recovered" by clearing quota.

**MusicBrainz 83 rate-limits in 154 attempts, AudioMeta 45 in 1859.** `providers/base.py` already
parses `Retry-After` (RFC 9110 delta-seconds and HTTP-date) and `RateLimit-Reset`, never shortens a
server-mandated wait, and persists `cooldown_until_utc` so cooldowns survive restarts. The user
agent is `MusicVault/{version} ({contact})`. The high MusicBrainz ratio is consistent with
attempts counting retries after a 429/503; it is **not** a missing Retry-After implementation.
Recommended (not changed here): raise `--cooldown` for MusicBrainz and let the persisted cooldown
expire rather than re-querying.

**HDRR 373 accepted identities, 0 accepted genre contributions — working as designed, not a
parsing failure.** Track-level genres *are* extracted: `parse_hdrr_artist_html` reads
`genre.slug` / `genre.label` per catalogue item into `raw_genre_slug` / `raw_genre_label`, and
`map_hdrr_genre` maps HDRR's 23 source genres to `(parent_genre, subgenre)`. But
`rules.classify_candidate_genre_provenance` forces `fam == "hdrr"` to `artist_derived` unless the
row is explicitly `recording_specific`, which holds those values at `LOW`. That is the v2.0.5
policy ("retain artist hints as weaker evidence") and is exactly the intended behaviour. HDRR
genre/subgenre cannot become accepted without an independent recording-specific corroboration.

### Phase 3 — Acoustic quality (not changed; diagnostic only)

**Why key fills are 0 and all 113 keys are `LOW` — a corroboration deadlock, by construction.**

In `acoustic.py` there is exactly one path to `key_confidence == "HIGH"`:

```python
if best_cam in norm_refs and best_corr >= 0.58 and direct_margin >= 0.02 and margin >= 0.08:
    return (..., "HIGH", ...)
```

`norm_refs` is built from `corroborating_keys`, i.e. an *independent catalogue key*. Every other
path returns `LOW`, including the strongest standalone branch:

```python
if best_corr >= 0.65 and direct_margin >= 0.025 and margin >= 0.12 and windows_agree:
    return (..., "LOW", "standalone uncorroborated acoustic key retained ... awaiting corroboration")
```

and `AcousticAnalysis.to_candidate()` promotes only `key_confidence == "HIGH"`:

```python
use_key = self.key if (self.key and self.key_confidence == "HIGH") else None
```

So if no provider supplies a key to corroborate against, no acoustic key can ever be promoted —
which is consistent with the reported "key fills 0" and "all 113 low". This is a genuine dependency
cycle, not a calibration accident. Changing it is a **policy decision** (it would promote
uncorroborated keys), and the handover explicitly requires benchmarking against known-reference
fixtures first, so it is **deferred**. BPM is unaffected: it promotes at `HIGH` *or* `MEDIUM`
(`use_bpm`), which matches 3 high / 75 medium / 35 low producing eligible BPM fills.

No DSP, chroma, key-scoring or Camelot mapping code was modified. Nothing was re-analysed.

### Phase 4 — Routing

Route resolution order in `coverage._track_report` is:

```
already_correctly_located → ambiguous_location → destination_only → unverified_root_membership
→ sheet_mapping_hold → review_or_incomplete → unknown_or_ambiguous_destination → preview_ready
```

`preview_ready` requires **all** of: exactly one matching sheet row (and no lock error), research
complete, identity ready, `genre.state == "verified"`, exactly one canonical destination folder that
is not the source root, and none of quarantined / conflict / human routing hold / exhausted
enrichment / no-match / pending.

Since `genre.state == "verified"` requires `HIGH` confidence, and HDRR (the only strong genre
source here) is held at artist-derived `LOW`, genre verification is the dominant blocker. The new
`routing` block quantifies exactly this per scope, per route and per field, so the answer is now
measurable on your DB instead of inferred.

No destination mapping was invented or changed; no files were moved or previewed for movement.

### Phase 5 — Sheets

The reported field breakdown is internally consistent with the code:

* **key fills 0** ← Phase 3 promotion gate (`HIGH`-only, unreachable without corroboration)
* **BPM fills 144** ← BPM promotes at `MEDIUM`, and non-promoted BPM stays out of the sheet
* **subgenre upgrades 14, genre upgrades 1** ← genre provenance held at `LOW` (see Phase 2/4)
* **mapping holds 27** ← `sheet_mapping_hold` is emitted when `len(sheet_rows) != 1 or lock_error`,
  i.e. a Drive ID that is missing from the Tracks tab or duplicated there. The existing report
  already asserts `missing IDs 0` and `duplicate IDs 0`, so these 27 are most likely *ambiguous*
  row matches rather than absent/duplicate IDs — **verify with the per-track `sheet_row` and
  `routing` fields before treating them as mapping errors.**

The preview path (`sheets_sync.build_tracks_write_preview` + `musicvault sheets-sync --export-json`)
already separates preview from write and requires `--approved-preview` with a matching
`--confirm-sha256` for `--apply-tracks`. It was not exercised against a live Sheet here, and no
live write was attempted.

### Phase 6 — Reporting

**"Pending 1489 vs 2049" are different denominators, not the same quantity counted twice.**
`process.enrichment_pending` counts `enrichment_work` rows joined to the current `process_work`
version with `attempts < MAX_ENRICHMENT_ATTEMPTS`. Research-selected/pending counters are per-run
(or per-epoch) selections. The two overlap but neither is a subset of the other, so they must not be
compared directly. `progress_breakdown` (new) now exposes the counters side by side so the totals
can be reconciled explicitly.

**"Paused with `work_remaining=False` and `eligible_*=0`"** is now explained precisely: the run
stopped because enrichment rows are deferred by provider cooldown/quota, or because every provider
was unavailable — not because work was complete. See §2.4.

### Phase 7 — Validation

New suite: `tests/test_v2064_verification_routing_reporting.py` (12 tests).

| Area | Tests |
| --- | --- |
| ISRC beats duration | `test_exact_isrc_outranks_duration_divergence` |
| ISRC conflict still wins | `test_isrc_conflict_still_rejects_even_within_duration_tolerance` |
| No threshold loosening | `test_duration_tolerance_is_unchanged_without_isrc`, `test_missing_duration_falls_back_to_text_only` |
| Edition labelling | `test_explicit_length_edition_divergence_is_a_version_conflict`, `test_same_edition_duration_divergence_stays_a_duration_conflict` |
| Routing breakdown | `test_routing_breakdown_reports_routes_blockers_and_authority`, `test_routing_breakdown_excludes_ready_tracks_from_blockers` |
| Blocker integrity | every bucket is a documented value and per-field counts sum to the route's track count |
| Pause states | four tests covering immediate work, deferral, outage and true completion |

Offline zero-network behaviour continues to be covered by the existing v2.0.5 replay suite
(`enforce_offline_network_guard`, dry-run isolation, idempotent reruns), which still passes.

---

## 4. Verification performed

```bash
# baseline and post-change, identical to CI
TMP_CI_HOME="$(mktemp -d)"
HOME="$TMP_CI_HOME" MUSICVAULT_CONFIG_DIR="$TMP_CI_HOME/.config/musicvault" \
  pytest tests/ -q
```

* Before: 122 passed, 3 failed
* After: **134 passed, 3 failed** (same 3 environmental failures, unchanged)
* `python -m compileall musicvault tests` clean

**Not verified here:** no run against the production DB or backup, no live Drive/Sheets call, no
acoustic analysis, no migration, no `ffmpeg`-dependent path. No production count was measured or
claimed.

---

## 5. Commands

### Offline reconciliation (no network, no audio download)

Dry run on a disposable copy — the real DB is untouched:

```bash
musicvault replay-research \
  --offline --scope all \
  --export-json ~/mv_replay_preview.json \
  --export-csv ~/mv_field_before_after.csv \
  --export-review-csv ~/mv_review_queues.csv
```

Inspect `routing.source.blockers` and `routing.destination.blockers` in the JSON for the per-field
blocker breakdown.

Apply, with a verified backup first:

```bash
musicvault backup
musicvault replay-research --offline --scope all --apply --create-backup --batch-size 100
```

Resume an interrupted apply (same selection, same run id):

```bash
musicvault replay-research --offline --scope all --apply --resume --run-id <run_id>
```

### Routing and sheet previews (read-only)

```bash
musicvault preview --scope all --export-json ~/mv_routing_preview.json
musicvault sheets-sync --export-json ~/mv_sheet_write_preview.json
```

`sheets-sync` without `--apply-tracks` performs no writes.

### Process status with the new breakdown

```bash
musicvault process --scope all --resume
# read "reason" and "progress_breakdown" instead of inferring from work_remaining
```

### Deployment (Termux / Debian PRoot)

```bash
cd ~/Music-Organiser-Google-Drive-
git fetch origin
git checkout feature/v2.0.6          # or the branch you deploy from
git pull --ff-only
python3 -m pip install -e .

musicvault --version                 # expect 2.0.6.4
musicvault status

# stop any running process first, then:
musicvault backup                    # verified online backup
musicvault migrate --confirm-stopped # no schema change in this release; safe no-op if current
musicvault replay-research --offline --export-json ~/mv_replay_preview.json
```

No migration is required by this release; the schema is unchanged.

### Rollback

```bash
# code
git checkout 97fb3c5                 # v2.0.6.3 engine baseline

# data (only if you applied a replay and want the pre-apply state back)
ls -1 ~/.config/musicvault/*pre_v205_replay*.db
cp ~/.config/musicvault/musicvault.db ~/.config/musicvault/musicvault.db.rollback-$(date +%s)
cp <verified-backup>.db ~/.config/musicvault/musicvault.db
python3 -c "import sqlite3;print(sqlite3.connect('$HOME/.config/musicvault/musicvault.db').execute('PRAGMA integrity_check').fetchone())"
```

Always confirm the process is stopped before replacing the database file.

---

## 6. Deferred, with reasons

| Item | Why deferred |
| --- | --- |
| Acoustic key promotion (`HIGH`-only deadlock) | Changing it promotes uncorroborated keys. Requires known-reference fixtures and a benchmark before any algorithm or policy change, per the brief. |
| Acoustic BPM octave/confidence recalibration | Reported 28 BPM / 50 key disagreements, 26 octave corrections. No reliable reference fixtures available here; no measurement possible without the DB and audio. |
| Full acoustic pass | Explicitly out of scope for development; the 1 GiB cap and checkpointed continuation already exist. |
| Provider pacing changes for MusicBrainz/AudioMeta | Existing Retry-After/cooldown handling is correct; tuning requires live quota evidence not available here. |
| Promotion of HDRR genre to `MEDIUM` | Would reverse a deliberate v2.0.5 policy decision; requires an explicit product decision, not an implementation fix. |
| Live Sheets write / Drive move | Forbidden in this release validation. |
| Archive restoration test | The 74 MB backup was not accessible from this workspace. |

## 7. Remaining blockers for the next agent

1. **No access to the production DB or backup.** Every production count must be recomputed on the
   Termux host; nothing in this note should be read as a measured improvement.
2. **Genre provenance is the routing bottleneck.** `preview_ready` requires verified genre; HDRR is
   artist-derived `LOW`; SonoVault is Tier-gated; AudioMeta is terms-blocked. Unless
   MusicBrainz/Discogs supply recording-specific genre, routing readiness cannot rise. This is the
   single highest-leverage product decision outstanding.
3. **Key deadlock** (§Phase 3) — decide whether standalone `MEDIUM`/`HIGH` acoustic keys may be
   promoted, or whether the corroboration requirement stands and keys are legitimately 0.
4. **Three environmental test failures** must be re-run where `ffmpeg` exists and where
   `install.sh` can install into the system interpreter.
