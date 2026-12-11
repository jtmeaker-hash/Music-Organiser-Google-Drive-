# MusicVault v2.2.9 Candidate — OpenRouter AI Key Recovery Report

**Date:** 2026-12-11  
**Candidate branch:** `freebuff/v229-ai-key-recovery`  
**Verified stable base:** `origin/release/v2.2.8.1` (`5b3f10f631d4d7c42e17c70fc23b158fc2705f27`)  
**Package version retained:** `2.2.8.1` (final release version deferred until owner-approved integration)  
**Database schema:** `SCHEMA_VERSION = 4` (unchanged; zero schema migration; local AI ledger/cache stored strictly outside SQLite)  
**Queue contracts preserved:** `QUEUE_VERSION = "v2.2.7_sheet_batch_queue"` and `serialization_contract = "v2.2.8_typed_bpm"` untouched  
**Live OpenRouter calls executed by agent:** **ZERO** (auth & smoke inference already owner-proven on `nvidia/nemotron-3.5-super-vl:free`; live metadata accuracy and web retrieval remain unproven until owner runs the supervised bounded pilot)  
**Production mutations executed by agent:** **ZERO** (zero DB writes, zero Sheet writes, zero Drive moves, zero changes to `/root/Music-Organiser-Google-Drive-`, its `.venv`, or `/root/.openrouter_key`)

---

## 1. Branch Ownership, Sibling Dependencies & Integration Touchpoints

Remote verification against `https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-.git` confirmed:
- `origin/release/v2.2.8` (`5bad100`) and `origin/release/v2.2.8.1` (`5b3f10f`) are published, owner-tested, and deployed (`v2.2.8.1` active). Therefore `5b3f10f` is the verified stable base for `freebuff/v229-ai-key-recovery`.
- `origin/reconciliation/v229-legacy` (`55961ed`) is a separate parallel candidate branch sitting on the same `5b3f10f` base and is untouched.
- `release/v2.2.9` is not published and remains untouched.

**Minimal integration surface (zero-collision design):**
- Self-contained new modules:
  - `musicvault/core/openrouter_adapter.py`
  - `musicvault/core/ai_key_evidence.py`
  - `musicvault/core/ai_key_workflow.py`
  - `musicvault/cli/ai_verify.py`
  - `tests/test_v229_ai_key_recovery.py`
- Minimal additive wiring in `musicvault/__main__.py` (`ai-status`, `ai-verify`, opening DB strictly `?mode=ro`) and `musicvault/cli/menu.py` (options **`69`** and **`70`** — deliberately non-colliding with existing `1–65` AND with `66–68` on `reconciliation/v229-legacy`).

---

## 2. Cost, Quota, Privacy & Model Routing Architecture

| Control | Enforced Policy |
|---|---|
| Default state | **Disabled & offline** (`allow_network=False`). Zero network calls on startup or unrelated commands. |
| Model allowlist | Free-only: `nvidia/nemotron-3.5-super-vl:free` (default pinned), `meta-llama/llama-3.3-70b-instruct:free`, `qwen/qwen3-next-80b-a3b-instruct:free`, `google/gemma-3-27b-it:free`, plus `openrouter/free` (smoke router only). Paid models and positive pricing raise `PaidModelBlockedError`. |
| Paid fallback / paid web search | **Unconditionally blocked** (even on HTTP 429). Any response reporting `cost > 0` stops the run immediately; missing cost is flagged `cost_unknown=true`. |
| Quota & pacing | Queries `GET /api/v1/key` before online runs, reserves budget pre-send (`max_requests <= 25` incl. retries, `10/min`, `workers=1`), counts failed/429/timeout attempts, honors `Retry-After` with bounded retry, stops immediately on `401`/`403`, and holds `unknown_timeout` outcomes in checkpoint without blind resubmission. |
| Credentials & privacy | Prefers `OPENROUTER_API_KEY` env var; optional secret-file fallback validates regular file, non-symlink, `0600`/`0400` permissions. Never prints/logs/exports raw key. Outbound payload uses opaque `corr_<hash>` IDs and refuses dispatch (`PrivacyLeakageError`) if any Drive ID, local path, Sheet URL, or secret appears. |
| Storage & locking | Local cache (`ai_cache.json`), attempt ledger (`ai_request_ledger.jsonl`), and checkpoints (`checkpoint_<run_id>.json`) live under `/sdcard/Download/MusicVault/Exports/ai_key_recovery_ledger/` — completely outside SQLite so no DB write lock is ever held across network calls. |
| Data policy notice | Explicitly disclosed in `ai-status` and manifests: third-party free-tier providers may retain prompts/outputs under provider policies; MusicVault makes no claim of zero data retention. |

---

## 3. Retrieval-First Contract & Supported vs Blocked Capabilities

- **Mode A (`evidence_review` — implemented & default):** AI reviews already-retrieved permitted cached evidence (post-licensing, post-disabled-provider, post-stale filter). Explicitly tagged `independent_corroboration = false`; AI agreement over existing sources adds zero independent corroboration.
- **Mode B (`independent_discovery` — allowlisted adapter contract implemented; zero-cost web retrieval blocked by default):** Enforces strict HTTPS + SSRF/private-IP + domain allowlist (`musicbrainz.org`, `acousticbrainz.org`, `api.getsongbpm.com`, `api.getsong.co`) and blocks scraping/paywalled domains (`beatport.com`, `tunebat.com`, `spotify.com`, `soundcloud.com`). Because OpenRouter paid web-search tools are disabled by default and no zero-cost external key web scraper is permitted, invoking Mode B without a configured free catalogue adapter explicitly labels `independent_discovery_status = "blocked_no_free_retrieval_route"` and never fabricates citations or web access.
- **Deterministic local validation (`validate_ai_proposal`):** Rejects hallucinated `evidence_id`s, unverifiable URLs cited as proof, prompt injections, wrong mix/remix/version matches, ISRC conflicts, disabled/uncleared providers, artist-derived genre guesses as recording proof, non-integer BPMs, manual lock violations, and populated-value overwrites. Normalizes Camelot `1A..12A`/`1B..12B` deterministically and never equates relative, parallel, or adjacent keys. AI self-confidence is recorded strictly as diagnostic telemetry (`ai_verified_durable = false`, `auto_write_authorized = false`).

---

## 4. Frozen 25-Track Pilot Manifest & Offline Baseline Preview

Built read-only against the frozen production SQLite snapshot (zero live OpenRouter requests, zero DB writes). Redacted manifests saved to:
- `docs/ai_key_recovery_pilot_25_manifest_redacted.json`
- `docs/ai_key_recovery_baseline_25_metrics_redacted.json`

| Split / Stratum | Count | Notes |
|---|---:|---|
| `diagnostic_development` (4 named cases) | **4** | `Coone - Dum` (`corr_1f7f9bdf75fc`), `Act of Rage - Living Fast` (`corr_82f25b966ead`), `Saving Light - Hixxy Remix` (`corr_9daca6e9ec3f`), `Da Tweekaz - Escape` (`corr_8dc283a9dc07`) — reference labels NEVER injected into prompts/inputs |
| `blind_held_out`: `conflicting_key` | **4** | Embedded vs acoustic key disagreements |
| `blind_held_out`: `missing_key_source` / `missing_key_vault` | **3 / 3** | Source + Vault missing-key coverage |
| `blind_held_out`: `remix_or_edit` | **3** | Version/remix identity traps |
| `blind_held_out`: `populated_key_control` | **3** | Known populated controls |
| `blind_held_out`: `varied_genre` | **3** | Non-Hardstyle genre controls |
| `blind_held_out`: `unresolved_identity` | **2** | Held automatically by selector (`unresolved_or_stale_identity`) |
| **Total frozen pilot** | **25** | Offline preview selected **23** eligible (`13` missing key, `10` conflict/control), held **2** unresolved; estimated live calls = **23** (`<= 25` pilot cap), actual cost = **$0.000000** |

**Pilot release gate status:** **`ADVISORY`** (live metadata accuracy and web retrieval are unproven until the owner runs a bounded 2–3 track smoke test and then the remaining frozen pilot tracks within free daily quota). Even a 25/25 pilot never authorizes autonomous writeback.

---

## 5. Verification, Regression Suite & Isolation Proof

- **New offline acceptance & security suite (`tests/test_v229_ai_key_recovery.py`):** **`10 passed, 0 failed, 0 skipped`** (4.88s) — covers redacted credentials & `0600`/symlink refusal, free-only model & positive-cost blocking, privacy minimization & leakage refusal, 429 `Retry-After` / timeout unknown outcome / 401 stop / oversized response / malformed JSON / exhausted quota, SSRF & prompt-injection guards, hallucinated evidence IDs & unverifiable URLs, wrong remix & ISRC conflict rejection, Camelot enharmonics & relative-key conflict, manual locks, disabled providers, Mode A vs Mode B separation, cache reuse & model-change invalidation, crash/resume unknown-outcome hold, secondary BPM/genre validation, membership conflict hold, 25-track pilot metrics, real CLI `main()`, and Termux `<=76`-char menu options `69–70`.
- **Full isolated regression suite (113 files, 4 strictly disjoint shards, `OPENROUTER_API_KEY` unset):**
  - Shard 1/4 (29 files): `468 passed` (`418.60s`)
  - Shard 2/4 (28 files): `421 passed` (`646.87s`)
  - Shard 3/4 (28 files): `357 passed` (`281.67s`)
  - Shard 4/4 (28 files): `325 passed` (`270.45s`)
  - **TOTAL:** **`1,571 passed, 0 failed, 0 skipped, 0 xfailed, 0 errors`** (`1,561` preserved baseline + `10` new; **0** existing test assertions modified or weakened).
- **CLI smoke (`/tmp`, `OPENROUTER_API_KEY` unset):** `musicvault --version` (`2.2.8.1`), `musicvault ai-status`, and `musicvault ai-verify --help` exited `0` with zero network calls.
- **Production non-mutation:** `/root/Music-Organiser-Google-Drive-`, its `.venv`, `/root/.config/musicvault/musicvault.db`, `.env`, `token.json`, and `/root/.openrouter_key` verified completely untouched.

---

## 6. Owner Safe Testing & Supervised Pilot Instructions (Termux / Debian PRoot)

Use a separate checkout (do not alter your active checkout during concurrent testing):

```bash
# 1. Inspect candidate branch in an isolated checkout
git clone --no-hardlinks ~/Music-Organiser-Google-Drive- ~/mv229-ai-test
cd ~/mv229-ai-test
git fetch origin freebuff/v229-ai-key-recovery
git checkout --detach FETCH_HEAD

# 2. Verify redacted key setup (never paste raw key into logs or Git)
chmod 600 ~/.openrouter_key
export OPENROUTER_API_KEY="$(cat ~/.openrouter_key)"

# 3. Check redacted status & optional live quota (zero inference calls)
musicvault ai-status --check-quota

# 4. Run offline preview first (0 network calls, 0 writes)
musicvault ai-verify --field key --limit 3 --scope all

# 5. Supervised 3-track free-only live smoke (explicit opt-in, read-only export)
musicvault ai-verify --field key --limit 3 --scope all --allow-network --max-requests 5 --resume smoke_01
```

*(Interactive menu: options `69` for AI Status and `70` for AI Verify.)*
