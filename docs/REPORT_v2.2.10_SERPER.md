# MusicVault v2.2.10 Candidate — Serper Google Search Metadata Intelligence

Status: **candidate only — not a release, not deployed, no live provider calls, 0 credits spent.**
This report describes the original RC2-based Serper candidate. The RC3 integration candidate is
`candidate/v2210-rc3-serper-integration`; see `docs/REPORT_v2210_RC3_SERPER_INTEGRATION.md` for the
verified RC3 ancestry, integration decisions and current test result.
Base: `release/v2.2.9-rc2` at `7afa690864137fa4c002fb3fea0a6c6cb42cbb7c`.
Branch: `freebuff/v2210-serper` (isolated worktree; sibling branches untouched).
Package version intentionally remains `2.2.8.1`; `SCHEMA_VERSION = 4` is unchanged. The change is
labelled v2.2.10 in docs, CLI/help text and status output. No new dependencies were added.

## 1. What changed (before → after)

**Before:** Missing or disputed metadata was resolved only through the existing research providers
(MusicBrainz, Discogs, HDRR, AudioMeta, SonoVault, optional GetSongBPM/AcousticBrainz) and the
guarded Sheet planner. There was no Serper transport, no Google web discovery path, no cached
Serper ledger/checkpoints and no menu entry for Google Metadata Recovery.

**After:** An opt-in, read-only Serper-first discovery workflow can find missing/disputed catalogue
fields, extract deterministic source-aware evidence, pass it through the existing recording
identity/resolver/field-contract rules, and export a JSON/CSV review bundle. Serper is treated as a
**transport**, never as an independent authority: provenance is the underlying result domain
(TuneBat, Beatport, SongBPM, etc.). Normal research can consume accepted evidence only when the
owner turns on `SERPER_ENABLED=True`; the default is off.

### Architecture pieces

| Piece | Purpose |
| --- | --- |
| `musicvault/providers/serper.py` | Bounded `POST https://google.serper.dev/search` client, `X-API-KEY` header, single-query/array batch contract, echo-based query matching, per-query status, retries with backoff/jitter and `Retry-After` handling, stop on 401/403/402/429, credit budget (`reported` / `estimated` / `uncertain` tracked separately, no invented balance), secret registration/redaction. |
| `musicvault/core/serper_extract.py` | Universal 14-field inventory (`artist`, `title`, `version`, `bpm`, `key`, `genre`, `subgenre`, `release_date`, `release_year`, `release_title`, `label`, `isrc`, `catalogue_number`, `duration`). Deterministic parsers, 24 Camelot keys and musical↔Camelot cross-check, strict exact title+artist+version identity, safe URL/domain boundaries, strict parsers, untrusted-text and HTML cleanup. |
| `musicvault/core/serper_workflow.py` | Read-only track selection (membership, identity, quarantine, exact file-ID allowlist, scope, limit, missing/disputed), query planning + one bounded refinement, cache/ledger/checkpoint, replay/reparse offline, credit cap, resolver and shared field-contract evaluation, Sheet-plan eligibility only for `bpm`/`key`/`genre`/`subgenre`, JSON/CSV export through `exports.write_export_pair`, normal-research helper `serper_candidates_for_track`. |
| `musicvault/cli/serper.py` | `run_serper_status` and `run_serper_research` handlers with dry-run default, live `--allow-network` opt-in, offline cache replay, progress and concise Termux-friendly summary. |
| `musicvault/__main__.py` | New commands `serper-status` and `serper-research`; `serper-status` runs before DB open; `serper-research` runs on an SQLite `mode=ro` connection. |
| `musicvault/cli/menu.py` | Advanced menu options **71** (Google metadata status) and **72** (Google metadata recovery: dry-run / bounded research), all lines ≤76 characters. |
| `musicvault/config.py` | `SERPER_API_KEY`, `SERPER_ENABLED`, `SERPER_TERMS_CLEARED`, `SERPER_MAX_CREDITS`; key added to `known_secrets()` and generic redaction; saved config includes Serper settings (key remains file-permission protected and is never printed). |
| `musicvault/core/licensing.py` | Explicit registry entries for Serper-discovered public sources (`tunebat`, `beatport`, `songbpm`). They require `SERPER_TERMS_CLEARED=True` before permanent Sheet planning; TuneBat permits BPM/key only, Beatport permits its documented factual fields. |
| `musicvault/core/provider_registry.py` | `serper` capability entry: available transport, terms-gated persistence, credential `SERPER_API_KEY`, key confidence ceiling `MEDIUM`. |
| `musicvault/core/catalogue_authority.py` | `recording_identity(..., exact_match=True)` yields **MEDIUM** (`exact_artist_title_version_match`), never HIGH on its own; `songbpm` maps to the aggregator BPM origin group. |
| `musicvault/core/rules.py` | New accepted verification label `Exact title/artist match` for exact web recording identity, included in `RECORDING_IDENTITY_ACCEPTED`. |
| `musicvault/core/researcher.py` | Under `SERPER_ENABLED=True` only, normal research calls the Serper helper, preserves the explicit web exact-match verification through `verify`, and records a `GoogleMetadataRecovery` provider audit entry. Missing key/config degrades with an explicit reason. |
| `musicvault/providers/base.py` | Canonical provider-family mapping for `serper`, `tunebat`, `beatport`, `songbpm`. |
| `.env.example` | Commented Serper template block (key blank, `SERPER_ENABLED=False`, `SERPER_TERMS_CLEARED=False`, cap, locale, batch, cache TTL). |
| `tests/conftest.py` | Serper environment variables included in the test isolation cleanup list. |
| `tests/test_v2210_serper_metadata.py` | 23 offline acceptance/security/regression tests (see section 5). |

## 2. Field inventory and write boundary

All supported fields are inventoried in code (`inventory_report()`):

- **Sheet-writable through existing guarded planning only:** `bpm`, `key`, `genre`, `subgenre`.
- **Evidence-only, never written to Sheet by this workflow:** `artist`, `title`, `version`,
  `release_date`, `release_year`, `release_title`, `label`, `isrc`, `catalogue_number`, `duration`.

Rules applied:

- BPM is an integer under the existing validity rules, never inferred from a title or a non-BPM field.
- Key supports all 24 Camelot tokens `1A..12A`, `1B..12B`. Musical and Camelot values are
  cross-checked; disagreement is a conflict and is not silently resolved. No mode inference.
- Identity requires exact normalized title + artist + version/remixer compatibility. Remix,
  extended, radio, live, edit, VIP, etc. must agree. `Saving Light` does not match
  `Saving Light (Hixxy Remix)`.
- Exact artist/title/version identity is MEDIUM at most. A single exact underlying source stays
  MEDIUM; HIGH requires two independent origins agreeing. Two TuneBat URLs are one origin.
- ISRC alone never proves identity; it only corroborates when a matched result carries the same
  ISRC as local metadata. Published duration never overrides local duration truth.
- No local or operational data (paths, file IDs, sheet IDs, keys) enters a query.
- No direct Google/HTML scraping, no CAPTCHA bypass. Only Serper API JSON results are parsed.

## 3. CLI and menu

```text
musicvault serper-status
musicvault serper-research [--fields all|bpm-key|genre|release|identity|label|isrc|duration|bpm|key]
    [--scope source|vault|all] [--limit N] [--file-id ID ...] [--ids-file PATH]
    [--missing-only] [--disputed]
    [--allow-network] [--offline] [--dry-run] [--replay-cache] [--refresh]
    [--max-credits N] [--batch-size 1..25] [--resume RUN_ID]
    [--export | --no-export] [--export-dir PATH]
```

Default mode is **dry-run**: zero network, zero credits, zero production writes. Live mode needs both
`--allow-network` and a configured `SERPER_API_KEY`. If the key is missing while `--allow-network`
is passed, the run stops with explicit reason `missing_serper_api_key` and makes no network call.
`--replay-cache` and `--offline` use only local cached responses. `--refresh` bypasses fresh cache
for live queries. `--resume RUN_ID` restores the checkpoint and credit accounting.

Advanced menu: `a` then `71` (status) or `72` (recovery with fields/scope/limit/network confirmation/
credit cap). No Sheet or Drive writes, no audio hydration, no AI or acoustic calls are performed.

Exports: JSON/CSV pair plus manifest are written by the existing `write_export_pair` under the
standard export root (or `--export-dir`). Runtime exports include exact file IDs for operator use;
committed tests/docs use synthetic IDs only. CSV text cells are guarded against formula prefixes.
Cache, ledger and checkpoints live under `<export-root>/serper_metadata_ledger/`, never in the
production SQLite database.

## 4. Credits, caching and security

- **Counting:** one query = one credit unit. A 10-query batch is 10 queries, not 1. Credits are
  reported per individual query, not per HTTP batch.
- **Ledger:** reported credits (response `credits` field), local estimates (successful response
  without a credits field) and uncertain charges (timeout/dropped/invalid responses that may have
  been billed) are separate counters. No account balance is invented; the API exposes none.
- **Cap:** `SERPER_MAX_CREDITS` (default 25) is a hard run cap. Reservations prevent sending a batch
  that would exceed the cap. Stop conditions: 401/403 auth, 402 quota, 429 rate/credit limit,
  exhausted cap. 5xx/timeout retries are bounded; `Retry-After` is honoured.
- **Cache key:** normalized query (whitespace/case) + provider + `gl` + `hl` + `num` + extractor
  policy version. Positive TTL default 7 days; negative (definitive empty organic) TTL default 1 day.
  Transient/auth/rate/error responses are never cached as no-match. Replay/reparse works offline.
- **Ledger/checkpoints:** append-only JSONL attempt ledger and atomic per-run checkpoint files;
  exports and cache writes are atomic replace.
- **Security:** URL scheme allowlist (`http`/`https` only), userinfo rejected, loopback/private IPs
  rejected, nonstandard ports rejected, domain-boundary suffix matching (lookalike domains remain
  `unknown` and cannot supply BPM/key/release fields), untrusted snippets cleaned of scripts/HTML
  and invisible control characters, prompt-injection phrases neutralized. API key is registered as a
  secret, included in config redaction, and never written to exports/ledger/stdout. Tests assert this.
- **Queries:** built only from public artist/title/field terms; exact file IDs, paths, sheet/folder
  IDs and the API key are rejected by a query guard. Multiple tracks are never concatenated into one
  query; each track has its own query in the batch array.
- **Batch contract:** results are matched by `searchParameters.q` echo, not position. Missing,
  duplicate, mismatched-echo, single-object-for-batch, per-item error, malformed JSON and
  non-200 responses remain explicit per-query errors and are never accepted.

## 5. Tests and checks run (offline only)

Commands run from `worktrees/v2210-serper` with the isolated `.venv`:

- Focused new tests: `.venv/bin/python -m pytest -q tests/test_v2210_serper_metadata.py`
  → **23 passed**.
- Full existing suite: `.venv/bin/python -m pytest -q`
  → **1658 passed, 2 failed** in 256.28s.
  The two failures are in `tests/test_v206_acoustic_licensing_and_orchestration.py`
  (`test_v206_flac_midfile_seeking_seektable_framesync_corrupt_and_short_tracks` and
  `test_v206_combined_hydration_key_policy_disagreements_and_versioned_reanalysis`), both failing
  with `RuntimeError: This test needs a working ffmpeg to build FLAC fixtures` because this VM has
  no ffmpeg binary. They are unrelated to Serper code; no test was skipped or weakened.
- CLI smoke: `.venv/bin/python -m musicvault --version` → `musicvault 2.2.8.1`;
  `--help` lists `serper-status` and `serper-research`; `serper-research --help` renders;
  `serper-status` and dry-run `serper-research` exit 0.
- Menu smoke: `_print_advanced_menu(76)` contains options 71–72 with every line ≤76 chars;
  menu option 71 and 72 dispatch in tests; zero DB byte mutation verified.

### Fixtures

**Observed (owner-approved playground regression values, no personal file IDs):**

- A: Gareth Emery — Saving Light (Hixxy Remix) → **170 BPM / 9A**. Wrong version and wrong artist
  are rejected.
- B: Act of Rage — Living Fast → **158 BPM / 11A**.
- C: Da Tweekaz — Escape → **150 BPM / 4A**.

**Synthetic (clearly marked in tests):**

- D: failed/partial combined batch — per-item error, out-of-order response array, missing response
  item, single object returned for a batch. Failed items are not cached as no-match.
- E: universal metadata page — genre/subgenre, key/BPM, label, ISRC, catalogue number, release
  date/title, published duration, taxonomy parent check, evidence-only boundaries.
- F: adversarial/security — unsafe URLs/lookalikes, script/injection text, secret never in outputs,
  no private IDs in queries, cross-track query isolation.

Other focused tests cover all 24 Camelot keys, musical↔Camelot conflict, no mode inference, BPM
normalization, single-origin MEDIUM cap, credit cap/uncertain charges/5xx retries/429/401/403,
cache/replay/negative TTL/resume, manual locks, unresolved metadata conflict holds, terms clearance
gate, Tunebat genre hold, quarantine/membership holds, exact-ID allowlist, normal-research feature
flag on/off, CLI/menu and zero DB mutation.

## 6. Live status and limitations

- **Live Serper test was NOT RUN.** No owner credits were spent; 0 live queries, 0 live Sheet/Drive
  writes, 0 AI/acoustic calls. Tests use a fake HTTP transport only.
- The batch contract was verified from public Serper documentation/playground behavior, not by a
  live authenticated call from this environment. If the live service behaves differently, the client
  rejects unverifiable responses instead of guessing.
- Serper credits/account balance cannot be queried from the verified API; only per-response credits
  and local counters are reported.
- Underlying source terms remain the owner's responsibility. `SERPER_TERMS_CLEARED=True` is an
  explicit operator assertion; without it, accepted evidence is still reviewable in exports but
  `sheet_plan_eligible` holds BPM/key/genre/subgenre writes with the licensing reason.
- The workflow does not write Sheet or Drive, does not hydrate audio and does not call AI. Accepted
  evidence enters the existing guarded planning path; no autonomous write is authorized.
- Normal research integration is feature-flag gated and additive; default behavior is unchanged.
- Full-suite result has 2 environment-only ffmpeg failures as noted above; all other 1658 tests pass.

## 7. Budget and benchmark plan (owner-run, after approval)

1. Keep `SERPER_ENABLED=False` until Stage B is reviewed. Use a small exact-ID allowlist.
2. Budget: 3 tracks × at most 2 queries (1 initial + 1 bounded refinement) = at most 6 credits.
   Run with `--max-credits 6`. Typical single query per track costs 1 credit.
3. After the run, verify reported vs estimated vs uncertain counters and that the ledger has one
   line per HTTP attempt and per-query errors are explicit.
4. Compare extracted BPM/key/genre against the owner's ground truth for the 25-track benchmark.
   Record precision/recall per field and conflict/hold counts. Do not promote flags until the
   benchmark is reviewed.

## 8. Owner Termux checklist

Run from the repository worktree. Never paste the API key into chat or logs. Confirm the saved key
file is not readable by others. Use synthetic placeholders for IDs in shared messages.

### Stage A — Offline dry-run (no network, no credits)

```sh
musicvault serper-status
musicvault serper-research --fields bpm-key --limit 3 --dry-run \
  --file-id <FILE_ID_1> --file-id <FILE_ID_2> --file-id <FILE_ID_3> \
  --export-dir ~/musicvault_exports
```

Check: mode is DRY-RUN; planned queries match only the chosen IDs; credits are 0; no Sheet/Drive
change. Review the exported JSON/CSV manifest.

### Stage B — Bounded live benchmark (owner approval required)

Confirm `SERPER_API_KEY` is saved in the owner `.env`/environment; do not print it. Then:

```sh
musicvault serper-research --fields bpm-key --limit 3 --allow-network --max-credits 6 \
  --file-id <FILE_ID_1> --file-id <FILE_ID_2> --file-id <FILE_ID_3> \
  --resume stage_b_2026_serper --export-dir ~/musicvault_exports
```

Review: accepted fields, conflicts, holds, credits reported/estimated/uncertain, and per-ID
reasons. Replay offline with `--replay-cache` to reparse without network or credits:

```sh
musicvault serper-research --fields bpm-key --limit 3 --replay-cache \
  --file-id <FILE_ID_1> --file-id <FILE_ID_2> --file-id <FILE_ID_3> \
  --export-dir ~/musicvault_exports
```

If a run stops on 429/quota/auth, wait or stop; cached successful responses remain usable and
failed queries are not cached as no-match. Use a new `--resume` run ID to continue cleanly.

### Stage C — Normal-research integration (only after Stage B review)

1. Decide whether `SERPER_TERMS_CLEARED=True` is appropriate for the underlying sources you use.
   Keep it `False` while only evaluating evidence.
2. Set `SERPER_ENABLED=True` in the owner environment. Run bounded normal research as usual; check
   the `GoogleMetadataRecovery` audit line and candidate provenance.
3. Sheet writes still use the existing guarded planner (options 60/61 / CLI) with approval and
   read-back. No Serper workflow writes Sheet or Drive directly.
4. For rollback set `SERPER_ENABLED=False` and `SERPER_TERMS_CLEARED=False`, and leave cached
   evidence/exports for audit. Remove the branch/worktree if desired; no migration to undo.

### Rollback

- Runtime: set `SERPER_ENABLED=False` (normal research stops calling Serper); optionally keep the
  key removed. The workflow is read-only; no database migration or schema change exists.
- Code: switch back to `release/v2.2.9-rc2` (`7afa690864137fa4c002fb3fea0a6c6cb42cbb7c`); the
  candidate branch is isolated and has no production writes.
- Cache/exports are local files under the export root; delete only after review if desired.

## 9. Candidate commit details

- Base commit: `7afa690864137fa4c002fb3fea0a6c6cb42cbb7c` (`release/v2.2.9-rc2`).
- Branch: `freebuff/v2210-serper`.
- Commit: local candidate commit on the branch; no push/deploy/promote and no production data
  changes were performed by this work.
