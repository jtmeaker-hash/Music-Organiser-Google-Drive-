# MusicVault v2.2.9 RC3 — Independent Discovery and Operational Recovery

Date: 2026-12-12 | Scope: Release Candidate 3 (`release/v2.2.9-rc3`) | **Release Gate: HOLD**

> [!IMPORTANT]
> **RC3 is a release candidate, NOT a stable release.** Package version remains `2.2.8.1`.
> Promotion to `release/v2.2.9`, stable tagging, production deployment, Sheet writes, Drive moves, and automatic DB promotion remain **HOLD** pending owner Stage A, Stage B, and Stage C validation on device.

---

## 1. Verified Git Ancestry & Isolation

| Item | Verified Value | Notes |
|---|---|---|
| Base ref | `origin/release/v2.2.9-rc2` | Unmodified |
| Base tip SHA (40-char) | `7afa690864137fa4c002fb3fea0a6c6cb42cbb7c` | Brief cited 39-char `7afa690864137fa4c002fb3fea0a6c6b42cbb7c` (missing `c` in `6c6cb`); exact 40-char tip verified on `origin/release/v2.2.9-rc2` |
| Stable ancestor (`v2.2.8.1`) | `5b3f10f631d4d7c42e17c70fc23b158fc2705f27` | Verified ancestor of base & RC3 |
| RC2 code ancestor | `7a82e5704aba9fdf765fa3a399bd5867aa49b8c0` | Verified ancestor of base & RC3 |
| Candidate branch | `release/v2.2.9-rc3` | New branch; no existing ref overwritten |
| Candidate code commit SHA | `f0909c6c8b44ee77804f280e08fc79b19adbb8a7` | All RC3 code + tests |
| Package version | `2.2.8.1` | Unchanged |
| Owner checkout (`/root/Music-Organiser-Google-Drive-`) | Untouched (`5b3f10f631d4d7c42e17c70fc23b158fc2705f27`) | All work done in isolated worktree `/root/musicvault-v2.2.9-rc3` |
| Production DB / `.env` / `~/.openrouter_key` / tokens / Sheet / Drive / Local app | Untouched | Zero credential reads, zero live network calls, zero paid calls |

---

## 2. Workstream Summary

### Priority A — Real Mode B Independent Discovery (`musicvault/core/ai_retrieval.py`, `licensing.py`, `ai_key_evidence.py`, `ai_key_workflow.py`, `cli/ai_verify.py`)

- **Legal Free Provider Inventory & Licensing Registration**:
  - Registered `acousticbrainz` (CC0, `ALWAYS_OPEN_FAMILIES`, key + BPM) and `getsongbpm` (CC BY 4.0 attribution, `CONDITIONAL_CC_BY_ATTRIBUTION`, key + BPM) in `PROVIDER_LICENSING_REGISTRY` (`musicvault/core/licensing.py`), closing the gap where existing provider adapters were blocked by missing licensing entries.
  - Added explicit `PROVIDER_RETRIEVAL_INVENTORY` in `musicvault/core/ai_retrieval.py` separating `permitted_free` (`acousticbrainz`, `musicbrainz`, `hdrr`, `discogs`, and `getsongbpm` when owner key is configured), `user_supplied_manual_reference`, and `blocked_terms_or_no_api` (Beatport, TuneBat, scraping).
- **Wired Real Mode B Retriever into Live CLI Path**:
  - `ai-verify --mode independent-discovery` now wires `build_permitted_retriever(...)` directly into the live CLI path (replacing the prior empty stub that yielded 0 evidence).
  - Enforces strict SSRF / HTTPS-only / host-allowlist / max-2-redirect / cross-host credential-stripping / timeout / max-byte-size guards (`bounded_http_get`, `_SafeRedirectHandler`) and strict API-key isolation (GetSongBPM/Discogs credentials never leak to OpenRouter or cross-host redirects).
  - Separates retrieval budget (`RetrievalBudget`, `--max-retrieval-calls`) from AI inference budget and exposes `retrieval_routes` and `retrieval_budget` in the run manifest.
  - Skips AI inference (consuming 0 OpenRouter requests) when 0 usable independent evidence items are retrieved (`no_usable_evidence_skipped_inference`).
- **Deterministic-First & Manual Reference Surfaces**:
  - Added `--deterministic-first` (`try_deterministic_local_resolution`) so clean, corroborated or unambiguous single-source normalization resolves locally with 0 AI calls.
  - Added `--manual-reference-file` (`load_manual_reference_evidence`) on a separate, explicitly labelled `user_supplied_manual_reference` surface (never conflated with automated scraping or primary catalogues).
- **Full-Bundle Cross-Check & Same-Lineage Deduplication (`ai_key_evidence.py`)**:
  - Local validator now cross-checks **all** eligible evidence items in the track bundle rather than only model-selected citations. Conflicting independent evidence (e.g., *Frontliner & John Harris — Loud (Radio Edit)* `12A` vs `12B`) is always flagged as a conflict even if the model omits the disagreeing citation.
  - Dataset-origin lineage deduplication via `catalogue_authority.origin_of` (`cited_lineages`, `multi_lineage_corroborated`, `corroboration_grade`) prevents duplicate mirror rows from masquerading as independent multi-source corroboration.

### Priority B — Permanent OpenRouter AI Reliability (`musicvault/core/openrouter_adapter.py`, `ai_key_workflow.py`, `cli/ai_verify.py`, `__main__.py`)

- **Unified Credential Resolution**:
  - Both `ai-status` and `ai-verify` now share `resolve_openrouter_credential(...)` with consistent precedence: `OPENROUTER_API_KEY` env → explicit `secret_file` / `OPENROUTER_API_KEY_FILE` → opt-in `~/.openrouter_key` (`0600` permission check via `--allow-key-file`), resolving the Stage C mismatch where `ai-verify` failed while `ai-status` succeeded.
- **Nested `/api/v1/key` Quota Parsing (Fail-Closed)**:
  - Fixed `parse_openrouter_key_quota(...)` to parse real OpenRouter nested dicts (`free_model_daily_requests: {used, limit, remaining}`), legacy scalar fields, and valid `0` remaining values, while failing closed on malformed/boolean/negative/dict values, never treating monetary credit limits as request counts, and never inventing a `50`-request quota when unreported (`CONSERVATIVE_UNKNOWN_QUOTA_CAP = 5`, `consumes_inference_allowance = False`).
- **Live Free-Only Structured Model Discovery**:
  - Added `parse_free_models_catalogue(...)`, `_verify_zero_pricing_dict(...)`, ledger caching (`get_models_catalogue` / `put_models_catalogue`), and `OpenRouterClient.discover_free_models(...)` (`--discover-models`) to query `/api/v1/models` and select only `$0` `:free` models advertising structured-output parameter support, with cache refresh on HTTP 404.
- **Structured Output & Reasoning-Model Hardening**:
  - Enforces `provider: {"require_parameters": true, "allow_fallbacks": false}` on every request.
  - Raised `DEFAULT_MAX_OUTPUT_TOKENS` from `700` to `2048` (`--max-output-tokens`, capped at `4096`), sends `reasoning: {"effort": "low"}` only when supported, and performs bounded adaptive escalation up to `4096` **only** on deterministic `finish_reason == "length"`.
  - Never auto-replays uncertain transport/timeout errors.
- **Distinct Failure vs Abstention Classification, Telemetry & Exit Codes**:
  - Introduced `VERDICT_TECHNICAL_FAILURE` separate from `VERDICT_ABSTAINED`, plus distinct classifications for `http_404_model_or_endpoint_unavailable`, `rate_limited_429`, `model_refusal`, `truncated_length_empty_content`, `truncated_length_invalid_json`, `empty_content_stop`, `malformed_model_json_output`, `schema_validation_failed`, `empty_choices_envelope`, and `unknown_timeout`/`unknown_transport_error`.
  - Records full telemetry (`finish_reason`, `reasoning_tokens`, `content_type`, `content_length`, `cost_certainty`, `http_success_count` vs `validated_json_success_count`, `valid_abstention_count`, `technical_failure_count`) and fixes per-item vs manifest `cost_unknown` parity.
  - Emits live per-item progress counts (`prog.item(...)`) and returns non-zero CLI exit code (`1`) on hard failure (`ai-status` and `ai-verify`).

### Priority C — Organisation Bottlenecks (100% Independent of AI) (`legacy_inventory.py`, `legacy_folder_integrity.py`, `legacy_workflow.py`, `routing.py`, `audit_reconcile.py`, `cli/legacy_review.py`, `__main__.py`)

- **Real Live Network Telemetry & Progress Counts**:
  - `legacy-audit` now records real `network_read_calls` across Sheet reads, auxiliary tabs, and Drive folder walks (`network_requests > 0` on live reads, `0` offline, `research_network_requests = 0`, `mutation_requests = 0`, detailed `network_telemetry`) and emits live progress counts via `prog.item(...)`.
- **Standard vs Legacy vs Guarded Executor Reconciliation (`musicvault audit-reconcile`)**:
  - Added read-only, lockless, zero-AI `musicvault/core/audit_reconcile.py` and CLI command `musicvault audit-reconcile` reconciling `library-audit`, `legacy-audit`, and guarded `assess_route` on identical exact-ID inventory and exporting `audit_reconcile.json` and `audit_reconcile.csv`.
- **Vault Folder Ambiguity & Create-on-Execute Preview**:
  - Added deterministic `audit_vault_folder_ambiguity(...)` scoped strictly within `vault_root_id` (covering Hardstyle, Hardcore, Country, Drum & Bass, Techno, and any duplicated/nested names) with direct-child root resolution, optional user-approved `parent_folder_id_map` verified against live Vault direct children (`legacy_folder_integrity.py` & `routing.py`), zero arbitrary tie-breaks, and zero flattening of nested subgenres.
  - Enriched `create_on_execute_proposals` with `exact_path`, `parent_id`, `collision_checked`, `collision_status`, and `live_creation_executed: false`.
  - Added `observed_placements_by_actual_role` reporting and preserved strict zero cross-import isolation between legacy/organisation modules and AI modules.

### Benchmark Harness & Ori Eval Assessment (`musicvault/core/ai_benchmark.py`, `docs/ORI_EVAL_ASSESSMENT_v2.2.9_RC3.md`)

- **Ori Eval Assessment**: Documented in [ORI_EVAL_ASSESSMENT_v2.2.9_RC3.md](ORI_EVAL_ASSESSMENT_v2.2.9_RC3.md) based on official OpenRouter documentation (**NOT installed, $0 spent, 0 live calls**). Recommendation: keep deterministic local scoring as primary; avoid automatic install or LLM-as-a-judge spend.
- **Offline Deterministic Harness**: Implemented `musicvault/core/ai_benchmark.py` with `PROVISIONAL_OWNER_CONTROLS` (*Coone — Dum*, *Act of Rage — Living Fast*, *Saving Light (Hixxy Remix)*, *Frontliner & John Harris — Loud (Radio Edit)*), automated reference-label blinding checks (`assert_reference_labels_blinded`), deterministic JSON/CSV report export, and optional blinded Ori Eval JSONL export (`export_ori_eval_dataset`).

---

## 3. Measured Test & Fixture Evidence vs Unverified Live Baselines

### Verified Locally in Isolated RC3 Worktree (Offline / Mocked)

- **Full Regression Suite (all 118 `tests/test_*.py` modules, 4 shards)**:
  - Shard 1: `478 passed, 0 failed, 0 skipped` (`331.67s`)
  - Shard 2: `433 passed, 0 failed, 0 skipped` (`489.30s`)
  - Shard 3: `372 passed, 0 failed, 0 skipped` (`219.83s`)
  - Shard 4: `368 passed, 0 failed, 0 skipped` (`205.42s`)
  - **Total: `1,651 passed, 0 failed, 0 skipped`** (matches RC2 `1,637` + `14` new RC3 tests).
- **Focused RC3 Tests**: `14 passed, 0 failed, 0 skipped` (`7.64s`) covering `tests/test_v229_rc3_ai_and_discovery.py` (10 tests) and `tests/test_v229_rc3_org_and_benchmark.py` (4 tests).
- **Stage A Offline Fixture Proof (`docs/OWNER_STAGE_A_v2.2.9_RC3.sh` contract)**:
  - Ran `tools/stage_a_snapshot.py` (`backup`, `check`, `counts`) + `--version` + all 12 offline CLI commands against an isolated SQLite fixture DB.
  - **Result**: `13/13` commands exited `0`; snapshot SHA-256 byte-identical before and after (`230fc03d2e57cd06df28c5df04bd70c6690b9d46ec164d0cc4b286096db40040`); logical table counts identical; `audit_manifest.json` confirmed `read_only=true`, `network_requests=0`, `research_network_requests=0`, `mutation_requests=0`, `db_mutations=0`.

### Untested / Blocked / Unverified Live Baselines

- **Owner Stage A on device**: **NOT RUN** (owner executes `docs/OWNER_STAGE_A_v2.2.9_RC3.sh` against read-only snapshot of live DB).
- **Owner Stage B live read-only Sheet/Drive**: **NOT RUN** (no Google credentials accessed in sandbox; live Vault folder ambiguities for Hardstyle/Hardcore/Country/Drum & Bass/Techno and live `network_requests > 0` must be confirmed on owner device).
- **Owner Stage C live OpenRouter free-only**: **NOT RUN** (no OpenRouter key accessed in sandbox; real provider availability, live quota response, and live model output quality must be confirmed by owner on device).
- **Provider constraints**:
  - `getsongbpm` requires an owner-supplied `GETSONGBPM_API_KEY` (CC BY 4.0 attribution).
  - Beatport and TuneBat remain **blocked** (no permitted free API / scraping prohibited).
  - AI verification remains strictly **optional**; organisation workflows operate independently without AI.

---

## 4. Exact Owner Validation Steps (Stages A, B, C)

### Stage A — Offline Read-Only Validation (0 network, 0 mutations)

```bash
bash docs/OWNER_STAGE_A_v2.2.9_RC3.sh
```

- Clones `release/v2.2.9-rc3` into an isolated directory (`$HOME/mv229_rc3_validation`), builds an isolated `.venv`, snapshots the DB with SQLite online backup API, clears all provider env vars, runs all 12 offline read-only commands (including `audit-reconcile`), verifies byte-identical snapshot SHA-256 and logical table counts, and writes a timestamped summary TXT to `/sdcard/Download/MusicVault_v2.2.9_RC3_StageA_<UTC>.txt` even on failure.

### Stage B — Live Read-Only Sheet & Drive Reconciliation (0 mutations, 0 AI calls)

Using the isolated RC3 venv (`MV="$HOME/mv229_rc3_validation/.venv/bin/musicvault"`) against the isolated snapshot config (`MUSICVAULT_CONFIG_DIR="$HOME/mv229_rc3_config"`):

```bash
"$MV" legacy-audit --live-sheet --live-drive --run-id "stage_b_$(date -u +%Y%m%dT%H%M%SZ)" --export-dir "$EXP_B"
"$MV" legacy-review --export-dir "$EXP_B" --limit 25
"$MV" audit-reconcile --scope all --live-sheet --live-drive --export-dir "$EXP_B"
```

Verify in `$EXP_B`:
- `audit_manifest.json` reports `read_only: true`, `mutation_requests: 0`, `research_network_requests: 0`, and `network_requests > 0`.
- Review `audit_reconcile.json` / `audit_reconcile.csv` and Vault folder ambiguity findings (Hardstyle, Hardcore, Country, Drum & Bass, Techno) before approving any `--parent-folder-id-map <map.json>`.

### Stage C — Bounded Free-Only OpenRouter Check (Strictly $0, Quota-First)

1. **Check quota & live free models first (0 inference calls)**:
   ```bash
   "$MV" ai-status --check-quota --discover-models --allow-key-file --export-dir "$EXP_C"
   ```
   Confirm `remaining_daily_requests` is parsed cleanly from `/api/v1/key` and at least one `$0` `:free` structured-output model is discovered.
2. **Bounded 1–3 track smoke test (Mode B independent discovery, $0 free-only)**:
   ```bash
   "$MV" ai-verify --mode independent-discovery --field key --limit 3 --max-requests 3 --max-retrieval-calls 10 --model auto --discover-models --deterministic-first --allow-key-file --allow-network --export-dir "$EXP_C"
   ```
3. **Optional max-5 stratified blind pilot (only if step 2 passes with 0 technical failures and quota permits)**:
   ```bash
   "$MV" ai-verify --mode independent-discovery --field key --limit 5 --max-requests 5 --max-retrieval-calls 15 --model auto --discover-models --deterministic-first --allow-key-file --allow-network --export-dir "$EXP_C"
   ```
   Confirm `cost_usd == 0.0`, no `VERDICT_TECHNICAL_FAILURE`, and inspect `ai_verify_manifest.json` + `ai_verify_results.json`.

---

## 5. Release Gate & Rollback Guidance

- **Release Gate**: **HOLD** (candidate `release/v2.2.9-rc3` only; do not merge to `main`, do not create `release/v2.2.9`, do not tag or promote to stable until owner Stages A, B, and C pass and are reviewed).
- **Rollback**: Production checkout (`/root/Music-Organiser-Google-Drive-`, v2.2.8.1 `5b3f10f631d4d7c42e17c70fc23b158fc2705f27`), production `.venv`, production DB, and local app were never modified. To discard RC3 validation artifacts on device, simply remove the isolated validation directories (`rm -rf "$HOME/mv229_rc3_validation" "$HOME/mv229_rc3_config" "$HOME/mv229_rc3_tmp"`). No database downgrade or Drive/Sheet rollback is needed.
