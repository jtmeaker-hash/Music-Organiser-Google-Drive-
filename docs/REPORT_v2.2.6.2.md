# MusicVault v2.2.6.2 — parent routing / execution parity hotfix

Follow-on to the v2.2.6.1 Sheet execution hotfix. Target branch `release/v2.2.6.2`, based on the
published v2.2.6.1 commit `531426e6938592746b19205c42aeed670a34632b` (verified on the remote). The
base of that commit is v2.2.6 `2ebf411b40e55ae117eaf61858899c6fe67c0331`; `main` stays at
`1c9499000e89a5f502452a2d9f4dcf382be50b4e`. No schema change, no database reset, no research or acoustic run, no live
Google read or write from this workspace, no folder creation, no bulk approval.

## Root cause of the preview / executor mismatch

Four separate defects produced a preview that the approved executor would not accept.

1. **Membership role vocabulary.** `run_parent_plan` chose the role with `membership.get("vault")`
   and then `membership.get("source")`. The database stores the Vault role as `destination`
   (`library_scope._ROLE_VAULT`). Every Vault-only record therefore fell through to `unknown`, and the
   source split was reported from a key that the database never writes.
2. **Destination fallback across roots.** `FolderInventory.resolve_in_roots` tries the other roots
   when the preferred root has no matching folder. That is correct for discovery and wrong for
   organisation: a source folder named `Happy Hardcore` could satisfy a Vault genre path, so the plan
   looked moveable while the executor had no existing Vault folder to move to.
3. **Ready did not mean executable.** The preview only proved the immediate parent. Identity, Sheet
   manual authority, routing eligibility, destination root membership and the executor's own parent
   allowlist were checked by a different planner. Two planners produced two answers for one ID.
4. **Nested Vault placement was flattened.** A file already inside `Vault/Hardstyle/Rawstyle` was
   "ready" to move to `Vault/Hardstyle`, because only ID equality was checked, not ancestry.

The recorded pilot hold `not_in_live_source` is explained by code, not guessed. The old
`parent-route-plan` looks the ID up in `drive.list_audio_children(source_folder_id)`, which lists
**direct** children only. Both pilot files have current parent `1Q9h_tngBtvy4tYcNEvIaBk9WvN9ugxGK`,
which is not the configured source root, so a direct listing can never return them. A nested file is
not outside the source tree. The hotfix does not use a direct listing for eligibility: it walks the
live parent chain to a configured root and reports `vault`, `source` or an explicit hold reason, with
the chain as evidence.

The live state of the two pilot IDs is still **not established here**. This workspace has no Google
credentials, so the new ancestry walk has not run against the real Drive.

## What changed

- `musicvault/core/library_scope.py`: one membership contract. `normalise_membership_role` and
  `membership_role_contract` map every stored spelling (`destination`, `vault`, `source`) onto
  `source` / `vault`, and return `unknown` or `conflict`. Overlap and two parents for one role are a
  conflict, never a preference.
- `musicvault/core/library_authority.py`: `load_membership_evidence` returns the normalised role,
  the stored parent IDs and the raw roles per exact file ID. A failed read is `unknown`.
- `musicvault/core/parent_planner.py`:
  - `destination_root_only` resolves the destination strictly inside the configured Vault root. No
    source folder can satisfy a missing Vault genre path.
  - `membership_role` input: `unknown` and `conflict` are `held_for_membership`.
  - a verified live chain that already contains the destination is `already_correctly_placed`
    (`placement=nested_under_destination`), so intentional sub-folders are preserved.
  - a verified parent whose live ancestry reaches no configured root is held, not moved.
  - `apply_execution_parity` demotes `ready_to_move` to `held_not_executable` with the executor's own
    reason and recomputes every count from the same proposals.
- `musicvault/cli/v225.py`:
  - `run_parent_plan` uses the canonical membership evidence, the Vault-only policy, one observed
    telemetry record instead of a second fixture benchmark, an exact-ID pilot filter, and the real
    guarded planner as the execution preflight for its ready IDs.
  - `_parent_verify` also walks the live parent chain and returns `origin`, `origin_reason` and the
    chain. It never treats an exhausted budget as success.
- `musicvault/cli/menu.py`: option 56 asks for a scope, a bounded verification budget and optional
  exact pilot IDs, prints membership and outcome counts, the executable digest and the Vault
  destination per item, and offers execution of exactly that plan. Approval defaults to NO.
- `musicvault/__main__.py`: `parent-plan` gains repeatable `--file-id` (max 25).
- Version 2.2.6.2 in `musicvault/__init__.py`, `setup.py`, `musicvault/cli/v225.py`, `install.sh`,
  `tests/test_stage1_installer.py`; CHANGELOG entry; this report.
- No change to Sheet batch behaviour, queue format, journal format, database schema or any existing
  command. `release/v2.2.6`, `main` and older releases are not modified.

## Execution path (one contract, same IDs)

1. Option 56 (or `parent-plan`) reads membership evidence and plans against the Vault root only.
2. For every `ready_to_move` ID it runs `build_parent_route_batch_plan` — the production planner in
   front of `execute_parent_route_batch_plan` — with the Tracks sheet snapshot. The accepted IDs
   become the executable plan; every other ready ID is `held_not_executable` with the planner's own
   reason (`not_in_live_source`, `manual_sheet_unavailable`, `held_missing_destination`, ...).
3. The menu shows the digest and the exact items. A YES runs `run_parent_route_batch_execute` with
   that digest, those file IDs and a journal. The executor revalidates identity, ancestry, Sheet
   authority, destination allowlist and the digest immediately before each single move, writes the
   journal before the attempt, reads the parents back, and never retries an unknown outcome.
4. A second preview after the moves sees `already_correctly_placed`; nothing is replayed.

## Tests

- New `tests/test_v2262_parent_execution_parity.py` (11 tests): stored `destination` role recognised
  as Vault; unknown/overlap/conflict held; source same-name folder never satisfies a Vault path;
  nested Vault no-op; parity demotion with the executor reason; unchecked parity holds every ready
  item; real option-56 entry point with the real guarded planner and executor — one source-to-Vault
  move and one within-Vault correction — plus a post-move no-op preview; an unread Sheet holds every
  ready ID and moves nothing; an ID outside both roots is held with `outside_configured_roots`; menu
  56 previews and defaults to no move.
- Related suites: 181 passed (`test_v226_execution`, `test_v225_workstreams`,
  `test_v225_rc2_integration`, `test_v217_parent_route_batch`, `test_v2261_execution_hotfix`,
  `test_stage1_installer`).
- Full suite result is reported in the release message. Two pre-existing failures need a working
  `ffmpeg` binary, which this image does not have; they fail identically before this change.
- `python -m musicvault parent-plan --help` lists `--file-id`. No live Google call was made.

## Not done / held

- The two pilot IDs (`1AbgDm-V0IU6Z6QnfuQ8UjpacW_HXiAVm`, `1QTJIxJCECms_Ih8xdGqJEloFGAma4Bip`) are not
  approved, not moved and not forced to pass. Their artist/recording and genre evidence still needs
  operator review.
- Folder creation for verified-missing Vault paths stays a separate, separately approved path. This
  hotfix reports `verified_missing` and never creates anything.
- No production benchmark. The old-order figure is labelled modelled; the request counts are the
  observed counts of the one run.
- Device verification (real Drive read-back, real journal, restart/resume, second bounded batch) is
  the operator's step.

## Operator steps after install of 2.2.6.2

1. Back up the database if the last backup is old. Do not rerun research or acoustics.
2. Run option 62 first to reconcile the earlier Sheet pilot under the v2.2.6.1 protocol.
3. Run option 56 with scope `all`, verification budget 25 and the two exact pilot IDs as a bounded
   preview. Confirm that each ID shows a Vault membership role, a real live parent, and a Vault
   destination path. If an ID is held, read the printed reason; do not widen the plan.
4. Approve only the printed digest, only if the items and destinations are correct. Execute once.
5. Confirm the Drive parent read-back and the journal entry. Then prove one second bounded batch and a
   restart/resume before any bulk run.
