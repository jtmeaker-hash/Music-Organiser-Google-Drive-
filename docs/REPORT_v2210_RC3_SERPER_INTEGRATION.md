# MusicVault v2.2.10 — Serper Live Validation and RC3 Integration

Status: **offline integration candidate — HOLD; live gate NOT RUN; 0 Serper credits spent.**
Date: 2026-12-15
Branch: `candidate/v2210-rc3-serper-integration` (candidate commit on the branch; exact tip SHA is
reported in the owner handoff)
Base: `candidate/v229-sheet-authority-repair` at `26ee0abb00840a7e59559d407359004065806557`
Serper source: `freebuff/v2210-serper` at `59d0edfb127c9f6fb047bdff5d9fe53a6c24f315`
Package version: `2.2.8.1` (unchanged) · Schema: `4` (unchanged) · Production gate: **HOLD**

## 1. Verified refs and ancestry

| Ref | Verified SHA | Result |
|---|---|---|
| `origin/release/v2.2.9-rc2` | `7afa690864137fa4c002fb3fea0a6c6cb42cbb7c` | Matches brief; ancestor of RC3 |
| `origin/release/v2.2.9-rc3` | `65688ce3fb0323082fbabb156af7752150c098e5` | Matches brief |
| `origin/candidate/v229-sheet-authority-repair` | `26ee0abb00840a7e59559d407359004065806557` | Matches brief; contains RC3 and Sheet repair |
| `origin/app/local-v0.3.0-move-review-candidate` | `f343ca60d438c79eb285c1c809f59cdec2a5c0bb` | Matches brief; ancestor of Sheet candidate |
| `origin/routing/v229-rc3-owner-taxonomy` | `16b86944bce0a4d432522e0cb79c7fc193e4b00e` | Separate approved sibling; **not merged** |
| `origin/freebuff/v2210-serper` | `59d0edfb127c9f6fb047bdff5d9fe53a6c24f315` | Matches brief |
| `origin/main` | `1c9499000e89a5f502452a2d9f4dcf382be50b4e` | Unchanged |

Ancestry checks passed: RC2 → RC3, RC3 → Sheet authority candidate, RC3 → local v0.3.0, and RC3 → owner-taxonomy sibling. The new branch starts from the Sheet authority candidate because it contains the approved RC3 tree, the Sheet authority repair and the local v0.3.0 move-review work. The owner-taxonomy branch is a separate workstream and was not folded into this engine candidate.

## 2. Integration decisions

- The Serper delta was cherry-picked from `59d0edf`; only `musicvault/__main__.py` conflicted.
- The conflict was resolved by keeping the RC3 read-only command set (`legacy-audit`, `legacy-reconcile-preview`, `audit-reconcile`, `ai-verify`) and adding `serper-research`, and by keeping the RC3 `ai-verify` hard-failure exit code while adding the Serper dispatch branch.
- No parallel authority store was added. Serper evidence still passes through the existing resolver, field contract, manual locks, typed BPM serializer and Sheet planner.
- No schema migration, no new dependency and no production configuration change.
- `SERPER_ENABLED` remains `False` by default. `SERPER_TERMS_CLEARED` remains `False` by default and is never set by tests to force a pass.

## 3. Stage results

| Stage | Result | Evidence |
|---|---|---|
| A — zero-credit preflight | **PARTIAL / OWNER GATE NOT RUN** | Synthetic isolated DB: 3 planned queries, 0 sent, 0 credits, 0 writes; missing-key stop works. Owner exact file IDs and owner DB were not available, so the real three-ID selection proof is not claimed. |
| B — three-track live test | **NOT RUN** | No owner key, no owner exact IDs and no permitted live environment. 0 credits spent. |
| C — isolated RC3 consolidation | **OFFLINE CANDIDATE** | Serper delta integrated; focused and integrated offline tests pass; full suite **1726 passed, 0 failed, 1 warning** in 285.60s with ffmpeg available. Live validation absent, so this is not a release. |
| D — 25-track pilot | **DESIGN ONLY** | No paid calls. Selection and budget proposal below. |

### Stage A synthetic preflight

The isolated preflight used a temporary config, DB and export directory. The three tracks were
synthetic stand-ins for the owner tracks, not owner file IDs:

- `SYNTH_SAVING_LIGHT_HIXXY` — Gareth Emery — Saving Light (Hixxy Remix)
- `SYNTH_LIVING_FAST` — Act of Rage — Living Fast
- `SYNTH_COONE_DUM` — Coone — Dum

Observed output:

- `serper-status`: key MISSING, `SERPER_ENABLED=False`, `SERPER_TERMS_CLEARED=False`, isolated cache/ledger 0 entries, network ZERO.
- `serper-research --fields bpm-key --limit 3 --dry-run`: 3 eligible, 3 planned queries, 0 sent, credits reported/estimated/uncertain = 0/0/0, Sheet/Drive/AI/acoustic writes = 0.
- `--allow-network` with no key: stop reason `missing_serper_api_key`, 0 sent, 0 credits, all three tracks `not_attempted`.

This proves the zero-credit path and missing-key degradation. It does **not** prove the owner's
exact-ID selection or the owner reference values.

## 4. Tests

Environment: isolated `.venv`, Python 3.12, pytest 9.2.0, `imageio-ffmpeg` binary
`ffmpeg-linux-x86_64-v9.0.2` (capability probe passed). Local app test dependencies were installed
from the existing `musicvault/local_app/requirements-local-app.txt`; no project dependency changed.

- Serper focused suite: **23 passed**.
- New RC3+Serper integration suite: **3 passed** (terms gate, typed BPM/key, manual lock, disabled feature).
- Sheet authority repair: **8 passed**.
- Local app v0.3.0 move review: **8 passed**.
- Acoustic/ffmpeg module: **8 passed** with the ffmpeg binary available.
- Full integrated suite: **1726 passed, 0 failed, 1 warning in 285.60s** (`pytest -q --tb=short`,
  all 125 test modules, ffmpeg 9.0.2 available). The one warning is the existing FastAPI/Starlette
  `httpx` deprecation warning. No test was skipped or weakened.

## 5. Live evidence and limitations

- **No live Serper result exists.** No live query, no live Sheet/Drive write, no AI call and no
  acoustic scan was made.
- The owner's exact file IDs for Saving Light (Hixxy Remix), Living Fast and Coone — Dum were not
  available in this environment. The earlier report's third fixture (150/4A, Da Tweekaz — Escape)
  is not treated as Coone — Dum and was not used to change expectations.
- The owner reference values remain the owner's expected values, not independent truth:
  Saving Light 170/9A, Living Fast 158/11A, Coone — Dum 155/1A.
- A clean three-track sample would not prove general accuracy. The 25-track pilot remains a
  separate owner checkpoint.
- The integration branch is an offline candidate. Production execution remains HOLD.

## 6. Stage D — proposed 25-track pilot

- Select 25 exact IDs from unresolved/held recordings, with a mix of Source and Vault, hard-dance
  genres, remixes/edits, previous catalogue failures and independently checkable cases.
- Keep the three benchmark tracks separate from the 25-track sample.
- Budget: at most **50 cumulative credits** (two per track, including retries/refinements). Stop at
  the cap. Reuse cache; do not pay twice for the same normalized query.
- Report: baseline missing/usable fields, newly usable BPM/key, wrong accepted values, abstentions,
  source diversity, credits per newly usable field, before/after Sheet-ready counts and
  parent-route-ready counts from the existing read-only planners.
- No automatic bulk scan, no live writes and no release promotion.

## 7. Owner commands

Run in an isolated Termux checkout. Do not paste the API key into chat or logs.

```sh
# Stage A: replace the synthetic IDs with the three verified owner IDs.
musicvault serper-status
musicvault serper-research --fields bpm-key --limit 3 --dry-run \
  --file-id <SAVING_LIGHT_ID> --file-id <LIVING_FAST_ID> --file-id <COONE_DUM_ID> \
  --export-dir ~/musicvault_exports

# Stage B: only after Stage A passes and the owner approves the six-credit budget.
musicvault serper-research --fields bpm-key --limit 3 --allow-network --max-credits 6 \
  --file-id <SAVING_LIGHT_ID> --file-id <LIVING_FAST_ID> --file-id <COONE_DUM_ID> \
  --resume stage_b_2026_serper --export-dir ~/musicvault_exports

# Replay without network or credits.
musicvault serper-research --fields bpm-key --limit 3 --replay-cache \
  --file-id <SAVING_LIGHT_ID> --file-id <LIVING_FAST_ID> --file-id <COONE_DUM_ID> \
  --export-dir ~/musicvault_exports
```

Stage B gate: all three exact identities; zero accepted wrong-recording or unresolved-conflict
values; at least 2/3 correct BPM and 2/3 correct key; every accepted discrepancy adjudicated. Any
confirmed wrong accepted field is a HOLD. Missing live evidence is NOT RUN, not a pass.

## 8. Rollback

- Runtime: set `SERPER_ENABLED=False` and `SERPER_TERMS_CLEARED=False`. Normal research stops using
  Serper; no migration exists.
- Code: return to `release/v2.2.9-rc3` (`65688ce3fb0323082fbabb156af7752150c098e5`) or the Sheet
  authority candidate (`26ee0abb00840a7e59559d407359004065806557`). The integration branch is
  isolated and has no production writes.
- Cache, ledger, checkpoints and exports are local files; delete only after review if desired.
