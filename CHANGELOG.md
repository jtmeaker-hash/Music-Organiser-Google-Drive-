# Changelog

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
