# MusicVault v3.0.2 — Operational Hotfix (candidate, 2026-12-18)

Base: `release/v3.0.1` at `bdd378a998c37649f6f97bcf2fa713e26e43be4a`.
Worktree: `.v3-artifacts/v302_hotfix_worktree`, branch `candidate/v302-hotfix-20261218`.
Version bumped to `3.0.2` in `musicvault/__init__.py`, `musicvault/v3/__init__.py`, `musicvault/__main__.py`, `setup.py`, `install.sh` and CLI help.

## P0 — Android export location and recovery

- Central export resolver now selects only a verified writable shared Android Downloads root (`/storage/emulated/0/Download`, with real shared-storage checks); rootfs lookalikes such as `/root/storage/downloads/MusicVault` are rejected for shared selection. `/mnt/android-downloads` is the optional PRoot bind root; a missing bind falls back to the real shared mount when verified, otherwise to the private spool with a warning and exact recovery action.
- New CLI/menu commands: `verify-export-location` (write/readback + diagnostics; `host_proof` is explicit), `recover-pending-exports` (recover spooled reports with unique names and no overwrite), and `reports --out-dir` remains supported. Versioned default results path: `Download/MusicVault/3.0.2/results`.
- Persistent launcher installed outside the repo at `~/musicvault-v302.sh` (with bind `/mnt/android-downloads` and `MUSICVAULT_EXPORT_ROOT=/mnt/android-downloads`); old launchers untouched. This running PRoot session cannot activate the new bind without a native relaunch; default resolution proved using the real `/storage/emulated/0/Download` mount and native host-view `/proc/<pid>/root` readback.
- Recovered 46 v3.0.1 report files into `Download/MusicVault/3.0.1/results` with prefix `recovered_v301_20261217T172503Z__`; source/destination size+SHA checks and native host-view SHA checks all match (`recovered_reports_manifest_v302.json`, `host_view_export_verification_v302.json`).
- A real menu export (option 4) wrote 9 JSON/CSV files into `Download/MusicVault/3.0.2/results`; all 9 match host-view `/proc/<pid>/root` size+SHA. Host-to-guest and guest-to-host sentinel roundtrips matched with the same directory inode (`export_sentinel_roundtrip_v302.json`).

## P1 — Sheet reconciliation and scratch live canary

- Read-only production Sheet V2 classification (no writes): 2333 placeholder-version cells preserved, 3 format-normalization cells ignored, 0 semantic differences, 0 outbox enqueues on isolated copy. The 3 format cells are only `Tracks!K327` (`-`, `- .wav` raw vs effective). Revisions: Sheet 3 (744 rows) vs DB 1/2 preserved; no downgrade queued. Production DB SHA and Sheet values hash unchanged.
- Isolated scratch spreadsheet **MusicVault v3.0.2 SCRATCH CANARY 20261217T225859Z** (`1gIx66f0iyvSO68IqJv3nID7rub3RU1kLrHXBX-6TF4U`) tested real Sheets API readback/metadata, 7 protected ranges, 8 dropdown validations, frozen header, dashboard formulas, exact-ID mapping, duplicate/unknown/out-of-scope guards, manual/editable cell behavior, idempotent and lost-ACK retry, transient/persistent failure recovery, stale-edit conflict, revision race conflict, and revision monotonicity. All canary checks passed; production Sheet/DB/outbox unchanged.
- Code fix found during canary: `flush_outbox` updates its in-memory row after each written cell so later engine cells in the same row do not see a false revision race after the revision cell is written. Scratch title resume/readback now uses the requested title.
- Production `sheet-sync` remains disabled by owner gate; no production Sheet write or outbox replay was performed.

## P1 — Resolver parity and recovery plan

- Same-snapshot parity proved: live preview (existing evidence) 890 genre-accepted-equivalent; isolated persist 890; 0 preview/persist mismatch. Live pre-resolve 770 vs offline benchmark 892 is explained by pre-run stored state versus proposed/persisted evidence; six control traces record per-field source/candidate/authority/projection evidence.
- Deterministic recovery plan prepared: 877 exact IDs, 1829 field changes, allowlist SHA-256 `recovery_plan_allowlist_v302.csv`; plan digest `c606edf409d533604bac97d676f6db344b20688addecd60d3b958b0bd2b176e9`. Isolated apply matches allowlist (0 mismatches). No operational DB persistence.
- Provider statuses/attempts separated from retries and budget; unavailable providers (Discogs token absent, AudioMeta/GetSongBPM terms not cleared, SonoVault policy disabled) left untouched. MusicBrainz 503 title outages and healthy ISRC direct path are recorded without retry storms. Production enablement remains next owner decision.

## P2 — Bounded duplicate identity

- `musicvault/v3/duplicate_identity.py` adds a read-only recording-candidate classifier: exact MD5 remains byte identity; normalized base title + artist overlap + preserved version/remix/edit tokens classify pairs; different artists are not duplicates; conflicts/unverified identity are held. No automatic delete, move, rename, quarantine, ingest or survivor selection.
- Report generated from existing Electric Fox 95-file evidence + read-only operational DB snapshot (`duplicate_identity_v302.json/.csv`): 95 FLAC / 3,237,038,354 bytes, 224,675 cross MD5 comparisons + 4,465 intra comparisons, 0 exact MD5 matches. Historical 37 groups / 37 unique pairs / 74 directional links unchanged. 45 candidate pairs (40 cross-library, 5 intra-batch): 15 cross `HOLD_IDENTITY_REQUIRED`, 5 cross `HOLD_VERSION_REVIEW_UNVERIFIED`, 20 cross `NO_DUPLICATE_EVIDENCE_DIFFERENT_ARTIST`; 4 intra `HOLD_VERSION_REVIEW_UNVERIFIED`, 1 intra `NO_DUPLICATE_EVIDENCE_DIFFERENT_ARTIST`. All prior pairs remain classified; 16 prior filename-title-only pairs resolve to different-artist nonduplicates, 3 to identity holds; 9 new cross pairs appear from normalized artist/version matching. Incoming metadata is filename-only because the prior capture had no embedded tags.
- Decoded PCM comparison `NOT_RUN_NO_LOCAL_PCM_ACCESSED_BOUNDED_SCOPE`: no local FLAC/WAV bytes were downloaded or accessed. Bounded `analyze_pcm_pair` helper is implemented and unit-tested (250 MB/120 s caps; lossless PCM match strong, mismatch not proof of difference).

## Tests, backups and installation

- Full v3 suite: **75 passed, 1 warning in 67.88s** after closing unclosed SQLite source connections in migration/audit/schema paths. The single warning is the pre-existing Starlette/httpx deprecation warning; SQLite ResourceWarnings are eliminated.
- SQLite backups verified (integrity + FK + table counts + restore test) under `.v3-artifacts/v302_hotfix_20261218/backups/`; operational DB SHA `2ef2972a4f66c83b0304db9e403642e86107a70aa337269d48a69d6130677a85` unchanged. Rollback: keep v3.0.1 env/config/DB; restore backup copy only with owner approval; v3.0.2 installed separately in worktree `.venv`.
- Production DB/Sheet/Drive audio/legacy root v2.2.8.1/configs/OAuth token remain unchanged. No production ingest, moves, quarantine, deletes, acoustic scans, bulk provider requests or cutover.
