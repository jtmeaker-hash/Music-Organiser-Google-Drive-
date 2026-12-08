# MusicVault v2.2.0 — implementation report

Branch: `freebuff/v220-roadtrip`, based on `freebuff/v217-full-library` (`22da554`, v2.1.7.3).
Candidate only: nothing was published, merged or installed over the live environment.

## 1. Scope delivered

| Brief | Delivered |
| --- | --- |
| P0 reliability | `core/reliability.py`: stall causes, phantom-run diagnosis with gated reconciliation, revisit guard, honest progress. New `musicvault reliability`. |
| P1 key recovery | `core/camelot.py`, `core/key_recovery.py`, `providers/getsongbpm.py`, `providers/acousticbrainz.py`, `core/provider_registry.py`, tuning-corrected chroma, `musicvault key-recovery`, `musicvault key-override`. |
| P2 metadata | Missing-field provider selection, no repeat of terminal research, HDRR kept as the preferred harder-styles subgenre source, existing BPM/identity safeguards untouched. |
| P3 Vault | `core/vault_folders.py`, `musicvault vault-folder-plan`, `musicvault vault-folder-execute`; canonical destinations, dedupe, approved one-attempt creation with read-back. |
| P4 Sheets | `core/key_sync.py`, opt-in key columns in `sheet-setup --key-columns`, 24-value Camelot dropdown, User Key validation/locks, machine-column preview and gated writes. |
| P5 UX | Rewritten grouped menu (0–22), seven new subcommands, `progress`, previews/approvals/journals, ETAs that can say “unknown”. |
| P6 QA | 36 new offline regressions, schema migration test, provider parsing tests, folder fixtures, override/lock tests. |

## 2. Provider research and verdicts

| Provider | Availability | Licence / persistence | Identity | Hard-dance coverage | Verdict |
| --- | --- | --- | --- | --- | --- |
| GetSongBPM (`https://getsongbpm.com/api`) | Public API key, ~3,000 req/h | Data CC BY 4.0; API requires a visible backlink; persistence allowed with attribution | Exact recording/song entity | Medium (community-sourced) | **Integrated**, key + BPM |
| AcousticBrainz (`https://acousticbrainz.org`) | Public, no key | CC0; persistence allowed | MusicBrainz recording ID | Weak/frozen (2022) | **Integrated**, optional MBID backfill |
| Beatport (`https://api.beatport.com`) | Partner agreement required | API data may not be reproduced or stored | Release/track | High | **Not integrated** (no licence to persist) |
| TuneBat (`https://tunebat.com`) | No public API; values sourced from Spotify | Scraping prohibited | Song | Medium | **Not integrated** (only reachable via paid Songstats) |
| Discogs / MusicBrainz | Public APIs | CC0 core / terms | Release-level | Low for key | Not key sources; unchanged for identity |
| HDRR | Project-configured cache | Terms-gated TTL | Subgenre suggestions | High (harder styles) | Preserved as preferred harder-styles subgenre source, not a key source |

The registry encodes these facts (`provider_registry.PROVIDERS`) and the tests assert that Beatport
and TuneBat are never selected for key work. GetSongBPM candidates carry `licence`, `attribution`,
`persistence` and `raw_key` in `source_metadata`, so any UI that shows a GetSongBPM value can show
the required attribution.

## 3. Key recovery model

States:

- `locked` — explicit manual value (override or Sheet User Key), authoritative.
- `verified` — acoustic HIGH (or a locked equivalent), accepted for downstream use.
- `provisional` — medium/low evidence or an embedded tag used only as a reference hint.
- `conflict` — independent sources disagree (acoustic vs provider, provider vs provider). Both
  values are retained and nothing is applied.
- `missing` — no recording-level evidence.

`routing_blocker` is always `False` and `parent_routing_allowed` always `True` in the serialised
state. Coverage (`usable_total`, `usable_percent`, `missing_percent`, `evidence_percent`) is
explicitly labelled as coverage, with an `accuracy_note` pointing at independent labels.

Apply is gated by: exact preview fingerprint, `DRY_RUN=false`, `KEY_RECOVERY_APPLY_ENABLED=true`,
a journal path, and re-collection of state at apply time. Any disagreement re-appears as a conflict
rather than being force-written.

## 4. Acoustic key detection change

`estimate_tuning_cents()` estimates a global offset from spectral peaks (62 Hz–2 kHz, local maxima,
magnitude-weighted circular mean). Chroma weights are rebuilt per 2-cent bucket and the offset is
removed before folding energy onto a semitone.

A 5-cent dead band is deliberate: on noise-degraded synthetic material the estimator reported
~1 cent, and correcting that split triad energy enough to demote a correct key from MEDIUM to LOW
(“mode undetermined: no complete triad”). With the dead band the noise calibration is unchanged
and genuinely detuned material is corrected.

Measured on this implementation (synthetic, deterministic):

| Fixture | Result |
| --- | --- |
| Clean triad, 24 keys | 24/24 correct; r ≈ 0.85–0.91, margin ≈ 0.27–0.32 (existing v2.0.6.4 benchmark) |
| Noise-degraded (0.08/0.10), correct key | MEDIUM retained, r ≈ 0.77–0.80 (existing calibration) |
| Detuned +30–35 cents, kick-overlaid minor/major triads | Correct Camelot key, HIGH/MEDIUM; tuning estimate 20–50 cents |
| Heavy noise (0.15) | May abstain to LOW; never promoted to a wrong key |

**Accuracy on real hardstyle/hardcore is not measured.** No independently labelled reference audio
was supplied, and this sandbox has no ffmpeg to decode any. The synthetic fixtures prove the
estimator and the conflict safeguards work; they are not evidence of real-world accuracy. The
`benchmark-key` workflow remains the way to measure it on a device with labelled tracks.

## 5. Coverage vs accuracy vs eligibility

- Coverage is now per field and per scope, computed from stored evidence only.
- Accuracy requires labelled references; the report never converts coverage into an accuracy claim.
- Eligibility (what a run may attempt) is separate again: terminal research at the current content
  version is not revisited, manual locks are never re-researched, and provider choice follows the
  missing field.
- Development targets (inventory 100%, parent genre 95%+, BPM 95%+, key 85%+) are **not claimed**.
  They cannot be verified without the live library and labelled references; the acceptance runbook
  records the measured values on the device.

## 6. Vault routing and folder creation

`plan_folder_creation` canonicalises parent/subgenre, drops a subgenre that does not belong to the
parent, deduplicates case/alias variants, detects two existing folders with the same canonical name,
and never proposes a move. `execute_folder_creation` requires:

- exact plan fingerprint and an explicit `approved_folder_keys` set equal to the plan’s create set;
- `DRY_RUN=false` and `VAULT_FOLDER_APPLY_ENABLED=true`;
- a journal path and a per-run folder cap;
- one `create_folder_once` attempt per folder, with parent listing before and read-back after.

An exception during create is recorded as `unknown` and is **not** retried automatically. Moves stay
in the existing approved route execution, so creating a folder cannot move a file.

## 7. Google Sheets

- `sheet-setup` without `--key-columns` is byte-for-byte the v2.1.7.3 contract (8 headers, 2
  dropdowns); all 119 existing sheet/menu/wiring tests pass.
- `--key-columns` adds User Key, Suggested Key, Key Source and Key Sync State plus the 24-value
  `User Key` dropdown, still in one atomic batchUpdate with read-back.
- `key_sync.build_key_sync_plan` validates explicit User Key cells, holds duplicate headers, missing
  Drive IDs and invalid values, and keeps unresolved/suggested/verified distinct.
- `apply_key_locks` writes only local locks, never Sheet cells. `apply_key_sheet_updates` writes only
  machine columns through a controlled writer, never User Key or a formula, and is fingerprint-,
  journal- and switch-gated.

## 8. Tests and verification

- Baseline (v2.1.7.3, untouched): 811 passed, 3 failed.
- Candidate: **847 passed, 3 failed**. The three failures are the baseline environment-bound
  installer and ffmpeg-fixture cases; the analyzer-version assertions that initially failed were
  updated to 2.2.0 and now pass.
- New: `tests/test_v220_roadtrip.py` (36 tests) covering Camelot, registry licensing/selection,
  GetSongBPM/AcousticBrainz parsing, key states/conflicts/locks, Sheet key sync holds, folder
  dedupe/creation, reliability, schema 3→4 migration, tuning correction and detuned key detection.
- Superseded assertions changed deliberately: schema version 3→4, analyzer version 2.0.7→2.2.0,
  `SHEET_SETUP_VERSION` v2.1.6.1→v2.2.0, menu labels, version 2.2.0. No behavioural assertion was
  weakened.

## 9. Known issues / follow-ups

1. Real hardstyle/hardcore accuracy unmeasured (see §4).
2. GetSongBPM attribution must be visible wherever its values are displayed.
3. AcousticBrainz coverage is weak for hard dance and frozen since 2022.
4. Analyzer 2.2.0 marks all stored acoustic evidence for reanalysis; run it bounded and resumable.
5. Vault folder creation is limited to direct children of the Vault root; nested parent/subgenre
   trees are not created.
6. Machine key columns require an explicit `sheet-setup --key-columns` before `key-sync` can write
   them.
7. The staged commits are local to the candidate branch; nothing has been pushed or published.
