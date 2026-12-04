# MusicVault v2.1.3 — Metadata quality, evidence reconciliation and benchmark

**Base:** branch `freebuff/v212-executor`, commit `608dd3d638982d3ce8c3804cef003e6213f19064`
(MusicVault 2.1.2, schema 3, analyzer 2.0.7).
**Branch:** `freebuff/v213-metadata-quality`.
**Schema:** unchanged at 3. **Analyzer:** unchanged at 2.0.7 — no DSP behaviour was changed.
**Tests:** 420 passed in 111 s (`PATH="$PWD/.venv/bin:$PATH" .venv/bin/python -m pytest -q`),
baseline 396 + 24 new. The sandbox has no system ffmpeg; the `.venv/bin/ffmpeg` provided by
`imageio-ffmpeg` was on `PATH` for the run (the three ffmpeg-dependent baseline tests fail without it,
unchanged from v2.1.2).

No provider request, audio download, full scan, migration, Drive/Sheet write or production data read
was performed. All fixtures are synthetic or sanitized reconstructions of the supplied diagnostics.

---

## 1. What this release changes, and why

### 1.1 Parent-genre resolution (A/B, root cause)

**Defect.** `build_track_proposal` (`musicvault/core/rules.py`) classified parent genre from
recording-specific candidates with `classify_track_genres`, which sums weights per parent and then
sorts `(score, genre)` descending. Two parents that tied were therefore ordered **lexicographically**:
`Happy Hardcore` vs `Hardcore` → `Hardcore`, `Electro` vs `House` → `House`. Separately,
`_non_promoted_genre_reason` checked HDRR candidates before recording-evidence conflicts, so the
Alaguan LOW reason read *"HDRR artist-derived classification requires independent track-level
confirmation"* even though the accepted Discogs recording evidence simply named two parents.

Reproduced in a test before the fix (`proposal["genre"] == "Hardcore"` for the Alaguan fixture).
The same lexical tie-break also let a weak HDRR **artist-profile** genre (even with ISRC-supported
identity) veto a valid single-family SonoVault parent and report `cross-source genre disagreement`
(High Up).

**Policy now (`GENRE_POLICY_VERSION = "v2.1.3"`).**

| Recording-specific parents | Result |
|---|---|
| exactly one | resolved; that parent is proposed |
| two or more *distinct* parents | `parent_conflict`: parent blank, reason names them all |
| none | `no_recording_specific_genre`; hints are reported separately as hints |

- Only `recording_specific` provenance counts. HDRR artist profiles, Wikidata, unknown-provenance,
  fuzzy/unverified and version-incompatible candidates are excluded from the parent vote and appear in
  `non_promotion_hints`.
- Repeated Discogs entries remain a single source family, so `Home` (two entries, one provider) stays
  MEDIUM rather than being manufactured into HIGH.
- A weak HDRR hint can no longer produce `cross-source genre disagreement`: only another
  recording-specific source can oppose accepted recording evidence. High Up is now
  `Hardcore MEDIUM` with the HDRR hint retained.
- Umbrella `Electronic`/`Dance` stays non-confirming, `Electro` is not `Electro House`, and
  `Happy Hardcore` vs `Hardcore` remain distinct configured parents.
- The legacy behaviour is still selectable (`genre_policy="legacy_v212"`) **only** so
  `resolve-preview` can print an honest before/after. It is not used by any write path.

**Write-path consequences.** `coverage.decisions` now marks a `parent_conflict` genre as
`conflicting` (it is a real conflict, not missing evidence), and
`ProviderPolicy.fallback_needed_fields` treats it as non-actionable, so the fallback provider is not
spent on an unresolvable conflict. Drive-move eligibility therefore still holds these tracks with
`conflicting_evidence`; no safeguard was bypassed.

### 1.2 Raw acoustic evidence visibility (A5)

The values were already persisted in `acoustic_analyses` — no migration was needed:

```
raw_key, key, key_confidence, key_reason, key_correlation, key_margin,
bpm, bpm_confidence, bpm_reason, windows_analyzed, seconds_analyzed,
decode_method, analyzer_version, content_version
```

They were simply omitted from `evaluate_track`'s `acoustic_evidence`. Now:

- JSON (`validate`, `diagnose`): `acoustic_evidence.raw_prediction` with
  `accepted_by_engine: false` and `acceptance: "raw_prediction_only; field acceptance is decided separately"`.
- CSV: `acoustic_raw_key`, `acoustic_predicted_key`, `acoustic_key_confidence`,
  `acoustic_key_reason`, `acoustic_key_correlation`, `acoustic_key_margin`,
  `acoustic_windows_analyzed`, `acoustic_decode_method`, `acoustic_accepted_key`,
  `acoustic_accepted_key_confidence`.

A LOW raw key (Alaguan `8A`, Dr. Rude `12B`, Home `8B` in the supplied diagnostics) is now visible
while the accepted key stays blank. Exporting raw evidence never promotes it.

### 1.3 Key accuracy: no DSP change (A1–A4)

The analyzer chain (raw tonal candidate → Camelot template matching → non-relative margin → relative
mode pair → competing-triad/mode-ambiguity gates → corroboration/standalone certainty tiers →
`to_candidate` promotion) was traced and left unchanged. Reasons:

- The 16-track reference pilot's audio and ground-truth labels are **not present** in this workspace,
  and the brief forbids fetching production audio or inventing labels. Synthetic tones verify
  mechanics, not music accuracy.
- Without matched real references, any threshold change (tonal-window aggregation, second pass,
  margin/consensus) would be unmeasured tuning. The existing gates already prefer an unresolved key
  over a confidently wrong one (competing triads, relative-mode ambiguity, LOW on disagreement with
  embedded/reference key).

**What would justify a DSP change:** the earlier pilot's exact file IDs **and** its independently
sourced labels (provider tags are not acceptable), re-measured on the same audio with the same
analyzer, split into calibration/evaluation sets, with `benchmark-key` reporting raw exact accuracy,
wrong-accepted and relative/parallel patterns. Until then accuracy is **unverified**.

### 1.4 Offline benchmark and resolution preview (A2/A3/B5)

- `musicvault benchmark-key --labels expected.csv --measurements run.json [--export-json] [--export-csv] [--quiet]`
  scores existing `analyze-acoustic` or `validate`/`diagnose` exports. Reference CSV:
  `file_id,expected_key[,expected_bpm,label_source,edition,notes]`. It reports coverage, raw exact
  key accuracy, accepted exact accuracy, wrong-accepted, unresolved, error patterns
  (`relative_major_minor` = same Camelot number other mode, `parallel_major_minor` = same tonic other
  mode, `other`), BPM exact/within-1/octave, bytes and runtime. Missing/duplicate/unusable labels are
  named; an absent `label_source` marks accuracy **provisional**.
- `musicvault resolve-preview --file-id … [--ids-file …] [--limit N] [--export-json] [--export-csv]`
  reads stored candidates only and prints, per exact ID, before (v2.1.2 policy) and after (v2.1.3)
  values, confidence, reason, `genre_resolution`, evidence used/rejected and the raw acoustic
  prediction. `network_requests = 0`, `db_mutations = 0`, `audio_bytes_downloaded = 0`.
  Applying anything still requires the existing authorized write path.

### 1.5 HDRR targeted validation (C)

Read-only inspection of `musicvault/providers/hdrr.py` confirms the classification separation already
exists and is now regression-tested:

| Case | `genre_evidence_kind` | `genre_provenance_status` |
|---|---|---|
| track page genre + `exact` match | `recording_specific` | `track_level_catalogue_genre` |
| track page genre + fuzzy match | `artist_derived` | `track_level_fuzzy_match_hold` |
| artist profile only / no track genre | `artist_derived` | `artist_level_genre_only` |

`offline_only=True` resolves from the local SQLite catalogue and reports `from_cache=True` with
`request_made=False`; `lookup_provenance` is `cache`/`mixed`/`live` accordingly, so cache replay does
not pretend to be a live request. HDRR never supplies BPM, key or duration, and the resolver ignores it
for those fields.

**Can HDRR improve this pilot with existing data?** Only where it contributed accepted recording
identity (Drop That Low, Escape, High Up) — and there the genre stays `artist_derived` and non-promoting.
For the other seven it adds a hint, not a resolved parent. **Live HDRR remains unverified**: the
earlier retry made one MusicBrainz request and no current live HDRR behaviour has been demonstrated.
A separate, explicitly authorized live test (exact artist/title/remix/ISRC paths, fuzzy reject,
artist-only, no-result, cache vs live provenance; per-provider request cap) is proposed but not run.

### 1.6 Execution follow-ups (D)

- **Budget telemetry.** `budget_remaining_before` is snapshotted immediately before each attempt;
  the planning snapshot is now `budget_remaining_at_plan`. Run-5-style sequences now report
  134217728, 123784192, 113350656. Aggregate totals and `over_cap_bytes` were already correct.
- **Enforcement audit.** `ByteBudgetTracker.record` raises on the first chunk that exceeds the cap, so
  the overrun is bounded by one 32 KiB chunk and is reported; `make_requests_range_fetcher` aborts on
  HTTP 200 (Range ignored) without buffering the body and rejects a body longer than the requested
  range; `DriveRangeReader` enforces the per-file cap during the stream. `analyze_drive_track_ranged`
  caps sampled PCM/FLAC bytes independently of the file size (Home: 73,194,484 B file, 10,433,536 B
  transferred, 64 MiB per-file cap) — a large file is never downloaded whole merely because it exceeds
  the nominal per-file transfer cap. The 1 MiB floor on the analyzer's per-file read budget is a
  pre-existing scale-up consideration, reported rather than changed.
- **Local acoustic identity.** Candidates now carry `identity_origin`, `identity_trusted`,
  `identity_source` (`hydrated_metadata` vs `filename_or_partial_identity`) and `key_reason`. This
  explains the #Selfie / Slide Away stored candidates whose title came from the filename with empty
  artists instead of silently mismatching. No identity check was bypassed and stale/mismatched
  evidence is still never promoted. Recovery, if wanted, is a bounded exact-ID re-analysis after
  hydration — not a blanket reanalysis.

---

## 2. Ten-track fixture comparison (sanitized, not production output)

Reconstructed from the supplied diagnostics (accepted evidence only; upstream-rejected editions are
absent because they are never stored). Engine results, **not** independent references.

| Track | v2.1.2 decision | v2.1.3 decision | Resolution |
|---|---|---|---|
| Alaguan — Come Set Me Free (Radio Mix) | Hardcore LOW | unresolved LOW | parent_conflict (Happy Hardcore, Hardcore) |
| Third Party — Higher | House LOW | unresolved LOW | parent_conflict (Electro, House) |
| Audien & MAKJ — Slide Away | unresolved LOW | unresolved LOW | no recording-specific genre |
| Captain Curtis & Technikore — Ignite the Sky | Hardcore LOW | unresolved LOW | parent_conflict (Happy Hardcore, Hardcore) |
| Darren Styles & KYANU — Come With Me | unresolved LOW | unresolved LOW | no recording-specific genre (edition-protected) |
| Dr. Rude — Drop That Low | unresolved LOW | unresolved LOW | no recording-specific genre (HDRR hint only) |
| Da Tweekaz — Escape | Hardstyle MEDIUM | Hardstyle MEDIUM | resolved (sonovault) |
| Dougal & Mike Reverie — High Up | Hardcore LOW (weak-hint veto) | Hardcore MEDIUM | resolved (sonovault); HDRR hint no longer vetoes |
| Darren Styles, Dougal & Jacob Wellfair — Home | Happy Hardcore MEDIUM | Happy Hardcore MEDIUM | resolved (one source family) |
| Wolfgang Munster — #Selfie | unresolved LOW | unresolved LOW | no recording-specific genre |

The High Up row is the one genuine promotion in this set: accepted SonoVault evidence already named
Hardcore, and the HDRR artist hint that had downgraded it is retained as a hint only. Every other row
either stays unresolved with a more precise reason or is unchanged. The legacy column is a re-run of
the v2.1.2 decision path over the same stored evidence, not the stored export text.

Subgenres stay unresolved everywhere: no accepted candidate currently supplies one under the
configured taxonomy. Nothing here is a write authorization.

---

## 3. Benchmark workflow (Termux, user-run, bounded)

```bash
cd ~/musicvault && source .venv/bin/activate
musicvault --version   # 2.1.3

# 1. Reference labels (independent source required; never a provider tag or a MusicVault prediction)
cat > refs_key.csv <<'CSV'
file_id,expected_key,expected_bpm,label_source,edition,notes
EXACT_ID_1,1A,155,user vinyl / DJ software,original,
EXACT_ID_2,11A,158,user vinyl / DJ software,original,
CSV

# 2. Existing measurements: either a previous analyze-acoustic export, or a bounded dry run
musicvault analyze-acoustic --scope all --file-id EXACT_ID_1 --file-id EXACT_ID_2 \
  --limit 2 --max-mib 160 --max-file-mib 10 --force --dry-run --verbose \
  --export-json /tmp/key_bench_run1.json

# 3. Offline scoring (0 network, 0 audio, 0 DB writes)
musicvault benchmark-key --labels refs_key.csv --measurements /tmp/key_bench_run1.json \
  --export-json /tmp/key_bench_report.json --export-csv /tmp/key_bench_rows.csv
```

`--dry-run` analyzes on a disposable DB snapshot; `--force` is required to re-measure instead of
reusing a stored row. Do not use a full-library scan or a real (apply) run for the benchmark.

---

## 4. Verification performed

- Baseline checkout/clean tree verified at `608dd3d6…`; baseline suite 396 passed with ffmpeg.
- New tests: `tests/test_v213_metadata_quality.py` (24) covering the ten fixtures, parent-conflict
  reasons, hint non-veto, repeated-source dedup, legacy preview parity, sequential budget telemetry,
  per-file transfer cap, raw-vs-accepted key diagnostics, read-only preview (JSON + DB unchanged),
  benchmark scoring/CLI exports, local candidate identity provenance, and HDRR provenance/cache paths.
- Full suite: **420 passed**, 0 failed, 0 skipped (111 s).
- Not verified: real key accuracy (no reference audio/labels), live HDRR behaviour, any production
  Sheet/Drive outcome. `docs/BENCHMARK_KEY_BPM.md` remains **plan + harness, accuracy unrun**.

## 5. Rollback and risks

- Code-only release: schema 3 and analyzer 2.0.7 unchanged, so rollback is a branch/commit revert; no
  data migration to undo.
- Existing writes are untouched: `sheets-sync`, Drive moves and preflight keep their
  approvals/holds. The resolver change alters *proposals and reasons*, not authorization.
- Risk: previously arbitrary MEDIUM/LOW parent proposals (Alaguan, Higher, Ignite) are now unresolved.
  That is deliberate — the evidence genuinely names two configured parents. Any operator who wants a
  parent must supply recording-specific evidence or an approved artist/track rule.
- Risk: `parent_conflict` is treated as a conflict by coverage/fallback/move planning, which preserves
  current holds. No fallback provider credit is spent on it.
