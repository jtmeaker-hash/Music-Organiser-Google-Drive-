# MusicVault v2.1.4 — resolver parity, HDRR priority and user-friendly organisation

**Base:** `freebuff/v213-metadata-quality` @ `a260fa49b39eaf6e4cde161009af035d3871907d`
(v2.1.3; its parent is v2.1.2 `608dd3d638982d3ce8c3804cef003e6213f19064`).
**Branch:** `freebuff/v214-routing-ux`.
**Schema:** unchanged at 3. **Acoustic analyzer:** unchanged at 2.0.7 — no DSP behaviour changed.
**Version:** 2.1.4 (`musicvault/__init__.py`, `setup.py`).

No provider request, audio download, full scan, migration, Drive/Sheet write or production data read
was performed. Every fixture below is a **synthetic reconstruction** of the supplied diagnostics; it
is not production output and it is not an accuracy measurement.

---

## 1. What was asked vs what was delivered

| Priority | Scope | Status |
|---|---|---|
| P0 | Resolver parity, one candidate pipeline, one decision object | **PASS** — implemented and tested |
| P1 | HDRR-first subgenre policy for hard dance + labelled review workflow | **PASS** — implemented and tested (policy); live HDRR **NOT RUN** |
| P2 | Parent routing/normalization invariants | **PASS (verification only)** — behaviour already existed; production summary **BLOCKED** |
| P3 | Sheet dropdowns + user subgenre sync | **PASS (preview-first)** — implemented and tested offline; no Sheet/Drive write performed |
| P4 | Consolidated resumable entrypoint, engine-job detection | **PASS** — `run` + `status` engine detection |
| P5 | Verification and handover | **PASS** for what could run; limits listed in §8 |

P0, P1, P3 and P4 are implemented. P2 and P5 are verification work: they pass wherever the needed
evidence is available, and every gap is listed as **BLOCKED** or **NOT RUN** in §8 rather than
claimed as a pass.

---

## 2. P0 — why the two surfaces disagreed (root causes)

Three independent defects produced the production symptom. All three are now fixed in shared code.

1. **Operational gate applied to stored evidence.** `run_resolve_preview` filtered the stored
   candidate rows through `DISABLED_RESEARCH_PROVIDERS`. `diagnose` (via
   `validation.plan_validation`) did not. A provider disabled for *new research* therefore
   disappeared from preview evidence even though its rows were already persisted — this is why
   SonoVault was visible in `diagnose` and absent in `preview`.
2. **A second, ad-hoc evidence list.** Preview rebuilt `evidence_used` from raw candidate tags with
   its own filter (requiring non-empty `genre`, a verification string and an evidence-kind guess)
   while `genre_resolution` came from the proposal's recording-specific vote. A resolved parent could
   therefore be reported next to an empty used list.
3. **Identity-rejected candidates could vote.** `recording_specific_parents()` and
   `build_track_proposal()`'s `recording_specific_cands` required provenance but not *accepted
   identity*. A Discogs entry whose verification was `Duration conflict` still resolved the parent
   while the same entry appeared in `evidence_rejected` — exactly the reported contradiction.

### 2.1 The fix

- New shared gate `rules.candidate_identity_rejected()` / `candidate_identity_accepted()`:
  rejects `*conflict*`, `*mismatch*`, `*review*`, `text only`, `title-only` and `inferred`
  verification. An exact HDRR track page is identity evidence even though HDRR stores
  `verification="Text only"`; a fuzzy page or artist-only lookup is not. **Track identity and genre
  provenance are separate dimensions.**
- The gate is used by the parent vote, per-field evidence (`candidate_field_values`), the coverage
  view and the `parent_route_eligibility` identity check.
- `validation.evaluate_track()` now returns the authoritative bundle:
  `decision_policy`, `genre_resolution`, `evidence_used`, `evidence_rejected`,
  `non_promotion_hints`, `hdrr_subgenre_policy`, `recording_identity_confidence`.
- `resolve-preview` consumes that record directly. Its *after* value/confidence/reason, accepted and
  rejected evidence and parent resolution are therefore identical to `diagnose` by construction.
  Only the legacy *before* (v2.1.2) decision is recomputed, over the **same** candidate rows.
- New `rules.canonical_evidence()` builds `evidence_used` / `evidence_rejected` once, with provider,
  source family, title, artists, URL, raw labels, normalized parent/subgenre, identity acceptance
  and reasons, match confidence, provenance, edition compatibility and the rejection reason.
- `progress.resolve_display_fields_detailed()` exposes the proposal alongside display fields so a
  surface never has to rebuild decision inputs.

### 2.2 Regression proof

`musicvault resolver-parity --ids-file <ids> --export-json parity.json` runs both surfaces
independently and compares, for every requested ID:

- all four fields (value, confidence, reason) = 40 comparisons for ten IDs;
- parent resolution;
- SHA-256 fingerprints of `evidence_used` and `evidence_rejected`;
- `network_requests`, `db_mutations`, `audio_bytes_downloaded` must be 0.

Exit code is 1 if any comparison differs. Operational gates (`verdict`, `verdict_reason`,
`scope_state`, `pending_stage`) are reported separately and are **not** part of the equality check.

Fixture run in this workspace: **40 fields compared, 0 differences, parity PASS**, with no candidate,
acoustic, track or process-state row changed. See `tests/test_v214_resolver_parity.py`.

### 2.3 Ten-ID fixture table (sanitized reconstruction, not production output)

BPM/key values are **injected** into the fixtures to exercise accepted-value parity; they are not the
production measurements. Genres and resolutions mirror the supplied diagnostics.

| Track | Parent genre | Subgenre | BPM | Key | Parent resolution |
|---|---|---|---|---|---|
| Dr. Rude — Drop That Low | — (LOW) | — (LOW) | — (LOW) | — (LOW) | `no_recording_specific_genre` |
| Darren Styles & KYANU — Come With Me | — (LOW) | — (LOW) | — (LOW) | — (LOW) | `no_recording_specific_genre` |
| Wolfgang Munster — #Selfie | — (LOW) | — (LOW) | — (LOW) | — (LOW) | `no_recording_specific_genre` |
| Da Tweekaz — Escape | Hardstyle (MEDIUM) | — (LOW) | 150 (MEDIUM) | 4A (MEDIUM) | `resolved` (Hardstyle) |
| Alaguan — Come Set Me Free (Radio Mix) | — (LOW) | — (LOW) | — (LOW) | — (LOW) | `parent_conflict` (Happy Hardcore, Hardcore) |
| Third Party — Higher | — (LOW) | — (LOW) | 127 (HIGH) | 2B (HIGH) | `parent_conflict` (Electro, House) |
| Captain Curtis & Technikore — Ignite the Sky | — (LOW) | — (LOW) | 160 (HIGH) | 8A (HIGH) | `parent_conflict` (Happy Hardcore, Hardcore) |
| Dougal & Mike Reverie — High Up | Hardcore (MEDIUM) | — (LOW) | 165 (MEDIUM) | 9A (MEDIUM) | `resolved` (Hardcore) |
| Darren Styles, Dougal & Jacob Wellfair — Home | Happy Hardcore (MEDIUM) | — (LOW) | 170 (MEDIUM) | 10B (MEDIUM) | `resolved` (Happy Hardcore) |
| Audien & MAKJ — Slide Away | — (LOW) | — (LOW) | — (LOW) | — (LOW) | `no_recording_specific_genre` |

Drop That Low now shows the duration-conflicted Discogs entry in `evidence_rejected`
(`identity_rejected`) and no accepted evidence, instead of a resolved Discogs parent. The ten
fixtures contain no HDRR subgenre labels, so subgenre stays unresolved everywhere — that is honest
coverage, not a regression.

**What this does not prove:** it does not reproduce the production BPM/key coverage counts
(preview 7/10 vs diagnose 10/10). Those require the sanitized `mv_v213_diag` / `mv_v213_preview`
exports, which were not supplied. Run `resolver-parity` on the device with those exact IDs to obtain
the real before/after table.

---

## 3. P1 — HDRR-first subgenre policy (hard dance only)

User feedback: HDRR agrees roughly 9/10 with the owner's own listening/classification.
**That is user feedback, not an independently measured benchmark, and this release does not claim
90% accuracy.**

### 3.1 Gates for an automatic MEDIUM preferred subgenre

All must hold:

1. policy mode is `suggest` (default);
2. an **exact** HDRR track page exists (not artist-only, not fuzzy/ambiguous, not a provider error);
3. the parent genre is accepted and inside `HARD_DANCE_PARENT_GENRES` = {Hardstyle, Hardcore,
   Happy Hardcore}; HDRR is **not** globally preferred for House, DnB or unrelated music;
4. the HDRR label maps to a **configured specific subgenre** whose taxonomy parent equals the
   accepted parent (a bare parent tag is not a subgenre claim);
5. no recording-supported subgenre conflict exists;
6. the artist is not in `HDRR_ARTIST_EXCEPTIONS`.

Recording-specific HDRR pages keep the normal, stronger evidence path (and may reach HIGH with
independent agreement). Artist-derived pages can reach MEDIUM only through this explicit policy and
are labelled `artist_derived` — never relabelled. A missing HDRR response is never converted into a
genre. A LOW/review hint remains a hint.

### 3.2 Configuration

```dotenv
HDRR_SUBGENRE_MODE=suggest   # off | suggest | hold
HDRR_ARTIST_EXCEPTIONS=Peygan
```

`off` disables automatic suggestions; `hold` exposes the suggestion for review at LOW; `suggest`
stages a MEDIUM suggestion. Suggestions are still staged in preview only: accepted values reach
Sheets or folder moves solely through the existing approval/hash gates. `Artist_Rules` and explicit
track exceptions remain authoritative and are evaluated **before** the HDRR policy.

### 3.3 Provenance reported

`proposal["hdrr_subgenre_policy"]` carries: mode, eligible/selected, subgenre, parent, provenance
(`artist_derived` vs `recording_specific`), `identity_provenance` (`exact_track_page`, `artist_only`,
`ambiguous_or_no_match`, `no_stored_match`), genre-provenance status, identity reasons, confidence
policy, raw labels, source URL, conflict reason, artist exception, lookup provenance
(`cache`/`mixed`/`live`), and `from_cache` / `request_made`. Request counts are never invented.

### 3.4 Labelled review workflow

```bash
musicvault review-export --scope library --limit 500 --export-csv review.csv
# owner fills user_confirmed_subgenre (and optionally user_confirmed_parent_genre, notes)
musicvault review-score --labels review.csv --export-json review_score.json
```

Rows join on the stable full Drive ID. Scoring reports coverage, unlabelled rows, abstentions, exact
subgenre agreement and parent-level agreement **separately**, stratified by
`exact_track_artist_derived`, `exact_track_recording_specific` and `artist_only_or_other`.
Blank labels are never imputed and no threshold is tuned.

---

## 4. P2 — parent routing and normalization

The taxonomy already had the required boundaries; this release pins them with tests
(`tests/test_v214_routing.py`) rather than changing them:

- `Electro House` and `Progressive House` → `House`; standalone `Electro` remains a distinct parent
  and is not collapsed into House.
- `Happy Hardcore` (and `UK Hardcore`) remain distinct from `Hardcore`; multiple recording parents
  stay `parent_conflict` with no lexical tie-break.
- Parent genre is required for a parent move; **missing subgenre does not block** an otherwise
  eligible route (`parent_genre_ready_subgenre_review`), and missing BPM/key does not block it
  either.
- Disputed/unknown/unverified parent evidence holds the route; no folder is created from provider
  text; unknown subgenre routes to the parent folder only.

**BLOCKED:** the diagnostic “248 parent-route-eligible / 199 subgenre review (80.2%)” summary cannot
be reproduced here because no sanitized export or production DB was supplied. Do not treat any
number in this document as a production count.

---

## 5. P4 — consolidated resumable entrypoint and honest process detection

```bash
musicvault run --help
musicvault run                     # resume, bounded acoustic on, no apply
musicvault run --scope destination --limit 50
musicvault run --folder-id <FOLDER_ID> --limit 20 --dry-run
musicvault run --fresh --no-acoustic
```

`run` is a thin, friendlier entry over the **existing** `process` orchestration — it does not
duplicate stage logic. Resume is on by default, current evidence is reused, parent routing remains
eligible while subgenre review is pending, and nothing is applied automatically. A separate,
explicitly approved apply is still required for Sheet writes and Drive moves.

`musicvault status` now reports `engine_jobs`:

- reads `/proc/*/cmdline` and inspects argv;
- `tmux new-session -s musicvault_prod` and `tmux: server` are reported as **tmux sessions**, never
  as engine jobs (the old `pgrep -af musicvault` false positive);
- quick commands (`status`, `diagnose`, `resolve-preview`, `review-*`, `--help`, `--version`) are not
  jobs;
- when procfs is unreadable (Debian proot, access denied) the result is `unknown`, **not** `idle`;
- nothing is killed and no stale lock is deleted.

---

## 6. P3 — sheet dropdowns and user subgenre sync (IMPLEMENTED, PREVIEW-FIRST)

Delivered as `musicvault subgenre-sync` (`run_subgenre_sync` + `musicvault/core/subgenre_sync.py`),
plus the read-only menu entry `U`. Existing `sheets-sync` is untouched. Existing `Subgenre` cells are
treated as machine-written legacy data, never as user intent.

**Sheet layout (additive only).** Four headers after the existing 27 columns; nothing is moved,
renamed, reformatted or deleted:

| Column | Writer | Meaning |
|---|---|---|
| `User Subgenre` | owner | explicit selection; the only user-intent signal |
| `Suggested Subgenre` | engine | HDRR/non-promotion hint, including an HDRR suggestion with no accepted parent |
| `Subgenre Source` | engine | provenance of the accepted/suggested value |
| `Subgenre Sync State` | engine | accepted / held / unknown / not synced |

`--validation-json` emits a `setDataValidation` template (flat `ONE_OF_LIST`) for the user column.
Sheets has no native dependent dropdown, so the server-side preview enforces
`SUBGENRE_PARENT[subgenre] == accepted parent`; a cell cannot create an invalid pair. The template
uses a placeholder `sheetId=0` that the operator replaces with the numeric Tracks sheet id.

**Preview semantics (no writes).**

- joins are by exact Drive ID through `validate_and_index_tracks_sheet`; duplicate and missing IDs are holds;
- blank user cell → no action, whatever the legacy `Subgenre` says;
- unmapped value → `unknown_value` hold (map it explicitly, never silently accept);
- no accepted parent → `parent_missing` hold, suggestion still shown;
- different parent → `parent_mismatch` hold (change the parent through the artist-rule workflow first);
- compatible value equal to the accepted value → `confirm_current` (locks it);
- compatible different value → `set_override`;
- already locked to the same value → no change (second run is idempotent);
- one deterministic `preview_hash` over changes, holds, taxonomy and policy mode.

**Apply gates.** `--apply` requires the exact `--approval-hash`, `SUBGENRE_SYNC_APPLY_ENABLED=true`,
`DRY_RUN=false` and `--journal <path>`. It persists only `field_decisions` rows with
`state=USER_LOCKED`, `level=USER`, `reason=user_confirmed_sheet_subgenre`, and appends before/after
JSONL journal entries. It never writes Tracks cells, never moves files and never deletes a row. A
future scan respects the lock (`plan_validation` loads locks; `field_provenance` reports
`user_confirmed`), and the lock supersedes HDRR/artist suggestions. A lock whose subgenre belongs to
a different parent is refused with `user_override_conflicts` instead of changing the parent.

**No migration.** Reuses schema-3 `field_decisions`; nothing to migrate or back up.

**Not claimed:** the Tracks cells are not written by this command, so a successful apply means the
decision is durable locally, not that the sheet shows a new tag. Sheet edits remain the owner's
(typing or the dropdown); the next preview picks them up.

---

## 7. Changed files

| File | Change |
|---|---|
| `musicvault/core/rules.py` | identity gate, `canonical_evidence`, HDRR policy evaluator, policy threading, `field_decision` HDRR branch, `enrich_candidate_evidence_metadata` identity fields |
| `musicvault/core/genre.py` | hard-dance parent/subgenre domain constants, policy modes |
| `musicvault/core/progress.py` | `resolve_display_fields_detailed`, policy passthrough |
| `musicvault/core/validation.py` | authoritative record keys, normalized comparison helpers, policy threading |
| `musicvault/core/coverage.py` | policy threading into `decisions`/`attribution` |
| `musicvault/core/drive_moves.py` | policy threading into move planning |
| `musicvault/core/sheets_sync.py` | policy threading into sheet preview |
| `musicvault/core/process.py` | `detect_engine_jobs`, procfs reader |
| `musicvault/core/review.py` | **new** review export/scoring |
| `musicvault/core/subgenre_sync.py` | **new** P3 preview/apply, locks, journal, dropdown template |
| `musicvault/core/export_compare.py` | **new** normalized export comparison |
| `tools/verify_v213_exports.py` | **new** on-device 7/10 mismatch verifier |
| `musicvault/core/acoustic.py` | capability-validated portable ffmpeg discovery |
| `musicvault/cli/commands.py` | rewritten `run_resolve_preview`, new `run_resolver_parity`, `run_review_export`, `run_review_score`, `run_subgenre_sync`, status engine block |
| `musicvault/cli/menu.py` | read-only `U` subgenre-sync entry |
| `musicvault/__main__.py` | `run`, `resolver-parity`, `subgenre-sync`, `review-export`, `review-score` parsers/dispatch, `--quiet` |
| `musicvault/__init__.py`, `setup.py`, `install.sh` | version 2.1.4 |
| `.env.example` | HDRR policy keys, subgenre-sync apply switch |
| `tests/test_v214_*.py` | parity, HDRR policy, review workflow, routing, UX, P3 sync, export comparison |

---

## 8. Verification — PASS / FAIL / BLOCKED / NOT RUN

### PASS (fixture / offline evidence)

- Branch and baseline verified: `a260fa49…`; clean tree.
- Full suite: **476 passed, 0 failed** (`PATH=.venv/bin:…` so the installer's `python3` probe and the
  capability-validated ffmpeg resolve inside the environment). No test is skipped or xfailed.
- 40-field preview/diagnose parity over ten fixtures: **0 differences**, 0 network, 0 DB writes.
- `resolve-preview` leaves candidates, acoustic rows and tracks byte-identical.
- Identity-rejected duration-conflict candidate cannot resolve a parent; remains visible as rejected
  evidence.
- SonoVault evidence still visible when `DISABLED_RESEARCH_PROVIDERS=sonovault`.
- HDRR policy: 12 cases covering exact artist-derived, recording-specific, artist-only, fuzzy, House
  (out of domain), artist exception, conflict, parent conflict, missing response, mode off/hold,
  cache provenance.
- Review export/scoring: blank labels, provenance columns, exact vs parent agreement, no imputation.
- Routing invariants: Electro/House aliases, Happy Hardcore vs Hardcore, missing subgenre/BPM/key
  non-blocking, disputed/unverified/unknown holds.
- `run` parser defaults; tmux-vs-engine detection; unreadable procfs → `unknown`.
- CLI help exits 0 for `--help`, `resolve-preview`, `resolver-parity`, `subgenre-sync`,
  `review-export`, `review-score`, `run`, `status`, `diagnose`, `validate`.
- P3: 18 offline cases (legacy tag ≠ intent, unknown value, missing/mismatched parent, hash
  stability, confirm/override, lock wins, parent-incompatible lock refused, idempotent re-apply,
  journal, disabled/wrong-hash/journal-required gates, dropdown template, A1 targeting).
- Portable ffmpeg discovery: every candidate must pass a real `-version` probe; the three baseline
  ffmpeg tests now pass without a `/usr/local/bin` shim.

### FAIL

None.

### BLOCKED

- Running the export verifier on the **real** sanitized exports: they were supplied as chat
  attachments, not as files in this workspace. `tools/verify_v213_exports.py --diagnose … --preview
  … --expect-differing-tracks 7 --expect-fields 40` is the exact device command; its logic is tested
  offline, but its 7/10 result was not observed here.
- 248/199 parent-route/subgenre-review production summary: no export supplied.
- Live HDRR behaviour and per-provider call budget: not exercised; provider terms gates unchanged.

### NOT RUN (by design)

- Any live provider request, HDRR-only pilot, audio download or full scan.
- Any Sheet, Drive or folder write; no move execution; no production DB mutation or migration.
- Key-accuracy benchmark and the 16-track reference set (still unverified).

---

## 9. Command reference (verified `--help`)

```bash
musicvault --version                     # 2.1.4
musicvault status                        # includes engine_jobs (active/idle/unknown)
musicvault run --help
musicvault diagnose --file-id <ID> --export-json diag.json
musicvault resolve-preview --file-id <ID> --export-json before_after.json
musicvault resolver-parity --ids-file ids.txt --export-json parity.json --export-csv parity.csv
musicvault review-export --scope library --export-csv review.csv
musicvault review-score --labels review.csv --export-json score.json
musicvault subgenre-sync --export-json subgenre_preview.json --validation-json dropdown.json
musicvault subgenre-sync --apply --approval-hash <hash> --journal subgenre_journal.jsonl  # gated
python3 tools/verify_v213_exports.py \
    --diagnose /sdcard/Download/mv_v213_diag.json \
    --preview /sdcard/Download/mv_v213_preview.json \
    --expect-differing-tracks 7 --expect-fields 40 --export-json v213_mismatch.json
musicvault validate --help
musicvault sheets-sync --help            # unchanged preview/approval path
musicvault move-plan --help
```

### Exact ten-ID offline replay (device, read-only)

```bash
cd ~/musicvault && source .venv/bin/activate
musicvault --version    # 2.1.4

# Derive the ten real IDs from the device export. Never use the SYNTHETIC_FILE_* pseudonyms as real
# Drive IDs, and never commit ids_v213.txt (it contains private IDs). If the export lives elsewhere,
# pass its real path in DIAG_JSON.
python3 - <<'PY'
import json, os, pathlib
src = pathlib.Path(os.environ.get("DIAG_JSON", "/sdcard/Download/mv_v213_diag.json"))
data = json.loads(src.read_text(encoding="utf-8"))
ids = [r["file_id"] for r in data.get("records", []) if str(r.get("file_id") or "").strip()]
pathlib.Path("ids_v213.txt").write_text("\n".join(ids) + "\n", encoding="utf-8")
print(f"{len(ids)} exact IDs -> ids_v213.txt (keep private)")
PY

# If the export is not on the phone, paste the ten exact IDs one per line instead:
# cat > ids_v213.txt <<'IDS'
# <ID 1>
# ...
# <ID 10>
# IDS

# 1. Same-snapshot parity proof: 40 fields + parent + evidence fingerprints
musicvault resolver-parity --ids-file ids_v213.txt \
  --export-json parity_v214.json --export-csv parity_v214.csv

# 2. Before/after resolver table over stored candidates
musicvault resolve-preview --ids-file ids_v213.txt \
  --export-json before_after_v214.json --export-csv before_after_v214.csv

# 3. Per-ID diagnostic (same decision object)
musicvault diagnose --ids-file ids_v213.txt --export-json diag_v214.json
```

All three are read-only: `network_requests=0`, `db_mutations=0`, `audio_bytes_downloaded=0`.
`resolver-parity` exits non-zero if any field differs.

### Safe one-folder preview

```bash
# Bounded, resumable, disposable DB snapshot (no live writes)
musicvault run --folder-id <FOLDER_ID> --limit 20 --dry-run

# Or the existing dry-run validation over the stored snapshot
musicvault validate --scope library --dry-run --export-json folder_validate.json
```

### Manual subgenre review (no writes)

```bash
musicvault review-export --scope destination --limit 200 --export-csv review.csv
# fill user_confirmed_subgenre from your own listening
musicvault review-score --labels review.csv --export-json review_score.json
```

---

## 10. Migration, backup and rollback

- **No migration and no backup is required.** Schema is still 3; analyzer 2.0.7; no table or column
  was added or changed.
- **Rollback:** `git checkout freebuff/v213-metadata-quality` (or revert the v2.1.4 commits). There is
  no data migration to undo. Reports and journals written by v2.1.4 are plain JSON/CSV and are ignored
  by v2.1.3.
- **Secrets:** no credentials, tokens, Drive IDs or production exports are tracked. `.env.example`
  documents names only.

## 11. Known risks

- **HDRR artist-derived MEDIUM.** Under `suggest` a track can receive a MEDIUM subgenre from an exact
  HDRR page whose genre came from artist-level metadata. Provenance is labelled `artist_derived` and
  the value is still approval-gated for writes, but an operator who disagrees should set
  `HDRR_SUBGENRE_MODE=hold` (or an artist exception) rather than editing the resolver.
- **Parent conflicts stay unresolved.** Alaguan, Higher and Ignite remain `parent_conflict` by design;
  they need recording-specific evidence or an approved artist/track rule.
- **Config threading.** `HDRR_SUBGENRE_MODE`/`HDRR_ARTIST_EXCEPTIONS` are honoured by validate,
  diagnose, resolve-preview, coverage/sheet preview and move planning. `evaluate_live_preview`
  (`organizer.py`) has no `Config` parameter and uses the default `suggest` policy; this is documented
  rather than silently diverging.
- **Stale DSP evidence** is still marked stale and never advertised as current; no analyzer change was
  made.
