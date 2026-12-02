# Changelog

## 2.0.6.4

Offline verification, routing diagnostics and resume reporting. No algorithm, threshold or
provider-policy changes, and no production DB, Drive or Sheets mutation.

- Fixed `verify_candidate` (`musicvault/core/matcher.py`) evaluating duration before ISRC equality,
  which rejected an exact-ISRC identity match as `Duration conflict` whenever the local runtime
  diverged by more than 3s / 2%. Exact ISRC equality now returns `ISRC supported`; a differing
  ISRC still returns `ISRC conflict`; the 3s / 2% `Duration supported` / `Duration conflict` rule is
  unchanged when no ISRC is available, so no acceptance threshold was lowered.
- Added edition-aware conflict labelling in `verify_recording_candidate`: a local `Extended Mix` /
  `Radio Edit` marker against a candidate that does not repeat it, combined with a runtime
  divergence, now reports `Version conflict` instead of `Duration conflict`. Both states remain
  non-accepted, so this separates "wrong edition" from "wrong recording" for diagnostics only.
- Added a `routing` section to the coverage summary (`musicvault/core/coverage.py`) with per-scope
  route counts and, for every non-ready route, the blocking field breakdown bucketed as
  `missing_evidence`, `conflict`, `candidate_only` or `terms_hold`. Each scope is labelled
  `full_folder_inventory` or `degraded_no_folder_inventory` so an offline run without Drive folder
  inventory cannot be misread as a real destination-side blocker count.
- Replaced the single generic pause reason in `musicvault/core/process.py` with
  `classify_pause_state`, and added `progress_breakdown` to the process summary. A `paused` run now
  states whether it stopped for immediately eligible hydration/research, for a provider-deferred
  enrichment backlog (with next due time), or for an all-provider outage, instead of reporting
  `paused` alongside `work_remaining=False` without explanation.
- Added `tests/test_v2064_verification_routing_reporting.py` (12 tests) covering ISRC precedence,
  unchanged duration tolerance, edition-vs-duration labelling, routing route/blocker counts,
  blocker-bucket integrity, and all four pause states.


## 2.0.6

- Added first-party local acoustic BPM and Camelot musical key analyzer (`musicvault/core/acoustic.py`, `musicvault analyze-acoustic`, and `process --acoustic`) using bounded HTTP 206 Range WAV PCM seeking and `ffmpeg` compressed stream decoding, dual-window stability validation, genre/Slowtempo-aware half-time/double-time correction, and tonal certainty gating (`LOW` results retained internally in `acoustic_analyses`, `MEDIUM`/`HIGH` promoted as `local_acoustic`).
- Replaced global-only provider clearance with per-provider licensing verification (`TERMS_CLEARED_PROVIDERS` and `PROVIDER_LICENSING_REGISTRY` in `musicvault/core/licensing.py`), verifying Discogs zero-raw-cache CC0 compliance, blocking unverified aggregators (`AudioMeta`), and gating `SonoVault` by plan tier.
- Added independent CC0 / first-party evidence sufficiency (`evaluate_cleared_field_sufficiency`) so restricted corroborating sources (`Discogs`, `AudioMeta`) never block fields independently supported by open CC0 (`MusicBrainz`) or first-party (`local_acoustic`) evidence.
- Added `musicvault sonovault-cleanup` auditing and transactional cleanup for SonoVault API ToS Section 7 rolling 30-day free-tier cache expiration and derived metadata provenance.
- Expanded `SUBGENRE_PARENT` and `_SUBGENRE_ALIASES` (`Drift Phonk`, `Melodic Dubstep`, `Peak Time Techno`, `Electro House`, `Deep House`, `Euro House`, `Big Room`, `Tribal House`, `Psytrance`, `Hard Trance`, `Uplifting Trance`, `Tech Trance`, `Progressive Trance`, `Dance Pop`, `Alt Pop`, `Indie Rock`, `Metalcore`, `Hardcore Hip-Hop`, `East Coast Hip-Hop`, `Pop Rap`, `Riddim`, `Brostep`) without inflating confidence, and enforced strict precedence of track-specific recording-verified evidence over artist-level rule defaults.
- Added single-folder (`--folder-id`) pipeline scoping and resumable multi-stage readiness planning (`inventory -> hydrate -> acoustic -> research -> preview`).

## 2.0.5

- Added field-specific evidence provenance model separating recording identity confidence (`ISRC supported`, `Duration supported`, cross-candidate ISRC verification) from genre provenance (`recording_specific`, `artist_derived`, `unknown_provenance`) and field confidence (`HIGH`, `MEDIUM`, `LOW`).
- Retained HDRR classifications as `artist_derived` (`LOW` on their own, preserved in `hdrr_raw_genres` and hints unless independently supported) after empirical verification against HDRR `llms.txt` and 2,228 cached track records; prevented inferring unavailable BPM, key, or duration from HDRR while allowing exact HDRR recording ISRC/identity corroboration.
- Enforced exact version-aware identity checks and held fuzzy/unknown-provenance genre matches at `LOW` across proposal, coverage, organizer, and Google Sheets sync paths.
- Extended `Artist_Rules` with artist alias matching (`aliases` and pipe-delimited sheet aliases) and version/edition-specific track exceptions (`version:`, `edition:`, and version-compatible title overrides).
- Added documented `musicvault replay-research` offline cached research recovery command (dry-run by default, strict `0`-network-request guard, resumable `replay_runs`/`replay_work` batch checkpoints, per-track failure isolation, idempotent reruns, and 4 structured review queues).
- Fixed provider coverage attribution and expanded diagnostics across all 10 fields (`artist`, `title`, `edition`, `duration`, `bpm`, `key`, `genre`, `subgenre`, `label`, `isrc`), separating local/locked values, `MEDIUM`/`HIGH` provider proposals, `TERMS_HOLD` items, mapping holds, and live writes (`0` without approval).

## 2.0.4

- Added full-vault spreadsheet intelligence honoring human verification locks and deliberate holds in `Tracks` columns `L` (`Processing Status`), `M` (`Analysis Confidence`), and `P` (`Notes / Override`, stripping automated `[Vault audit ...]` footers) alongside `Q:AA`.
- Treated `"Unclassified"`, `"Needs Review"`, and `"*Subgenre pending"` / `"*(review)"` cells as upgradable placeholders while strictly preserving existing text when evidence is `LOW`, `MISSING`, `CONFLICT`, or held under `TERMS_HOLD`.
- Added evidence-backed `"Dance / Club"` & `"Dance & Club"` $\to$ `"Hardstyle"` upgrades requiring recording-verified catalogue support without blanket club rewrites, artist-only inference, or BPM-only inference, while preserving genuine slow-tempo Hardstyle (`Slowtempo`).
- Re-enabled recording-verified granular subgenre classification (`Euphoric`, `Rawstyle`, `Rawphoric`, `Xtra Raw`, `Reverse Bass`, `Slowtempo`, `Uptempo`, `Frenchcore`, `Hard Techno`, `Liquid`, `Neurofunk`, `Jump Up`, `Dancefloor`, etc.) under the approved `SUBGENRE_PARENT` taxonomy.
- Normalized verified/proposed BPM display to rounded integers while retaining raw float measurements, provenance, same-integer clustering (`<= 0.5 BPM` spread), and track-corroborated `0.5x`/`2x` octave reconciliation.
- Strengthened edition matching across `original`, `remix`, `edit`, and `extended` versions.

## 2.0.3

- Added source and vault inventory by Drive file ID with folder-level resume checkpoints and atomic publication per root.
- Added explicit schema 3 migration (supporting both WAL and rollback-journal DBs), verified online backups, and per-database CLI locking.
- Added a resumable full-library processor with bounded hydration, essential-field SonoVault fallback protection (deferring on primary cooldowns/quotas without burning fallback credits), per-batch budget replenishment, bounded enrichment retries, persisted quota blocks (`clear-quota`), and circuit breakers with server deadline tracking.
- Restored v2.0.2-consistent `PROVIDER_TERMS_CLEARED=False` in-session research and candidate/coverage visibility while gating restricted `provider_cache` persistence and holding spreadsheet proposals under `TERMS_HOLD`.
- Added local coverage and Sheets/routing previews (decoupling parent-genre routing readiness from optional 10-field completeness, recognizing nested Vault genre subfolders, and holding overlapping roots across both unified and standalone previews).
- Blocked Drive and Sheets mutations unconditionally at the API request boundary.
