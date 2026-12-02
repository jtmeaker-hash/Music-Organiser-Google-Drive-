# MusicVault v2.0.6.4 — Handover

Offline verification, routing diagnostics, resume reporting, and the **approved** classification,
acoustic and provider-pacing decisions.

Branch: `freebuff/v2064-dev` (based on `feature/v2.0.6` @ `97fb3c5`).
Draft PR target: `feature/v2.0.6`.

---

## 1. Status

| Item | State |
| --- | --- |
| Full test suite | **189 passed, 0 failed** (with `ffmpeg` available) |
| Production DB / Drive / Sheets | **untouched** — no production run was performed |
| Schema / migrations | **unchanged** — no migration required |
| SonoVault licensing | **unchanged and enforced** — no policy bypass, no tier asserted |
| Deployment | **not deployed, not merged** (as instructed) |

The production database and the 74 MB backup were still not reachable from this workspace, so no
production counts were recomputed. Every number below is from this workspace's test suite.

---

## 2. Completed approved decisions

### 2.1 HDRR track-level vs artist-derived genre (requirement 1)

`musicvault/providers/hdrr.py::_build_candidate` now classifies according to what the evidence
actually is:

| Situation | `genre_evidence_kind` | `genre_provenance_status` |
| --- | --- | --- |
| HDRR item has its own genre **and** is an exact recording match | `recording_specific` | `track_level_catalogue_genre` |
| HDRR item has a genre but the match is only fuzzy | `artist_derived` | `track_level_fuzzy_match_hold` |
| No per-track genre (artist profile only) | `artist_derived` | `artist_level_genre_only` |

Supporting changes:

* `musicvault/core/genre.py::classify_track_genres` admits exact track-level HDRR genre as a
  `catalogue_track_level` vote of weight 30 — above artist-profile hints (20), below a
  recording-verified MusicBrainz track (40). It is the only path by which an unverified-identity
  provider contributes a genre vote.
* `musicvault/core/rules.py::candidate_field_values` admits track-level HDRR genre/subgenre even
  though HDRR never supplies ISRC or duration, and **only** for `genre`/`subgenre` — never BPM, key
  or duration.
* `_non_promoted_genre_reason` distinguishes the fuzzy track-level hold from artist-only inference.

Result: track-level HDRR genre can reach MEDIUM (single source) or HIGH (with independent
corroboration). Artist-only inference stays LOW.

### 2.2 Acoustic key corroboration deadlock (requirement 2)

`musicvault/core/acoustic.py::_score_chroma_to_camelot` gained calibrated **standalone** tiers:

| Tier | Requirement |
| --- | --- |
| HIGH (standalone) | >=2 agreeing windows, template correlation >= 0.80, relative-key margin >= 0.04, non-adjacent margin >= 0.22 |
| MEDIUM (standalone) | correlation >= 0.66, margin >= 0.10 (single window allowed only at the HIGH numeric bar) |
| LOW | weak, percussive, ambiguous, or contradicted by an embedded tag |

The catalogue-corroborated HIGH path keeps its original thresholds. A contradicting embedded tag
still forces LOW with `key_disagreement`; an agreeing embedded tag can never promote on its own.
`to_candidate` promotes HIGH and MEDIUM keys.

**Measured benchmark** (synthetic reference audio, generated at test time):

* 24/24 correct across 12 major + 12 minor reference keys in the calibration sweep.
* 8/8 committed reference keys promotable with `corroborating_keys=[]` — the deadlock is gone.
* Clean triads: r 0.85–0.91, margin 0.27–0.32 → HIGH.
* Noise-degraded correct key: r 0.66–0.77, margin 0.10–0.19 → MEDIUM.
* Noise 0.25 / deliberate ambiguity: r 0.41–0.61 → LOW (no false HIGH).

`ACOUSTIC_ANALYZER_VERSION` is now `2.0.6.4`, so results are versioned. Re-analysis of existing
analyses remains **opt-in** (`--reanalyze-outdated`); nothing is invalidated automatically.

### 2.3 Genre-aware BPM octave correction (requirement 3)

`_resolve_tempo_and_octave` adds a hardstyle-family fold correction:

* Applies when the resolved reading is < 150 BPM, the genre/subgenre is hardstyle-family, and the
  2x hypothesis lands inside the band at >= 150 with autocorrelation support
  (`_HARDSTYLE_FOLD_MIN_SCORE_RATIO = 0.40`, measured real 2x peak = 0.44–0.46).
* `Slowtempo` is exempt; genuine slow readings are preserved.
* Observed outcomes in tests: 78 Hardstyle → 156, 78 Rawstyle → 156, 78 Slowtempo → **78**,
  150 → 150, 100 Hardstyle → 100 (200 out of band), flat score map → no multiplication.
* Promoted BPM is always an integer.

Existing 0.5x/2x/0.75x/1.333x screening and the prominence/z gates are unchanged.

### 2.4 Configurable artist rules with track-specific precedence (requirement 4)

`Artist_Rules` (DB + `Artist_Rules` sheet tab) already provided per-artist preferred/discouraged/
blocked lists, explicit overrides, collaborator policies and `track_exceptions`. This release makes
the precedence explicit and tested:

1. A `track_exception` match sets the override with scope `track_exception`; an artist-level
   override only applies when no track exception is set.
2. An explicit override is only applied when there is **no** recording-level genre/subgenre
   evidence, so reliable track-specific evidence always wins.
3. A `discouraged` artist hint no longer demotes track-level catalogue evidence to LOW — it is
   proposed at MEDIUM for review. An explicit `blocked` rule still forces LOW.

The shipped `DEFAULT_PEYGAN_RULE` (prefers Rawstyle/Xtra Raw, discourages Euphoric) is covered by
tests: a track-level Euphoric classification yields a MEDIUM parent genre with the Euphoric subgenre
held for review, rather than being forced to the artist preference.

### 2.5 Routing for validated MEDIUM classifications (requirement 5)

`musicvault/core/coverage.py::_genre_routing_eligible` defines the only new routing admission:

* eligible: `state == "verified"` + `HIGH`, or `state == "candidate_only"` + `MEDIUM`
* never eligible: no value, `conflicting`, `conflict=True`, LOW

The rest of the route gate is untouched: identity readiness, research completion, single canonical
destination folder, sheet mapping, quarantine and explicit holds all still block. `already_correctly_located`
remains HIGH-only, so a MEDIUM classification can reach a **move preview** but never be declared
already correctly placed.

### 2.6 Offline reconciliation of duration-conflict candidates (requirement 6)

`verify_candidate` now ranks exact ISRC above duration (previous commit). For this release:

* `replay-research` re-evaluates stored candidates through the corrected verifier, so candidates
  previously held as `Duration conflict` are reconsidered on evidence, not on the old ordering.
* **Edition conflicts are preserved:** an exactly equal ISRC no longer merges editions that are
  explicitly labelled differently (`Extended Mix` vs `Radio Edit` / unmarked) —
  `verify_recording_candidate` returns `Version conflict`.
* **Reused ISRC guard:** cross-candidate ISRC confirmation in `replay.py` and `researcher.py` now
  requires an agreeing base title **and** `versions_compatible(...)`, and the fuzzy fallback only
  accepts `ISRC supported` when the edition is compatible. A shared or reused ISRC can no longer
  promote a different recording or edition.

### 2.7 Provider pacing, cooldown and resumability (requirement 7)

`musicvault/providers/base.py`:

* `pacing_floor_seconds` per provider; the effective delay is `max(configured, floor)`, so a caller
  cannot drive a client below the provider's published interval. Pacing is applied only between real
  requests — cache hits are never delayed.
* `_transient_backoff` = exponential growth with ±15% jitter, applied **only** to 5xx, timeouts and
  connection errors. 429 / MusicBrainz-503 paths are untouched: a server `Retry-After` /
  `RateLimit-Reset` always wins via `max(server_wait, ...)` and is never jittered downward.
* `provider_usability()` answers "usable now, and if not when" with no network access.
* `pacing_telemetry()` exposes 27 fields (floors, interval, request/cache/rate-limit/timeout counts,
  cooldown kind/until/remaining/reason, next allowed request).
* `next_allowed_request_utc()` combines cooldown and pacing deadline.

Enforced floors: MusicBrainz 1.1s (configured 1.5s), HDRR 2.0s (configured 2.0s); SonoVault 3.2s,
Discogs 1.2s, AudioMeta 0.85s, Research/Wikidata 1.0s.

`provider_policy.provider_report` now also surfaces per-provider `pacing`
(`cooldown_until_utc`, `cooldown_remaining_seconds`, `last_request_utc`, `last_status`,
`last_http_status`, `error_kind`, `rate_limited_recent`), so a resumed run can report deferred
provider work with a concrete retry instant.

### 2.8 SonoVault licensing (requirement 8)

No change. `SONOVAULT_PLAN_TIER` gating, `DISABLED_RESEARCH_PROVIDERS`, ToS Section 7 handling and
`sonovault-cleanup` are untouched. Nothing bypasses policy or asserts a paid subscription.

### 2.9 Regression testing and CI (requirement 9)

* Full suite: **189 passed, 0 failed**, run with an isolated `HOME`, isolated `MUSICVAULT_CONFIG_DIR`,
  no cloud keys and external sockets blocked by `tests/conftest.py`.
* The three previously "environmental" failures now run and pass:
  * two compressed-stream acoustic tests, with `ffmpeg` on `PATH`;
  * the installer test, with a `python3` on `PATH` that can import `mutagen`.
* `.github/workflows/ci.yml` now installs `ffmpeg` via `apt-get`, so those acoustic tests are
  exercised in CI rather than failing on a missing binary. CI already installs the package into the
  runner's system interpreter, which satisfies the installer check.
* Three assertions that encoded superseded policy were updated (HDRR is always artist-derived; a
  standalone key can never be HIGH). The disagreeing-key case still asserts LOW.

### 2.10 Termux validation against an isolated clone (requirement 10)

See section 5.

---

## 3. Files changed in this release

| File | Change |
| --- | --- |
| `musicvault/providers/hdrr.py` | Track-level vs artist-derived genre provenance |
| `musicvault/core/genre.py` | Weighted `catalogue_track_level` vote |
| `musicvault/core/rules.py` | Admit track-level HDRR genre; MEDIUM acoustic key; track-level evidence vs discouraged hint |
| `musicvault/core/coverage.py` | `_genre_routing_eligible`; routing accepts validated MEDIUM |
| `musicvault/core/matcher.py` | ISRC-vs-duration ordering, edition-aware conflict labels, ISRC/edition guard |
| `musicvault/core/replay.py` | Re-evaluation path + ISRC reuse guards |
| `musicvault/core/researcher.py` | ISRC reuse guards |
| `musicvault/core/acoustic.py` | Standalone key tiers, hardstyle fold, integer BPM, analyzer version |
| `musicvault/providers/base.py` | Pacing floor, jittered transient backoff, usability/telemetry |
| `musicvault/core/provider_policy.py` | Pacing telemetry in the provider report |
| `.github/workflows/ci.yml` | Install `ffmpeg` |
| `tests/test_v2064_acoustic_key_and_tempo.py` | New — 23 tests |
| `tests/test_v2064_provider_pacing.py` | New — 12 tests |
| `tests/test_v2064_genre_routing_reconciliation.py` | New — 15 tests |
| `tests/test_v2064_verification_routing_reporting.py` | Existing v2.0.6.4 suite — 12 tests |
| `tests/test_hdrr_and_artist_rules.py`, `tests/test_v206_acoustic_licensing_and_orchestration.py` | Updated superseded-policy assertions |
| `CHANGELOG.md` | Release notes |

---

## 4. Outstanding limitations

1. **No production measurement.** The production DB and backup were unreachable, so no before/after
   production counts exist. Run section 5 on your machine to obtain them.
2. **Standalone acoustic HIGH is a product threshold, not ground truth.** It is calibrated on
   synthetic references. If real-world precision proves lower, raise `r`/margin thresholds in
   `_score_chroma_to_camelot`; the corroborated path is unaffected.
3. **HDRR track-level genre is single-source evidence.** It reaches MEDIUM alone and HIGH only with
   independent corroboration. It will not resolve the routing backlog on its own.
4. **Routing still requires identity readiness, research completion and a unique destination
   folder.** MEDIUM eligibility removes the genre blocker, not the others; use
   `routing.<scope>.blockers` to see what remains.
5. **`already_correctly_located` is still HIGH-only.** A MEDIUM classification cannot mark a track
   as already correctly placed.
6. **Offline runs have no folder inventory.** `routing.<scope>.authority` will read
   `degraded_no_folder_inventory`; destination-side route counts are then not meaningful.
7. **Acoustic BPM octave correction is validated on synthetic audio**, not on your library. Re-run a
   small `analyze-acoustic` batch before a full pass.
8. **Draft PR creation:** if the automation in your environment could not open it, use the compare
   link in the delivery message.

---

## 5. Validation commands (Termux / Debian PRoot)

All of this is read-only against production. `replay-research` runs offline with a hard network
guard and, in dry-run mode, on a disposable copy of the database.

### 5.1 Create an isolated clone

```bash
# 1. Record the production DB fingerprint so you can prove it is untouched
sha256sum ~/.config/musicvault/musicvault.db | tee ~/prod_db.sha256

# 2. Isolated config directory (credentials are copied, production is never written)
mkdir -p ~/mv_isolated
cp ~/.config/musicvault/.env        ~/mv_isolated/.env
cp ~/.config/musicvault/token.json  ~/mv_isolated/token.json 2>/dev/null || true
chmod 600 ~/mv_isolated/.env ~/mv_isolated/token.json 2>/dev/null || true

# 3. Consistent clone via the SQLite backup API (safe while the app is closed)
python3 - <<'PY'
import os, sqlite3
src = os.path.expanduser("~/.config/musicvault/musicvault.db")
dst = os.path.expanduser("~/mv_isolated/musicvault.db")
with sqlite3.connect(f"file:{src}?mode=ro", uri=True) as s, sqlite3.connect(dst) as d:
    s.backup(d)
with sqlite3.connect(dst) as c:
    print("integrity:", c.execute("PRAGMA integrity_check").fetchone()[0])
PY
```

### 5.2 Offline reconciliation (zero network, zero writes)

```bash
export MUSICVAULT_CONFIG_DIR=$HOME/mv_isolated

musicvault status                     # local only, no network calls

musicvault replay-research --offline --scope all \
  --export-json        ~/mv_isolated/replay_before.json \
  --export-csv         ~/mv_isolated/field_before_after.csv \
  --export-review-csv  ~/mv_isolated/review_queues.csv
```

Dry-run mode performs **0 mutations** and the offline guard guarantees `network_requests == 0` and
`audio_bytes_downloaded == 0`. Inspect:

* `routing.<scope>.routes` and `routing.<scope>.blockers` — why tracks are not routing-ready
* the review queues CSV — ambiguous matches, insufficient evidence, terms holds, artist conflicts

### 5.3 Re-evaluating stored evidence (isolated clone only)

```bash
musicvault replay-research --offline --scope all --apply --create-backup --batch-size 100
# resume an interrupted apply with the same selection:
musicvault replay-research --offline --scope all --apply --resume --run-id <run_id>
```

This writes only to `~/mv_isolated/musicvault.db`. Production is untouched because
`MUSICVAULT_CONFIG_DIR` points at the clone.

### 5.4 Comparisons and previews

```bash
# After the apply, capture the after-state and diff the two JSON reports
musicvault replay-research --offline --scope all --export-json ~/mv_isolated/replay_after.json
python3 - <<'PY'
import json, os, collections
d = os.path.expanduser("~/mv_isolated")
a = json.load(open(f"{d}/replay_before.json"))["coverage"]
b = json.load(open(f"{d}/replay_after.json"))["coverage"]
for scope in ("source", "destination", "unique"):
    print(scope, "routes before:", a["routing"][scope]["routes"], "after:", b["routing"][scope]["routes"])
PY
```

Sheet-write preview (read-only; performs no writes):

```bash
musicvault sheets-sync --export-json ~/mv_isolated/sheet_write_preview.json
```

To reconcile the Tracks tab fully offline, pass a saved read-only snapshot:

```bash
musicvault replay-research --offline --scope all \
  --sheet-snapshot ~/mv_isolated/tracks_snapshot.json \
  --export-json ~/mv_isolated/replay_offline_sheet.json
```

(The snapshot itself must be produced by a read-only Sheets fetch; doing so is a live read, so it is
not part of the "no network" step.)

### 5.5 Optional acoustic spot-check (bounded, still no sheet writes)

```bash
musicvault analyze-acoustic --scope destination --limit 5 --max-mib 32 --max-file-mib 8
```

This downloads a bounded number of audio ranges. Skip it if you want a strictly zero-transfer run.
Re-analysing previously analysed tracks requires `--reanalyze-outdated` (analyzer version is now
`2.0.6.4`).

### 5.6 Prove production was untouched

```bash
sha256sum -c ~/prod_db.sha256          # must report OK
rm -rf ~/mv_isolated                   # discard the clone when finished
```

### 5.7 Rollback

Nothing to roll back in production. For the clone, delete `~/mv_isolated`. If you applied a replay
there and want the pre-apply state back, restore the verified backup that `--create-backup` printed.

---

## 6. Remaining product risk to watch

1. Acoustic standalone key precision on real audio (monitor the LOW/MEDIUM/HIGH distribution).
2. HDRR track-level genre precision — it is a catalogue label, not a recording-verified tag.
3. Hardstyle fold correction on genuine slow-tempo hardstyle (the `Slowtempo` exemption is the only
   guard; watch the 140–149 BPM boundary).
4. Routing volume after MEDIUM admission — confirm the move preview stays sane before authorising any
   apply, which remains gated behind `--approved-preview` + `--confirm-sha256`.

---

## 7. Audit follow-up patch (post-2fc08c4)

Four defects from the independent review of `2fc08c4` are fixed in one focused patch on
`freebuff/v2064-dev`. No engine redesign, no database reset, no cache invalidation, no library scan,
and no Drive or Sheets mutation.

### 7.1 What changed

| Area | Defect | Fix |
| --- | --- | --- |
| Acoustic key | `Cmaj7 (C E G B)` scored as `9A` E minor, first MEDIUM and then HIGH as windows agreed. The margin gate cannot see it because the rival sits closer than the runner-up. | `_score_chroma_to_camelot` now tests which triads the observed pitch-class set actually contains. Sparse harmony fitting >1 complete triad, or none, stays `LOW` for review. |
| Tempo fold | Hardstyle band starts at 142 but the fold guard required `>= 150`, so a folded 74 BPM reading stayed 74 at MEDIUM. | 140–149 doubling now requires independent tempo evidence (catalogue BPM or embedded tag); otherwise the reading is retained and held for review. |
| Routing | A single-source MEDIUM genre produced the same `preview_ready` label as corroborated evidence. | New `preview_ready_provisional` route plus machine-readable evidence fields; move authority unchanged (`False`). |
| Pacing | `_load_persisted_operational_state` replayed `last_request_utc` against `default_delay`, ignoring the provider floor. | Uses `_effective_pacing_delay()`. |

### 7.2 Measured behaviour (regression fixtures, not production audio)

| Fixture | Before | After |
| --- | --- | --- |
| Cmaj7 / Cmaj9 / Fmaj7 (3 windows) | `9A`, `9A`, `8A` at MEDIUM–HIGH | `LOW`, reason names both interpretations |
| C major I–IV–V–I progression | `8B` | `8B` HIGH (unchanged) |
| Am7 / Emin7 / C6 | HIGH | HIGH, same Camelot number (relative pair) |
| Power chord C5 | LOW by margin | LOW, `mode undetermined` |
| 74 BPM Hardstyle, no reference | 74 MEDIUM | 74 **LOW, held for review** |
| 74 BPM + catalogue 148 / tag 148 | 74 MEDIUM | 148 HIGH / 148 MEDIUM, `octave_corrected=True` |
| 74 BPM + catalogue 74 | 74 HIGH | 74 HIGH (unchanged) |
| 75 / 78 BPM Hardstyle | 150 / 156 | unchanged |
| 150 / 160 / 170 / 174 / 180 / 190 BPM | unchanged | unchanged |
| Single-source MEDIUM genre | `preview_ready` | `preview_ready_provisional`, destination still shown |
| Restart with configured 0.4s, floor 2.0s | 0s restored pacing | 1.5s remaining of 2.0s |

Caveat: these are synthetic DSP fixtures. They demonstrate the guard behaves as specified; they do
not establish real-world key accuracy.

### 7.3 Tests

```
TMP_CI_HOME=$(mktemp -d); HOME=$TMP_CI_HOME MUSICVAULT_CONFIG_DIR=$TMP_CI_HOME/.config/musicvault \
  PATH="$PWD/.venv/bin:$PATH" .venv/bin/python -m pytest tests/ -q -p no:cacheprovider
```

Result: **227 passed, 0 failed** (was 189). New coverage:

* `tests/test_v2064_acoustic_key_and_tempo.py` — 28 added: Cmaj7 and six transpositions, inversion,
  relative-pair seventh chords, multi-chord progression, power chord, noise, LOW-never-promoted, the
  corroborated path still winning, the 140–149 tier, 75→150, 150–170 unchanged, hardcore/uptempo/DnB
  controls, out-of-window control, raw-vs-resolved auditability.
* `tests/test_v2064_provider_pacing.py` — 3 added: floor-vs-configuration restart, legacy saved row,
  restored cooldown with a floor.
* `tests/test_v2064_genre_routing_reconciliation.py` — 8 added: single-source provisional,
  two-family corroborated, HIGH, syndicated families, artist-rule-only, manual/embedded, unknown,
  and text-only identity not counting as recording verification.
* `tests/test_v2064_verification_routing_reporting.py` — 1 added: report-level provisional route with
  all move-safety flags and summary counters.

Not run: no live Sheets write test, no live Drive move test, no production audio benchmark, no
provider network call. Those require the pilot authorisation below.

### 7.4 Compatibility and migration

* No schema change, no migration, no cache invalidation.
* Existing scan evidence is reusable: genre/BPM/key values are unchanged in storage; only confidence
  and the routing label are recomputed at report time.
* Consumers: route keys are additive. `routing_ready` remains corroborated-only, so existing counters
  do not silently inflate; `routing.<scope>.ready_by_confidence` and `provisional_tracks` are new.
  CSV export has a fixed column list and was extended in the same change.
* `organizer.routing_choice` reads the Sheet row, not the coverage route, and is untouched.
* Ambiguous keys that were previously stored as MEDIUM/HIGH acoustic candidates keep their stored
  status until re-analysis. **Recommended targeted action:** re-run `analyze-acoustic` with
  `--reanalyze-outdated` on the affected subset only (see 7.5). Full-library re-analysis is not
  required and is not authorised here.

### 7.5 Targeted re-analysis (optional, bounded, no Sheets writes)

```bash
# Only tracks whose stored key was acoustic and whose confidence was HIGH/MEDIUM need a second look.
sqlite3 ~/mv_isolated/musicvault.db "
  SELECT COUNT(*) FROM acoustic_analyses WHERE key_confidence IN ('HIGH','MEDIUM');"

# --reanalyze-outdated requires explicit folder/file scoping (scan_orchestrator enforces this).
musicvault analyze-acoustic --scope destination --folder-id "<VAULT_TOP_LEVEL_FOLDER_ID>" \
  --reanalyze-outdated --limit 25 --max-mib 32 --export-json ~/mv_isolated/acoustic_after.json
```

Compare before/after `key_confidence` counts; only re-run the rest if the LOW share is material.

### 7.6 Release gates

* **Read-only preview deployment: GO.** The full suite passes, the changes are additive to the
  report schema, and no write path was touched. Deploy to Termux with:
  ```bash
  cd ~/Music-Organiser-Google-Drive-   # or wherever the clone lives
  git fetch origin && git checkout freebuff/v2064-dev && git pull --ff-only
  pip install -r requirements.txt

  # Zero-network read-only coverage report (re-uses stored evidence; no scan, no writes)
  musicvault replay-research --offline --scope all --export-json ~/coverage_audit_fix.json

  # The live read-only Sheets/Drive preview is a separate, optional live read
  musicvault preview --limit 25 --export-json ~/preview_audit_fix.json
  ```
  Then confirm in the JSON: `routing.<scope>.ready_by_confidence`,
  `routing.<scope>.provisional_tracks`, `routing.<scope>.move_authorized == 0`,
  `routing.<scope>.executable == 0`, and per-row `move_authorized == False`,
  `executable == False`. Note that `replay-research --scope all` is validated only against an
  isolated clone (section 5); run it there first.
* **Live Sheets writes: NO-GO.** Not attempted and not authorised by this patch. Prerequisite is an
  explicit signed-off preview (`--approved-preview` + `--confirm-sha256`) over a reviewed subset.
* **Live Drive moves: NO-GO.** `move_authorized` and `executable` are hard-coded `False`; a
  separately authorised execution workflow must be built before any move, and a single uncorroborated
  provisional preview must never be carried into it without track-specific review.

### 7.7 Production state

No production Google Sheet was written, no Drive file was moved, renamed or deleted, and no
production database or cache was modified during this work. All figures above come from synthetic
fixtures and the repository's own test database; the production snapshot was not reachable from this
environment, so no production before/after counts are claimed.
