# MusicVault v2.2.4 — production findings and reconciliation

Base: `release/v2.2.3.1` at `6861af643af0088a1cd9ccfaee426f526ac45618`.

This document records what the production observations mean and what changed in the engine. The
numbers below are the operator's production observations. They are not fixture assumptions and they
are not acceptance targets. No synthetic run is used to claim a better completion percentage.

## 1. Sheet preview: 712 → 665 → 661 + 4

The whole-library preview proposed 712 BPM writes. The later run proposed 665. Of those 665, 661
repeated a value the database had already resolved, four contradicted a resolved value, and the
engine labelled all 665 "newly resolved metadata".

Cause: `sheets_sync.build_tracks_write_preview` read only the Sheet row. `rules.planned_row` also
read only the Sheet row. A durable `field_decisions` value, a `manual_field_locks` row and an
unresolved `metadata_conflicts` row were invisible to the planner, so a resolved value was proposed
again as a discovery.

Fix (v2.2.4):

- The planner loads durable authority once and reads it as authority, not as evidence.
  `rules.planned_row` accepts `field_authority`; a durable decision with the same value keeps its own
  level and state, so a HIGH_LOCKED decision is not downgraded to MEDIUM.
- `field_contract.evaluate_change` classifies every allowed write as `existing_transferred`,
  `newly_resolved`, `confidence_upgrade` or `correction`. A value that repeats a durable decision is
  `existing_transferred`. A value that differs from a durable decision is held (`durable_conflict`),
  never overwritten.
- The four conflicting records (Galway Girl, Keep on Moving, Enemy, Black and Yellow) are held for
  review. The engine does not assume that either side is correct. The hold names the stored value,
  the proposed value and the decision state.

Reconciliation the report now prints: existing transfers + new discoveries + upgrades + corrections
+ authority holds = every selected field.

## 2. The 48 durable keys appeared as "missing evidence"

48 tracks with a newly persisted durable key appeared in BPM proposal rows, but their key review
state said missing or unsupported evidence.

Cause: the durable key was never injected into the proposal. The resolver had no current key
candidate, so `planned_row` saw an empty value and wrote a review state that meant "no evidence".

Fix: `_apply_durable_proposal` fills an empty or placeholder proposal field from a usable durable
decision. `planned_row` then records the key as a durable transfer with source `durable_decision` and
the decision's own state. New-evidence sufficiency and provider-term checks are not re-applied to a
value that was already persisted under those terms.

## 3. Key provenance: 75 decisions attributed to Local Acoustic DSP

All 75 applied key decisions were attributed to Local Acoustic DSP while the plan classified them as
recording-verified catalogue evidence.

Cause (two defects, not one):

1. `acoustic.py` creates the first-party candidate with `provider="Local Acoustic DSP"` and
   `verification="ISRC supported"` or `"Duration supported"` whenever the file carries an ISRC or a
   duration. That verification describes the *file identity*. `key_recovery.evaluate_key_state`
   treated it as a recording-level catalogue match.
2. The apply path wrote `key_recovery:<provider>` — the provider display name — so the stored reason
   could not state which class of evidence decided the key.

Fix:

- A first-party acoustic candidate is `exact_file` evidence, never `identity_verified`.
- Provenance is a structured label: `acoustic:local_acoustic:own_file:HIGH`,
  `catalogue:musicbrainz:ISRC supported:MEDIUM`, `acoustic+catalogue:...`, plus `:stale_analyzer`
  when the analyzer version cannot support the key.
- `key_recovery_audit._candidate_view` and `_plan_item` apply the same guard, so a local reading is
  never accepted as identity-verified catalogue evidence in a plan either.
- `key_provenance.audit_key_decisions` is a read-only audit that classifies each stored decision as
  `valid`, `provenance_correction_required`, `reanalysis_required` or `unresolved`, and explains the
  resolver-verified keys that are not stored.
- `build_key_provenance_remediation_plan` and `apply_key_provenance_remediation` rewrite reason text
  only. They refuse on a digest or drift mismatch, need the local apply switch, journal the original
  reason, change no key value, delete no decision and write no BPM.

## 4. BPM half/double ambiguity

Production examples: 150 versus 75 (Falling Angels), 176 versus 88 (Take Me As I Am), proposed 78
(Let The Games Begin), proposed 79 (Suck This), 160 held because the file was classified Pop
(Ghostbusters remix).

`tempo_resolution.py` now separates: weak rhythmic evidence, genuine half/double ambiguity, incorrect
genre assumption, independent source disagreement, variable tempo, rounding and analyzer limitation.

- A correction needs independent or embedded corroboration. The genre band alone never doubles or
  halves a value.
- A broad label (Pop, Dance, Club) is not authoritative for tempo when a specialist category is
  present. A strong 160 BPM measurement with a Pop label is kept, not held and not doubled.
- No universal Hardstyle minimum, no snapping to 150/155/160.
- `recommend_integer_bpm` and the audit's per-track action come from the same resolver, and every
  output BPM is an integer.

The five named examples are regression fixtures. They are investigation fixtures, not verified
reference BPMs.

## 5. Parent routing: 139 field-level eligible, 548 resolved but blocked

Cause classes the audit now separates by exact file ID: legacy-gate gatekeeping of a field-level
eligible track, unrelated pending provider activity (a provider that cannot supply a parent genre
holding a parent decision), broad release-level tag conflicts, filename-only identity evidence,
disputed genres, low confidence, excluded evidence, unresolved genre, missing approved folder.

`parent_routing_audit.py` reconciles every track into exactly one category and asserts that the
categories sum to the track count. `reconcile_blocked_resolved` states whether each block is
legitimate. `plan_safe_parent_routes` proposes HIGH/MEDIUM routes without lowering a threshold,
without dropping recording-identity protection, without requiring subgenre and without bypassing
licensing. Missing folders are proposals in the plan; no folder is created at plan time.

## 6. HDRR suggested subgenre

827 candidates, 675 artist-derived hints, 152 recording-specific, 136 self-corroboration flags, 99
conflicts.

`suggested_subgenre.py` labels every suggestion with its evidence kind
(`recording_specific`, `artist_derived`, `self_corroborated`, `manual_user`). Artist-derived hints are
never labelled recording-level and never reach HIGH. A user classification wins. Broad Dance/Club
labels become context only and never replace a specialist hard-dance classification. Parent-genre
permission is checked independently of subgenre permission, and subgenre stays optional.

## 7. Progress accounting

Confirmed defects and the fix:

| Defect | Fix |
| --- | --- |
| Completion dashboard: 0 processed after 2,295 tracks | `build_completion_report` takes a `progress` callback and the dashboard reports the real denominator |
| Master Sheet planning: heartbeats only | `build_tracks_write_preview` and `build_master_sheet_plan` take a `progress` callback; the plan stage reports each row |
| Key recovery: 4,590 processed out of 2,295 | stages own their counters and denominators; a stage can never exceed its own total |
| Refused execution reported as completed | `STATE_REFUSED`, `refuse(reason, code)`; a recorded refusal can never finish as `completed` |
| Apply stage used library size | the apply stage denominator is the number of approved actions |

`0/2295` reports `percent: null` and `eta: null`; it never reports a false 100%.

## 8. What is not claimed

- No live Google Drive, Sheets or production database run was made in development.
- The production numbers above are explained from code paths; they are not re-measured here.
- Completion percentages from synthetic fixtures are not reported as production improvements.
