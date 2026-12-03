# MusicVault v2.1.1 — Targeted Completion Check

**Base:** `7885f6c340f025ac5a813c5e8990a4e63510a821` (v2.1.0) on `freebuff/v2080-progress`
**Published base:** `b0bc79a` (v2.0.9). v2.1.0 was never pushed; v2.1.1 is also **not pushed**.
**Schema:** 3 (unchanged). Code-only rollback. **Version:** 2.1.1.
**Verification:** full suite **380 passed, 0 failed, 0 skipped** in 129.59 s with ffmpeg present.
**No production database, Drive file, Sheet cell, audio download or provider request was touched in this cycle.** All tests use temporary fixture databases and fake Drive/provider objects.

This was a completion check, not a rebuild. The v2.1.0 engine and all prior evidence are retained.
Changes are additive and target the gaps found by auditing the truncated brief against the code.

---

## Requirement status

### 1. HDRR recording matching and taxonomy — **newly fixed and tested**
Already present: artist-catalogue-first lookup, normalized artist/title, aliases/Unicode, collaboration
and remixer splitting, edition compatibility (`versions_compatible`), fuzzy matching only at high
similarity, negative cache, cache/live counters, artist-only vs track-level genre provenance.

Newly fixed:
- `isrc` is no longer accepted and ignored. Equal ISRCs are exact recording evidence; a conflicting
  ISRC or incompatible edition is rejected before a candidate is created and counted in `lookup_detail`.
- Lookup outcomes now distinguish `track_exact_hit`, `track_fuzzy_hit`, `track_rejected_edition`,
  `artist_only_no_track_match`, `negative_cache_hit`, `empty`, `skipped_missing_identity`, `unknown`
  and provider error states. Provenance is `cache`, `live`, `mixed` or `unknown`.
- HDRR publishes no duration; it is reported as `duration_evidence=provider_not_published` and is not
  invented. Duration remains supporting evidence for providers that publish it.
- Artist-profile genre remains `artist_derived` LOW review evidence. It never independently authorizes
  genre, subgenre, a write or a route. Only an exact recording-level HDRR catalogue genre is
  `recording_specific`.
- Taxonomy correction: HDRR `Classic Hardstyle` / `Early Hardstyle` no longer map to `Reverse Bass`
  (a label the source did not publish). Parent stays Hardstyle, optional subgenre stays unresolved.
  `Reverse Bass` is still mapped when HDRR actually publishes it.

Tested: ISRC exact/mismatch, rejected edition, classic/early mapping, House/Progressive House,
Happy Hardcore/UK Hardcore, Hardstyle/Euphoric, Hardstyle/Rawstyle, incompatible pairs, Dance/Club
umbrella upgrade only on unanimous recording evidence.

### 2. Actual field recovery — **already implemented; now demonstrated**
The existing v2.0.5 offline `replay-research` path is the recovery mechanism, not just an action label:
it re-resolves stored candidates and local caches, preserves attempts, checkpoints by run/file, and
can apply transactionally only after a verified backup. v2.0.2 `recover-research` handles terminal
tracks stranded by demonstrable transient/cooldown/budget provider failures, with cooldowns and
backup gates.

New test: a terminal `partial` track with no candidates recovers `genre=Hardstyle` from the local HDRR
catalogue via `replay-research --apply`, with `network_requests=0` and preserved candidates. A second
test proves an exhausted track with no new evidence stays `held_review` and is not selected.

Existing tests cover `no_match` with eligible acoustic work, interruption/resume, and no blanket reset.
No mechanism was added that resets completed attempts or repeats unchanged negative evidence.

### 3. Acoustic validity — **retained and verified**
The canonical rule is unchanged: current evidence requires `completed` + matching file
`content_version` + exact `ACOUSTIC_ANALYZER_VERSION` (2.0.7). Planner, audit, scan plan, executor
promotion and `sheets_sync` write gate share `musicvault/core/acoustic_evidence.py`. A current-version
LOW/decode failure is held, not retried. Older good evidence is retained as historical but not
write-eligible. A missing genre alone never schedules audio. Byte caps, exact IDs, interruption and
resume remain covered by existing tests and the v2.1.0 fixture test.

Key accuracy remains **unproven**: previous user-reference pilot was 5/16 keys and 16/16 BPM. No
algorithm tuning was done against that tiny set. The bounded benchmark plan is in
`docs/BENCHMARK_KEY_BPM.md`; it uses a disposable DB snapshot (`--dry-run`) and an explicit 160 MiB
cap for 16 references.

### 4. Exact-ID diagnostics and execution — **newly fixed**
`diagnose` remains strictly read-only, zero network, zero DB mutation, exact IDs only. It now also
exports:
- `candidate_evidence`: provider/source family, title, artists, duration, ISRC, BPM/key/genre,
  verification, `identity_accepted`, `rejected_reason`, match confidence, genre evidence kind,
  content version, edition tokens, remixer, remix/collaboration flags, lookup result/provenance/detail,
  ISRC match and URL;
- `candidate_rejected`: compact rejected-candidate reasons;
- `provider_audit`: persisted per-provider status, lookup result/provenance/detail, HTTP status,
  matches, cache/request flags, actual calls/cache hits/skips, retry state and query identity;
- `hold_reason` (same value as `verdict_reason`).

`validate` now has the missing bounded exact-ID executor:
`--file-id <ID>` (repeatable) and `--ids-file <path>`. The allowlist is strict: only those IDs are
planned and executed; unknown IDs are reported; a run with no known ID exits before any stage; scope
never expands. `--dry-run` remains 0 network / 0 writes. JSON adds `selection` and an `aggregate`
block (per-stage attempted/bytes, provider calls/cache hits, provider outcomes, deferrals), and every
validation record carries the compact persisted `provider_audit`. Existing CSV columns are preserved;
new provider-audit count columns are additive.

Verified flags (from actual `--help`):
`validate [--scope] [--limit] [--dry-run] [--max-mib] [--max-file-mib] [--resume] [--verbose] [--quiet] [--file-id ...] [--ids-file PATH] [--export-json] [--export-csv]`
`diagnose [--file-id ...] [--ids-file PATH] [--name ...] [--export-json] [--export-csv] [--verbose] [--quiet]`
`move-plan [--max-items] [--allow-folder-id ...] [--export-json] [--verbose]`
`analyze-acoustic [--scope] [--folder-id] [--file-id ...] [--limit] [--max-mib] [--max-file-mib] [--force] [--reanalyze-outdated] [--no-hydrate-headers] [--header-cap-kib] [--dry-run] [--plan-only] [--verbose] [--export-json] [--export-csv]`

### 5. Parent-route policy — **newly integrated, still read-only**
`validate` still reports `parent_route_eligible`, `parent_route_reason` and
`parent_route_subgenre_review` separately from `verified`. `move-plan` now emits
`parent_route_preview`:
- `mode=read_only_parent_only`, `move_authorized=false`, `executable=false`;
- each proposal is `route_kind=parent_only`, `fully_verified=false`,
  `subgenre_review_outstanding` true/false, `identity_verification`, parent genre/confidence and
  destination status;
- destinations are existing Vault folders only; missing, ambiguous, source-equal, allowlist,
  unexpected-parent, quarantine, stale-content and disputed-parent cases remain holds;
- no destination is invented, no folder is created, no move is authorized or executed.

Executable `items` still require the existing stronger corroboration and identity gates; the preview
does not bypass them. A single-source MEDIUM parent can be visible as a parent-only proposal while
remaining non-executable (`provisional_requires_track_review`).

### 6. Config and reconciliation — **unchanged**
SonoVault disabled-over-fallback precedence, cache usability versus fresh calls, provider terms gate,
MusicBrainz spacing, auth/rate/quota/request-error handling are unchanged. No provider was enabled by
this patch. The 905/1390 → 902/1393 inventory shift and quarantine-count change remain **unresolved**
without stable-ID history from the production database; no production DB was available here, so no
cause is claimed.

### 7. Acceptance — **complete for this patch**
- Full suite: **380 passed, 0 failed, 0 skipped** (129.59 s, ffmpeg present).
- New file: `tests/test_v211_completion.py` — 15 tests across requirements 1, 2, 4 and 5.
- Existing v2.1.0 tests remain green; no test was skipped, weakened or removed.
- No production DB/Drive/Sheets/audio/credentials/provider/full-scan/hydration touched.
- No blanket reset. Schema stays 3. Prior evidence and rollback remain.

---

## Termux handover (exact directory and active venv)

Run only **after** the v2.1.1 commit is pushed with separate authorization.

```bash
cd /root/Music-Organiser-Google-Drive-
git status --short --branch                           # must be clean before pulling
git rev-parse HEAD
pgrep -af "musicvault|python.*musicvault" || true     # no concurrent validation/research/move run
. .venv/bin/activate
musicvault --version                                   # expected 2.1.1 only after install below
git fetch origin
git log --oneline -1 origin/freebuff/v2080-progress   # must equal the pushed commit
git pull --ff-only origin freebuff/v2080-progress
git status --short --branch                           # must still be clean
git rev-parse HEAD                                    # record this exact commit
python -m pip install -e .
musicvault --version                                   # must now print 2.1.1
musicvault --help >/dev/null                          # must exit 0
```

Create a new verified backup before any live work:

```bash
musicvault backup --label pre-v211
musicvault preflight --remote --sample-limit 50 --export-json /tmp/mv_preflight_v211.json
musicvault research-status --scope library --export-json /tmp/mv_research_status_v211.json
musicvault acoustic-audit --sample-limit 100 --export-json /tmp/mv_acoustic_audit_v211.json
```

Read-only plan and exact-ID diagnostics for the previous ten smoke records:

```bash
cat > /tmp/mv_smoke_ids.txt <<'EOF'
1G6_bu6QUf4yXEPT-cAxohS61CCCG-w0x
1PfCf0aU2k4uqFFbvjooOBvPNEvUb9DBG
1uvEEC500ZdidFhEwWdLHppUeLj473bTb
1M_d5a7WsCtQ2AvZih5qMfLNuOyFydra3
1DVRVYap8OajLJ060SaxmWqSm41QzqQ3l
1CznZXuuHjzNW4gXDMycGx21L8mCetaJh
1GkIEprocNQBGvt-wsxMSz3qm6Ruhz1VY
1Yr3lHGhD-XP5MbNe78NDt-tVzsS9hKz5
1cKKloV1rBGxILnJVaGloa165KPA4FzlI
1W3KJOkqMlFDxI1S5JoSJMPmmEOgn_p6P
EOF

musicvault diagnose --ids-file /tmp/mv_smoke_ids.txt \
  --export-json /tmp/mv_before_v211.json --export-csv /tmp/mv_before_v211.csv

musicvault validate --ids-file /tmp/mv_smoke_ids.txt --limit 10 --dry-run \
  --export-json /tmp/mv_plan_v211.json --export-csv /tmp/mv_plan_v211.csv
```

Read-only discovery of the reference recordings (exact stored names only; ambiguous names fail):

```bash
musicvault diagnose --name "Coone - Dum.flac" \
  --name "Act of Rage - Living Fast.flac" \
  --name "Saving Light (Hixxy Remix).flac" \
  --export-json /tmp/mv_reference_ids_v211.json
```

If a stored filename differs, inspect the exact name with `diagnose` and use the exact string. Never
substitute a different edition.

Do not proceed to live work if the dry-run selection reports unknown IDs, if any unrelated ID appears,
or if the batch is larger than 10. Do not use `--limit 0`.

Bounded exact-ID recovery pilot (max 10, 32 MiB total, 10 MiB per file):

```bash
musicvault validate --ids-file /tmp/mv_smoke_ids.txt --limit 10 \
  --max-mib 32 --max-file-mib 10 \
  --export-json /tmp/mv_after_v211.json --export-csv /tmp/mv_after_v211.csv

musicvault diagnose --ids-file /tmp/mv_smoke_ids.txt \
  --export-json /tmp/mv_after_diag_v211.json --export-csv /tmp/mv_after_diag_v211.csv
```

Baseline from the previous smoke pilot: 10/10 recordings matched, 10/10 BPM resolved, 6/10 key,
2/10 genre, 0/10 subgenre and 0/10 fully verified. Those numbers are a starting point, not a target
to force. If the dry-run reports `batch.selected=0`, there is no eligible recovery in this ten-ID
scope; stop and explain why rather than widening to another batch.

Before/after comparison (fields, provenance, HDRR outcomes, untouched control):

```bash
python - <<'PY'
import json
before = {r["file_id"]: r for r in json.load(open("/tmp/mv_before_v211.json"))["records"]}
after = {r["file_id"]: r for r in json.load(open("/tmp/mv_after_diag_v211.json"))["records"]}
for fid in sorted(set(before) | set(after)):
    b, a = before.get(fid, {}), after.get(fid, {})
    print(fid)
    for field in ("genre", "subgenre", "bpm", "key"):
        bv = (b.get("fields") or {}).get(field) or {}
        av = (a.get("fields") or {}).get(field) or {}
        print(f"  {field}: {bv.get('value')} -> {av.get('value')} | "
              f"{bv.get('provenance')} -> {av.get('provenance')} | "
              f"action={((a.get('field_actions') or {}).get(field) or {}).get('action')}")
    print(f"  verdict: {b.get('verdict')} -> {a.get('verdict')} | "
          f"hdrr={((a.get('hdrr_lookup') or {}).get('result'))} | "
          f"parent_route={a.get('parent_route_eligible')}")
PY
```

Control check: pick one unrelated exact ID from the same library, run
`musicvault diagnose --file-id <CONTROL_ID> --export-json /tmp/control_before.json`, then again after
the pilot, and compare. The control must be byte-for-byte unchanged in its stored fields/evidence.

Reference recordings for the benchmark (user comparisons, not forced labels):
- Coone — Dum: reference 155 BPM / 1A.
- Act of Rage — Living Fast: reference 158 BPM / 11A (engine previously 12B).
- Saving Light (Hixxy Remix): reference 170 BPM / 9A (engine previously 10B).

Ambiguous editions must not be guessed. Do not treat these references as write labels.

---

## STOP / GO

**GO only if:** commit is pushed and pulled, `musicvault --version` is 2.1.1, a new verified backup
exists, preflight is clean, the dry-run selection is exactly the ten requested IDs with no expansion,
and the user explicitly authorizes live provider/audio work for this pilot.

**STOP if:** any unrelated ID is selected, any unknown ID is silently dropped from the count, a
quarantine/approval/terms gate is bypassed, the acoustic batch exceeds 32 MiB or 10 files, a provider
cooldown/quota is forced, or a move/Sheet write is proposed. A matched recording or a green suite is
not readiness by itself.

**Remaining blockers:**
- v2.1.1 is not pushed. Publication requires separate explicit authorization for this commit.
- Live HDRR/MusicBrainz/AudioMeta/SonoVault causes remain unproven without the authorized pilot.
- Key accuracy is still unproven (5/16 reference keys); the bounded benchmark has not been run.
- Production inventory/quarantine shifts are unresolved without stable-ID history.
- No production pre-live backup has been created here; Termux must create a new verified backup.

## Rollback

Code-only, schema 3 unchanged:
```bash
git checkout 7885f6c340f025ac5a813c5e8990a4e63510a821
. .venv/bin/activate && python -m pip install -e .
```
Restore the pre-v211 verified SQLite backup only if the pilot actually mutated the production DB.
No migration downgrade is required.
