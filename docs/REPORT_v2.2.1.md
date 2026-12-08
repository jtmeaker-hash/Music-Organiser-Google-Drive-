# MusicVault v2.2.1 — live recovery corrections

Baseline: `release/v2.2.0` at `3bd2a3b`. Schema remains 4; migration history and all acoustic
evidence, manual locks and accepted metadata are preserved.

## Confirmed defects and corrections

1. **Full-library scope.** Key recovery filtered `root_membership.role = 'vault'`, but the established
   contract stores the Vault role as `destination`. Production therefore assessed 900 source records
   and excluded 1,395 Vault-only records. The engine now uses `library_scope.membership_sql_literal`
   for `source`, `vault`/`destination` and `all`. A production-equivalent fixture verifies
   900 source + 1,395 destination = 2,295, with exact per-scope counts.

2. **Provider history.** General research may already have completed a provider lookup. Key recovery
   now reads `tracks.provider_calls_json`/`research_version` and skips that provider at the same
   content version. Dedicated `key_research_work` completion is also reused. Failed, rate-limited and
   budget-exhausted attempts are not treated as complete, so they remain retryable.

3. **MusicBrainz identity.** AcousticBrainz needs an MBID. The engine now:
   - reuses a cached identity-verified `recording_id`/`mbid` from stored candidates;
   - otherwise performs one MusicBrainz recording search, accepting an ID only when ISRC or duration
     verifies the recording (or the candidate itself is ISRC/duration verified);
   - persists the identifier with candidate provenance, so later runs reuse it;
   - records `skipped_no_verified_mbid` rather than sending a text-only ID.

4. **Resolver alignment.** HIGH and MEDIUM keys are usable when the exact file measured them or a
   recording with verified identity supplied them and persistence is licensed. Confidence is never
   raised: a MEDIUM key remains MEDIUM while accepted. Text-only identity, terms-gated SonoVault/
   AudioMeta results and genuine disagreements stay provisional/conflict. Manual locks remain
   authoritative. This matches the library resolver's HIGH/MEDIUM acceptance policy rather than
   imposing a key-only HIGH gate.

5. **Conflict diagnostics.** Every conflict includes competing Camelot values, provider and source
   family, recording ID/MBID where present, confidence, content version, verification, persistence
   decision and an explicit accept/reject reason.

6. **Bounded advancement.** Research now collects the full scope before applying `--limit`, removes
   files whose selected providers are all complete, and orders never-attempted files first, then the
   least-recently-attempted. Repeated 25-track runs advance through the library; budget-exhausted and
   transient-failure work remains eligible.

7. **Provider policy.** Key research honours `DISABLED_RESEARCH_PROVIDERS`; provider reporting now
   includes GetSongBPM and AcousticBrainz. SonoVault free-tier data may be queried for preview but is
   not accepted as a durable key until terms are cleared or the plan is paid. AudioMeta follows the
   same terms-gated rule. Candidate provenance (including MBIDs) is persisted consistently.

8. **Research-only execution.** `musicvault key-recovery --research --execute-research` performs
   bounded lookups and candidate persistence even while global `DRY_RUN=true`. It never applies field
   decisions, writes a Sheet or moves a file. `--apply` retains its exact-hash, journal and
   `KEY_RECOVERY_APPLY_ENABLED` gates.

9. **GetSongBPM remains optional.** It is queried only when configured. The operator does not need an
   API key; local acoustic analysis and already-stored evidence continue to work.

## Verification

- Full regression suite: **884 passed, 0 failed** (`pytest -q`, 159 s) after the final code changes.
- New production-equivalent regressions: `tests/test_v221_live_recovery.py` covers 900/1,395/2,295
  scopes, general-history reuse, MBID discovery and cache reuse, MEDIUM acceptance versus text-only
  and terms-gated rejection, conflict diagnostics, bounded advancement with budget exhaustion,
  research-only execution and provider reporting.

## Device upgrade — existing `/root` checkout

The existing checkout, `.venv` and installed `ffmpeg` are reused. Do not recreate the environment or
install another copy.

```bash
cd /root/Music-Organiser-Google-Drive-.
git fetch origin
git checkout release/v2.2.1
git pull --ff-only origin release/v2.2.1

source .venv/bin/activate
python -m musicvault --version          # must print 2.2.1
python -m musicvault status             # schema 4, counts preserved
```

No schema migration is required from 2.2.0. If a migration preview is wanted, it is read-only:

```bash
python -m musicvault migrate --preview
```

## Bounded live research (research-only)

Global dry-run may remain enabled. This writes candidate evidence only; it does not apply keys,
write the Sheet or move files.

```bash
python -m musicvault key-recovery --scope all --limit 25 --research --execute-research
```

Run it again for the next bounded batch; completed work is skipped and unfinished retryable work
remains eligible.

## Read-only acceptance

```bash
cd /root/Music-Organiser-Google-Drive-.
source .venv/bin/activate

python -m musicvault key-recovery --scope all --export-json key_recovery_221.json
python -m musicvault progress --once
python -m musicvault reliability
python -m musicvault providers
python -m musicvault acoustic-audit --export-json acoustic_audit_221.json
python -m musicvault library-audit --scope all \
  --export-json library_audit_221.json \
  --export-summary audit_summary_221.json
```

Expected: `scope=all` reports 2,295 tracks with 900 source / 1,395 Vault (0 overlap for the
production layout); conflict entries name the competing values and sources; no accepted key,
manual lock, acoustic row or migration history is removed. GetSongBPM may remain unconfigured.
