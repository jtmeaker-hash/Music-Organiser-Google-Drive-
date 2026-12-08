# MusicVault v2.2.2.1 — Interactive parent-route execution hotfix

Baseline: the published **v2.2.2** tree (`release/v2.2.2`, commit `ed0f8b4`, "MusicVault v2.2.2:
execution and organisation release"), schema 4. This hotfix performs **no migration**, rewrites no
evidence, scans nothing, researches nothing and makes no production Google write. It changes one
keyword argument in the interactive menu, removes one dead menu import, adds regression tests and
bumps the version string.

## Confirmed production failure

Termux, release/v2.2.2, interactive menu:

```
TypeError: run_parent_route_batch_execute() got an unexpected keyword argument 'journal'
```

The operator had already reviewed the plan, typed the journal path and answered the confirmation
prompt; the exception was raised while building the call, before the command ran, so the approved
batch never started.

| Location (v2.2.2) | Code | Result |
|---|---|---|
| `musicvault/cli/menu.py:221` | `journal=Path(journal)` | wrong keyword → `TypeError` |
| `musicvault/cli/commands.py:4930` | `journal_path: Optional[Path] = None` | the command's real parameter |
| `musicvault/__main__.py:1694` | `journal_path=Path(args.journal)` | CLI path was always correct |

Only the interactive path disagreed with the command. The CLI `parent-route-batch-execute`
subcommand worked on the same release, which is why the failure looked menu-specific.

## Fix

`musicvault/cli/menu.py`, option **25** (execute an approved parent plan):

```python
    run_parent_route_batch_execute(
        config,
        db,
        plan_path=Path(plan_path),
        confirm_sha256=digest,
        approve_file_ids=ids,
        journal_path=Path(journal),   # was: journal=Path(journal)
    )
```

Nothing else in the call changed: the menu still reads the digest from the reviewed plan file,
still approves every planned file ID explicitly, still asks for the journal path (default
`musicvault_parent_route_222.jsonl`) and still requires the typed confirmation *before* the call.

## Menu ↔ command integration audit

Every interactive action was audited against the signature of the command it calls.

Method (now a permanent test, `tests/test_v2221_menu_integration.py`): parse
`musicvault/cli/menu.py` with `ast`, resolve every call name against the menu and
`musicvault.cli.commands` namespaces — including the lambdas inside `main_menu` — and bind the
call's positional count and keyword names with `inspect.signature(...).bind()`. Any keyword the
target does not accept, or any missing required argument, fails the test. The audit asserts that
every command imported by the menu is covered, so it cannot pass vacuously.

Result: **127 call sites, 42 distinct callees, 26 menu options** — all bind after the fix.

| Menu option | Action | Command (all bind) |
|---|---|---|
| 1 | Full library pass | `run_scan`, `run_hydrate(limit, max_mib, allow_full_download)`, `run_research(limit)`, `run_preview(limit)` |
| 2 | Research backlog | `run_research(limit)` |
| 3 | Acoustic analysis | `run_analyze_acoustic(limit, dry_run)` |
| 4 | Progress monitor | `run_progress(once, watch, interval, width, export_json)` |
| 5 | Key recovery plan | `run_key_recovery(scope)` |
| 6 | Key recovery research | `run_key_recovery(scope, limit, research)` |
| 7 | Key recovery apply | `run_key_recovery(scope, apply, approval_hash, journal)` |
| 8 | Manual key override | `run_key_override(file_id, key, note / clear / list_all)` |
| 9 | Key sync | `run_key_sync(apply, approval_hash, journal)` |
| 10 | Tracks column setup | `run_sheet_setup()` |
| 11 | Manual classification preview | `run_manual_classify()` |
| 12 | Machine suggestions preview | `run_suggestion_sync()` |
| 13 | Folder plan | `run_vault_folder_plan(scope)` |
| 14 | Create approved folders | `run_vault_folder_execute(plan_path, confirm_sha256, approve_folder_keys, journal)` |
| 15 | Whole-library audit | `run_library_audit(scope)` |
| 16 | Source reconciliation | `run_inventory_reconcile(sample_limit)` |
| 17 | Reliability diagnostics | `run_reliability()` |
| 18 | Provider registry | `run_providers()` |
| 19 | Status | `run_status()` |
| 20 | Verified backup | `run_backup(label)` |
| 21 | Credentials wizard | `run_setup_wizard()` |
| 22 | Isolated benchmark | `run_benchmark(sample_size)` |
| 23 | Metadata reconciliation | `run_metadata_report(scope)` |
| 24 | Parent organisation preview | `run_parent_route_batch_plan(scope, max_items, export_json)` |
| **25** | **Execute approved parent plan** | **`run_parent_route_batch_execute(plan_path, confirm_sha256, approve_file_ids, journal_path)` — corrected** |
| 26 | Confirm manual subgenre | `run_manual_subgenre_confirmation(file_ids, subgenre, apply, approval_hash, journal_path)` |

Findings:

1. **Option 25** — the reported `journal`/`journal_path` mismatch. Fixed.
2. **Option 14** — also passes `journal=`, but `run_vault_folder_execute` genuinely declares
   `journal`, so this was correct and is left untouched. The audit records it rather than
   "normalising" a working command API.
3. **Option 26** — already used `journal_path` and `approval_hash`; correct.
4. **Dead import** — `run_subgenre_sync` was imported by `menu.py` but no menu action reached it
   (the machine-subgenre command is CLI-only: `musicvault subgenre-sync`). The unused import is
   removed so the coverage assertion is exact; no CLI behaviour changed.

No other mismatch, missing argument or unreachable action was found.

## Regression tests added

`tests/test_v2221_menu_integration.py` (8 tests):

1. **Whole-menu signature audit** — every resolvable call in `menu.py` binds to the real target
   signature, and every command the menu imports is exercised by the audit.
2. **Contract pin** — `run_parent_route_batch_execute` accepts `journal_path` and not `journal`.
3. **Menu option 25 end-to-end** — answers the real `input()` prompts through the real `_ask` /
   `_confirm`, then runs the **real** command and the **real** executor with local Drive/Sheet
   fakes: the journal is created at the menu's default path, its kind/manifest ID/plan digest/
   per-item state and `local_membership` are asserted, the file is moved to the approved parent,
   the journal reports `applied`, `db.get_track()` read-back shows the new parent and
   `is_live_source=False`, no forbidden Drive call (create/delete) was attempted.
4. **Tampered digest through the menu** — the menu approves the digest it read from the file; a
   plan whose `plan_sha256` no longer matches its content is refused and nothing moves or is
   journalled.
5. **Declined confirmation** — answering `no` moves nothing and creates no journal.
6. **Signature-aware mock** — `create_autospec(run_parent_route_batch_execute)` rejects any
   unexpected keyword (so the v2.2.2 call fails here) and the exact call is asserted: plan path,
   exact digest, **every planned file ID**, and `journal_path`.
7. **Menu reachability** — option `25` in `main_menu` dispatches to the parent-route executor.
8. **Per-ID approval at the command layer** — an approval set that differs from the planned items
   is refused before any PATCH, with no journal written.

Mutation check: restoring `journal=Path(journal)` in `menu.py` makes 4 of these tests fail with the
production `TypeError`; the fix makes all 8 pass. The tests therefore fail on the shipped v2.2.2 code
and pass on this hotfix.

All Drive and Sheet interactions are in-memory fakes (`tests/test_v217_parent_route_batch.py`
fixtures): no Google client, no network, no live mutation.

## Release gates

| Gate | Result |
|---|---|
| Full regression suite | **945 passed, 0 failed** (169 s) — includes the 8 new tests |
| Compile all modules | `python -m compileall -q musicvault tests` clean |
| Version | `musicvault 2.2.2.1` (`__version__`, `setup.py`, `install.sh` banners agree) |
| Schema | 4 (no migration) |
| Routing protections | Digest binding, journal-before-attempt, one attempt per file, holds/deferred, 10/25 caps, reconciliation and rollback unchanged |
| Research progress / checkpoints | Untouched; no scan, hydration, research or re-plan on options 24–25 |
| Database contents / metadata decisions | Untouched; no migration, no rewrite, no classification-policy change |
| Production writes during development | None |
| Modified files | `musicvault/cli/menu.py` (one keyword + dead import), `musicvault/__init__.py`, `setup.py`, `install.sh` (version strings), `CHANGELOG.md`, `tests/test_stage1_installer.py` (version assertion), new `tests/test_v2221_menu_integration.py`, this report |

The suite was run in a clean Python 3.12 virtualenv with a static `ffmpeg` binary supplied by the
`imageio-ffmpeg` wheel (the two acoustic fixture tests in
`test_v206_acoustic_licensing_and_orchestration.py` need a real `ffmpeg`; CI installs it via
`apt-get`). `imageio-ffmpeg` is a verification-only tool in that environment — **no dependency was
added to `requirements.txt` or `setup.py`**.

## Installation / upgrade (Termux)

No dependency, configuration, authentication or migration step is required. Keep the existing
`.venv`, `ffmpeg` and `~/.config/musicvault/`.

```bash
cd /root/Music-Organiser-Google-Drive-.
git fetch origin
git checkout release/v2.2.2.1
git pull --ff-only origin release/v2.2.2.1

source .venv/bin/activate
python -m pip install --no-deps --no-build-isolation -e .   # refreshes the version string only
python -m musicvault --version    # must print 2.2.2.1
python -m musicvault status       # schema 4
```

`main` is not modified by this release; `release/v2.2.2.1` is a dedicated branch cut from the
v2.2.2 tree. Nothing is force-pushed and existing branches are not rewritten.

If you prefer to stay on your current checkout, the functional change is one line — replace
`journal=Path(journal)` with `journal_path=Path(journal)` in the
`run_parent_route_batch_execute(...)` call inside `_parent_route_execute` (`musicvault/cli/menu.py`).

## Resuming parent organisation from the menu

No previous scan, hydration or research is repeated: options 24 and 25 only read the plan file, the
live parent chain, the Vault folder map and the Tracks sheet.

```bash
python -m musicvault            # no subcommand opens the interactive menu
```

1. **25** — *Execute an approved parent plan*.
2. Enter the plan JSON path produced earlier (`parent_route_plan_222.json` by default). If you no
   longer have it, run **24** first (read-only) and review/export a new plan — that re-plans only,
   it does not rescan or re-research.
3. Accept or change the journal path (`musicvault_parent_route_222.jsonl`).
4. Type `yes` at *Move exactly these files to their approved parents now*.

Execution then revalidates every item immediately before its single PATCH (identity, parent chain,
Sheet authority, routing digest, destination folder), journals before the attempt, verifies the
exact destination by read-back, and commits local membership by file ID. Items whose evidence or
Sheet row changed since the plan are reported as stale/held and are **not** moved; an unknown
transport outcome is reconciled from the journal, never retried. Nothing is rescanned.

## Known issues and boundaries

1. **Only the interactive path was broken.** The CLI `parent-route-batch-execute` worked on v2.2.2.
2. **`subgenre-sync` remains CLI-only.** The menu has no action for it (it never did); only the dead
   import was removed. Adding a menu action would be a feature change and is not part of this
   hotfix.
3. **Production figures were not re-measured here.** This hotfix changes no planner, executor,
   policy or report logic, so the v2.2.2 acceptance figures stand.
4. **A stale plan stays stale.** If the Tracks sheet or Drive changed after the plan was approved,
   re-run option 24 and approve the new digest instead of retrying the old file.
