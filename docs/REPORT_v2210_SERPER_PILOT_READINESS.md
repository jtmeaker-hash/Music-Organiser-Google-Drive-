# MusicVault v2.2.10 — Serper Stage B Refinement & Pilot Readiness Report

Date: **2026-12-15** · Production status: **HOLD** · No paid calls, no production writes, no Google Sheet/Drive writes, no moves, no AI/acoustic scans.

## 1. Executive handoff

| Stage / item | Status | Notes |
|---|---|---|
| Base pin & ancestry verification | **PASS** | Verified remote `origin/candidate/v2210-rc3-serper-integration` = `947e45adfa7e262cf33640e069d333157d839544`; ancestors Sheet authority `26ee0abb00840a7e59559d407359004065806557` and RC3 `65688ce3fb0323082fbabb156af7752150c098e5`. |
| Isolated branch/worktree/venv | **PASS** | New branch `candidate/v2210-serper-pilot-readiness` in a separate worktree + venv; owner checkout, `/root/mv_serper_integration`, production DB, `.env`, token, `main`, existing refs untouched. |
| Source-permission matrix | **PASS (research) / HOLD (clearance)** | [SOURCE_PERMISSIONS_MATRIX_v2210.md](SOURCE_PERMISSIONS_MATRIX_v2210.md). No source cleared for persistent use; `SERPER_TERMS_CLEARED` remains `False`. |
| Fail-closed retention & terms gate | **PASS (offline)** | No raw response/snippet cached, logged, checkpointed or exported while terms false; restricted cache not reused/deleted; transient evaluation only; minimize to minimal facts/provenance. |
| Hold-reason taxonomy & counters | **PASS (offline)** | `provider_terms_not_cleared` replaces metadata-conflict mislabel; separate counters and hold taxonomy. |
| Edition / shared-origin safety | **PASS (offline)** | BeatStats≡Beatport and TuneBat≡SongData≡Spotify upstream origin groups; wrong remix/extended/radio-edit/mixed-cut/short-cut rejected; conflicting key held while BPM kept separate. |
| Transport / credit / export repairs | **PASS (offline)** | Default `--batch-size 1`; 403 batch offline fixture: one attempt, no retry, stop, 0 credits, no cache; durable cumulative budget; export real paths/readback/partial/failure/no-CSV reason. |
| Stage D selection tool | **PASS (tool, offline)** | Deterministic read-only `serper-pilot-select`; actual owner 25 IDs **NOT RUN** because owner DB/root is inaccessible here (no invented IDs; exact owner commands below). |
| Offline focused + full suite | **PASS** | See section 3 for exact counts, skips and warnings. No test weakened. |
| Real owner cache replay (`--replay-cache`) | **NOT RUN** | Retention is not permitted while `SERPER_TERMS_CLEARED=False`; synthetic offline fixtures used instead. Cache replay is blocked with explicit stop reason. |
| Independent reference review | **NOT RUN / not independently confirmed** | Only the brief's observed TuneBat data was available; no independent primary/secondary confirmation was possible without live access/permission. Do not treat owner reference values as proven accuracy. |
| Stage D summary claim | **BLOCKED / NOT RUN** | No paid pilot, no bulk scan; awaiting permissions, retention/replay decision, budget approval and baseline limitations adjudication. |

Package version `2.2.8.1` / schema 4 preserved (candidate v2.2.10 label only; no new deps/schema).

## 2. Exact branch and base

- Base: `origin/candidate/v2210-rc3-serper-integration` = `947e45adfa7e262cf33640e069d333157d839544`
- New isolated branch: `candidate/v2210-serper-pilot-readiness` (published after offline pass; remote SHA is recorded in the handoff message and verified with `git ls-remote`).
- Worktree used for this work: separate `worktrees/v2210-pilot` + `.venv`; no changes to other worktrees/refs.

## 3. Verification counts

- Baseline focused tests on base before edits: `tests/test_v2210_serper_metadata.py` + `tests/test_v2210_rc3_serper_integration.py` → **27 passed in 2.44s**.
- Final focused Serper/metadata/readiness tests: **45 passed in 5.02s** (23 metadata + 4 RC3 + 18 new pilot-readiness tests; no skips, no warnings).
- Full integrated suite with ffmpeg available: **1744 passed, 0 failed, 0 skipped, 1 warning in 298.43s** (path included imageio-ffmpeg binary).
- Existing test change: one stale assertion in `test_v2210_serper_metadata.py` updated from `definitive_no_match` to `no_eligible_metadata_in_returned_results` (plus reason-detail assertion). All other existing tests unchanged. No tests skipped or weakened.
- CLI smoke (offline isolated config): `serper-status` rc=0 (redacted, no key), `serper-budget --add-probe` rc=0 (cap 6, manual probes 4, remaining 2), `serper-pilot-select` missing DB rc=1 with snapshot/CLI HOLD instructions and no DB creation.

## 4. What changed (candidate files)

- `musicvault/core/field_contract.py`: added `HOLD_PROVIDER_TERMS = "provider_terms_not_cleared"`; provider not allowed now yields terms hold, not metadata conflict.
- `musicvault/core/licensing.py`: Serper-discovered source families (TuneBat, Beatport, SongBPM, GetSongBPM, BeatStats, SongData, Spotify); per-use permissions (`lookup`, `transient_evaluation`, raw cache, minimal facts/provenance, durable DB, Sheet export); fail-closed per-source assertions; Spotify durable write always blocked; `serper_retention_permitted`; source permissions report. Serper-discovered GetSongBPM does not inherit unrelated direct clearance.
- `musicvault/core/serper_extract.py`: bounded single refinement query (exact title/artist/edition, ISRC/feature credits when available, domain `site:` only if that source is permitted); extra version markers (radio cut/short cut/cut variants); BeatStats/SongData source classes; `minimize_evidence_for_transient` strips snippets/result titles/raw rejected titles.
- `musicvault/core/serper_workflow.py`: fail-closed retention (no cache load/reuse/write, no raw snippets/checkpoints, blocked replay stop reason); durable `SerperBudgetStore` (`~/.config/musicvault/serper_budget.json` or `SERPER_BUDGET_FILE`, default benchmark `owner_pilot`, cap 6, records run deltas + manual probes, corrupt store stops network before calls); cumulative budget clamped per run; counters (`accepted_for_evaluation`, requested/corroborative/newly recovered, `terms_held_fields`, `sheet_plan_eligible_fields`, `durable_new_fields=0`, `sheet_ready_fields`); hold taxonomy; reason `no_eligible_metadata_in_returned_results` with no-absence detail; isolated export subfolder `serper_metadata_recovery/<run_id>`, readback verification, latest-export pointer, partial/failure status; normal research refuses persistent candidates unless retention permitted.
- `musicvault/core/serper_pilot.py` (new): deterministic read-only Stage D selection (unresolved/held tracks across source+Vault, genre diversity, edition/remix class, previous failures, dedupe by identity, deterministic SHA-256 order, explicit exclusions, query guard, shortfall reporting, optional separate legacy regression, IDs file refuses overwrite, JSON/CSV report).
- `musicvault/cli/serper.py`: fixed export display to use real `json_path`/`csv_path`/`manifest_updated` and verified fields; prints resolved directory/source, CSV no-row reason, manifest status, failures, partial vs success; cumulative budget/source permission/hold taxonomy summaries; new `run_serper_budget`, `run_serper_pilot_select`, `serper_research_exit_code` (export failure 2; auth/credit/budget stops 1; dry-run 0).
- `musicvault/__main__.py`: default `serper-research --batch-size 1`, `--benchmark`; new `serper-budget` and `serper-pilot-select` parsers/dispatch; pilot-select missing-DB HOLD path; read-only DB use; exit code helper wired.
- `musicvault/config.py`, `.env.example`: `SERPER_BATCH_SIZE` default 1; new `SERPER_CUMULATIVE_CAP=6`, `SERPER_BUDGET_BENCHMARK=owner_pilot`, `SERPER_BUDGET_FILE`, `SERPER_CLEARED_SOURCES`; default saved batch size 1.
- `musicvault/providers/base.py`, `musicvault/providers/serper.py`, `musicvault/core/catalogue_authority.py`: canonical family mappings and origin groups; `DEFAULT_BATCH_SIZE=1`.
- `tests/test_v2210_serper_pilot_readiness.py` (new): offline regression for terms gate/minimization/restricted cache, requested vs corroborative counters, shared origins, per-source assertion, no confidence elevation, single/batch request shapes/headers/auth stop/403 batch fixture, cumulative budget across run IDs and fresh export dirs + manual probes + unreadable store, refinement cap/query, wrong editions, key conflict separate from BPM, export path/readback/zero-row/partial/failure, normal research gate/missing key, Stage D deterministic selection/CLI/missing DB, status redaction/no network.
- `tests/conftest.py`: added new Serper env vars to isolation cleanup.
- Docs: this report + source permissions matrix.

## 5. Observed baseline findings matrix (from brief; not re-run live here)

| Track / reference | Prior observed result (brief) | Candidate handling / current finding |
|---|---|---|
| Saving Light — Hixxy Remix (benchmark ID withheld from repo) | TuneBat exact remix snippet 170 BPM, E minor/9A, medium, one origin; both fields accepted for evaluation, both terms-held; requested BPM+key. | Reproduced with synthetic fixtures: 2 accepted-for-evaluation, 2 terms-held (`provider_terms_not_cleared`), 0 Sheet-eligible, 0 durable. No raw snippet persistence. |
| Act of Rage — Living Fast (benchmark ID withheld from repo) | Query requested KEY only; snapshot already had BPM 158; TuneBat supplied 158 BPM + 11A key; both accepted for evaluation; BPM is corroborative, not new recovery; key terms-held. | Requested/corroborative split implemented; synthetic test asserts 3 requested accepted (Saving Light bpm+key, Living Fast key), 1 corroborative (Living Fast BPM), 3 newly recovered candidates, 4 terms-held total, 0 conflicts, 0 Sheet-ready. |
| Coone — DUM (benchmark ID withheld from repo) | YouTube exact title/artist context incl. Nasty; no eligible BPM/key evidence; terminal `completed_no_match`. Public pages show Extended Mix 155/1A (BeatStats/Beatport same origin) vs Coone & Nasty 155/3B (SongData) — edition/analysis conflict risk. | Reason now `no_eligible_metadata_in_returned_results` with explicit detail that absence in source catalogue is not implied. Wrong editions (extended/radio edit/mixed cut/remix/short cut) rejected in regression. Conflicting keys produce key conflict, BPM may remain eligible/evaluated separately; owners' reference 155/1A never used as input. |
| Aggregate baseline | 3 queries, 3 reported credits, 0 estimated/uncertain, 3 terminal, 4 accepted fields (4/6 reference fields), 0 sheet-plan eligible, 0 durable new; terms hold mislabelled `unresolved_metadata_conflict` despite 0 resolver conflicts. | Counter fix: 4 accepted-for-evaluation; 4 terms-held including corroborative BPM; 0 Sheet-eligible; 0 durable; 0 metadata conflicts for pure permission holds. |

Owner reference values (170/9A, 158/11A, 155/1A) remain comparison-only; not used as query, extraction or resolver inputs.

## 6. Credits and durable cumulative budget

- Confirmed prior spend from brief: successful retry 3 reported credits + owner direct diagnostic 1 reported credit = **4 confirmed**; failed batch 403 recorded 0. Initial benchmark total 6 leaves **at most 2 confirmed credits**. Account balance is not exposed by the Serper API; no balance was invented or checked by billable request.
- This workstream made **0 live network calls and spent 0 credits**.
- New durable store defaults to `~/.config/musicvault/serper_budget.json`, benchmark `owner_pilot`, cumulative cap `SERPER_CUMULATIVE_CAP=6`. It persists across run IDs and fresh export directories; a corrupt/unreadable store stops live network before calls (`budget_store_unreadable`). Manual probes are reconciled explicitly, not silently inherited.
- Owner reconciliation command (offline, zero network; run on the owner device):
  ```bash
  MUSICVAULT_CONFIG_DIR="$HOME/.config/musicvault" python -m musicvault serper-budget \
    --add-probe "successful_retry:3" \
    --add-probe "owner_direct_diagnostic:1" \
    --add-probe "failed_batch_403:0"
  ```
  Expected: `cap=6 committed=4 remaining=2`. **Do not spend the remaining 2 credits** without explicit owner approval, documented permissions and retention/replay readiness.
- Pilot design (not executed): single-query transport (`--batch-size 1`), first pass up to 25 credits, at most one bounded refinement per track, hard cumulative cap **50** including retries/estimated/uncertain billing — set via `serper-budget --cap 50` only after explicit budget approval. Terms gate still blocks persistent writes/Sheet export until cleared.

## 7. Source permissions and blockers

See [SOURCE_PERMISSIONS_MATRIX_v2210.md](SOURCE_PERMISSIONS_MATRIX_v2210.md). Summary of blockers:

1. **No documented permission** for any Serper-discovered source for raw caching, provenance storage, durable DB write or Sheet export. Serper ToS (updated 2024-05-29) does not waive third-party rights; TuneBat ToS (2023-03-14) prohibits scraping/copying/storing Collective Content and attributes BPM/key to Spotify estimation; Spotify Developer Policy prohibits scraping/storing beyond temporary performance cache; Beatport Terms (2026-09-28) restrict data mining/reproduction; BeatStats terms returned HTTP 403; SongData terms unavailable.
2. **Retention/replay not permitted**: raw restricted snippets must not be stored/logged/exported; real cache replay is **NOT RUN** and blocked by the candidate. Existing restricted artifacts are preserved pending an owner retention/remediation decision.
3. **Independent reference review not confirmed**: only prior TuneBat snippets available; no independent source confirmation or accuracy proof.
4. **Owner DB inaccessible in this environment**: Stage D actual ID selection **NOT RUN**; validated read-only tool + exact commands provided. No owner IDs, raw snippets, keys, private DB or real cache committed to the repo.
5. **Terms clearance and owner approval** are required before any per-source clearance (`SERPER_CLEARED_SOURCES`) or `SERPER_TERMS_CLEARED=True`; never relabel web evidence as manual; confidence never bypasses the gate.

## 8. Stage D — deterministic 25-ID preparation (do not execute paid pilot)

Implementation: `serper-pilot-select` (read-only SQLite, zero network/credits). It selects from unresolved/held tracks across `source` and `vault`, across multiple genres, standard and remix/edit editions, and previous failures; removes duplicates by canonical identity; excludes benchmark IDs and optional legacy regression IDs; reports actual available scope and shortfall; deterministic SHA-256 ordering; query guard; IDs file refuses overwrite; writes JSON/CSV selection report. Optional legacy track `Bumloco & THRYZE — endless days` is kept out of the BPM/key sample and available only as a separate legacy classification regression; an inherited folder is **not** a verified subgenre.

### Owner Termux block 1 — safe read-only snapshot and selection (no network, no credits)

Replace `<BENCHMARK_A_ID>`, `<BENCHMARK_B_ID>`, `<BENCHMARK_C_ID>`, `<ENDLESS_DAYS_ID>` with exact IDs on the owner device (do not paste IDs into the public repo). Create a fresh snapshot; never copy a live WAL database unsafely and never modify the owner's production DB.

```bash
# Run from the candidate worktree/branch directory on the owner device.
export MV_CFG="$HOME/.config/musicvault"
export SNAP_CFG="$HOME/.config/musicvault_pilot_snapshot"
export WORK_DIR="$HOME/musicvault_work"
mkdir -p "$SNAP_CFG" "$WORK_DIR"

# Locate the owner Stage A snapshot and make a fresh read-only online-backup copy.
SRC_DB="$(ls -1 "$HOME"/mv_serper_integration/stage-a.*/musicvault.db 2>/dev/null | head -n 1)"
test -n "$SRC_DB"
python3 tools/stage_a_snapshot.py backup "$SRC_DB" "$SNAP_CFG/musicvault.db"
python3 tools/stage_a_snapshot.py check "$SNAP_CFG/musicvault.db"

# Offline status & cumulative budget reconciliation (standard config, no network).
MUSICVAULT_CONFIG_DIR="$MV_CFG" python3 -m musicvault serper-status
MUSICVAULT_CONFIG_DIR="$MV_CFG" python3 -m musicvault serper-budget \
  --add-probe "successful_retry:3" \
  --add-probe "owner_direct_diagnostic:1" \
  --add-probe "failed_batch_403:0"

# Read-only deterministic Stage D selection from the safe snapshot (no network/credits).
MUSICVAULT_CONFIG_DIR="$SNAP_CFG" \
MUSICVAULT_DEFAULT_EXPORT_DIR="$HOME/storage/shared/Download/MusicVault/Exports" \
python3 -m musicvault serper-pilot-select \
  --limit 25 --scope all --fields bpm-key \
  --exclude-id "<BENCHMARK_A_ID>" \
  --exclude-id "<BENCHMARK_B_ID>" \
  --exclude-id "<BENCHMARK_C_ID>" \
  --legacy-regression-id "<ENDLESS_DAYS_ID>" \
  --ids-out "$WORK_DIR/stage_d_pilot_ids.txt"
```

This prints the actual available scope/shortfall, selected exact IDs, per-ID role/genre/edition/previous-failure/query guard, optional legacy regression status, export paths, and network/credits used = 0. If the snapshot DB is missing, the command stops with HOLD and snapshot instructions; it never creates or invents IDs.

### Owner Termux block 2 — copy verified sanitized reports to Downloads (no overwrite, no network)

Use after a read-only run exports reports. It reads the latest-export pointer and copies only verified JSON/CSV files, skipping existing filenames instead of overwriting; no manual repeated paths and no network.

```bash
python3 - <<'PY'
import json, pathlib, shutil
ptr_path = pathlib.Path.home() / ".config/musicvault/serper_latest_export.json"
if not ptr_path.is_file():
    raise SystemExit("No latest export pointer at " + str(ptr_path))
ptr = json.loads(ptr_path.read_text(encoding="utf-8"))
dst_dir = pathlib.Path("/sdcard/Download/MusicVault")
dst_dir.mkdir(parents=True, exist_ok=True)
copied = 0
for key in ("json_path", "csv_path"):
    raw = ptr.get(key)
    if not raw:
        continue
    src = pathlib.Path(raw)
    if not src.is_file():
        print("MISSING:", src)
        continue
    dst = dst_dir / src.name
    if dst.exists():
        print("SKIP (exists, not overwritten):", dst)
        continue
    shutil.copyfile(src, dst)
    copied += 1
    print("COPIED:", dst)
print("Done. Files copied:", copied)
PY
```

### Pilot execution (HOLD — do not run yet)

After documented source/use permissions, explicit owner approval, retention/replay decision and budget approval (cap 50 if approved), the intended command is:

```bash
# HOLD — do not execute until all gates are cleared and approved.
# MUSICVAULT_CONFIG_DIR="$MV_CFG" python3 -m musicvault serper-budget --cap 50
# MUSICVAULT_CONFIG_DIR="$MV_CFG" python3 -m musicvault serper-research \
#   --fields bpm-key --ids-file "$HOME/musicvault_work/stage_d_pilot_ids.txt" \
#   --limit 25 --batch-size 1 --max-credits 25 --allow-network --benchmark owner_pilot
```

Pilot reporting must use existing read-only planners only for before/after Sheet-ready and parent-route-ready counts, with new accepted/eligible fields, abstentions/wrong values, exact IDs, evidence/source diversity, cost per newly recovered field, and zero production mutations.

## 9. What remains

- Provider clarifications / documented applicable permissions per source and use; owner approval for any per-source or global assertion.
- Owner decision on restricted historical artifacts/cache remediation; validate safe retention/replay or documented alternative.
- Owner-side run of Stage D selection on the authorized Stage A snapshot to obtain the actual 25 exact IDs and available-scope report (tool ready; not run here).
- Independent reference review of the two successful tracks (not independently confirmed here).
- After gates: bounded single-query pilot under cumulative cap 50 if explicitly approved; before/after planner comparison; no bulk scan, no Sheet/Drive writes, no production promotion.
- **Production HOLD** remains in effect.
