# Ori Eval Feasibility Assessment — MusicVault v2.2.9 RC3

Date: 2026-12-12 | Status: Assessment only (**NOT installed, $0 spent, 0 live calls**)

## 1. What Ori Eval Is (Official OpenRouter Documentation)

- **Origin**: Ori Eval is an LLM and agent evaluation tool published by **OpenRouter** (`openrouter.ai`) to evaluate prompts, tool-calling harnesses, and model choices against application-specific criteria.
- **Installation / Initialization**: Distributed as an OpenRouter agent skill / CLI bootstrap (`curl -fsSL https://openrouter.ai/skills/spawn-ori-eval`) intended to scan a codebase, generate evaluation files, and run evaluations locally or in CI.
- **Core Capabilities**: Pins harness and model parameters, runs prompt sets against candidate OpenRouter models, asserts tool execution choices, and optionally uses LLM-as-a-judge grading for open-ended outputs.

## 2. Cost Model

- **Platform fee**: No separate platform subscription fee is advertised for Ori Eval itself.
- **Inference cost**: All model evaluations route through the **OpenRouter API**, consuming either:
  - Free-tier daily request allowance (observed 50 req/day on free tier; shared across all runs, including failed/malformed attempts), **or**
  - Paid OpenRouter credit balance if non-`:free` models or paid LLM-as-a-judge models are configured.
- **Hidden spend risk for MusicVault**: Enabling LLM-as-a-judge or multi-model sweeps on a 25-track pilot can rapidly exhaust the 50/day free quota or incur paid usage if a paid model is selected.

## 3. Licensing & Data Handling

- **Terms**: Governed by OpenRouter's Terms of Service and third-party model provider data policies.
- **Data retention**: Free-tier endpoints routed via OpenRouter may log or retain prompts and outputs depending on upstream provider policy. MusicVault's privacy contract therefore requires stripping all Drive File IDs, file paths, Sheet URLs, credentials, and private metadata before any payload leaves the host.
- **No scraping / terms bypass**: Ori Eval only evaluates LLM calls; it does **not** supply legal music-catalogue retrieval (Beatport/TuneBat remain blocked).

## 4. Installation & Operational Fit (Termux / Android / Local Python)

- MusicVault runs on Termux/Android and standard Linux Python environments with minimal stdlib dependencies and strict offline-by-default guarantees.
- Bootstrapping an external `curl | sh` / agent-skill eval runner introduces unnecessary supply-chain surface, runtime dependencies, and network coupling for a task whose acceptance criteria are **100% deterministic**:
  - Exact Camelot key agreement (`1A..12A`, `1B..12B`, relative/parallel distinct)
  - Exact integer BPM agreement
  - Exact recording/remix match & ISRC check
  - Conflict detection (`12A` vs `12B` on *Loud (Radio Edit)*)
  - Zero fabricated evidence IDs, zero manual-lock overrides, same-lineage deduplication

## 5. Recommendation

1. **Do NOT install Ori Eval automatically and do NOT spend OpenRouter budget on LLM-as-a-judge grading.**
2. **Primary benchmark**: Use MusicVault's local deterministic JSON/CSV harness (`musicvault/core/ai_benchmark.py`), which runs 100% offline, costs `$0`, blinds reference labels with an automated leakage check, and scores every exact safety and accuracy gate deterministically.
3. **Optional safe adapter**: `export_ori_eval_dataset(...)` in `musicvault/core/ai_benchmark.py` exports blinded JSONL datasets (opaque correlation IDs, zero private IDs/paths/secrets, ground truth strictly separated from `input`) if the owner ever chooses to test Ori Eval manually on their own machine under a bounded free-only budget.
