# MusicVault v2.2.7 — Owner Gate Checklist (Gates 2–4)

Status: **Gate 1 (offline) verified. Gates 2, 3 and 4 are NOT authorized.**
This file gives the exact commands for each live gate. No agent runs them. Each gate needs
your separate, explicit approval of the exact digest printed by the preview step.

All command names and flags below were checked against the v2.2.7 candidate
(`musicvault --help`, `sheet-batches --help`, `parent-route-batch-plan --help`,
`parent-route-batch-execute --help`, `backup --help`, `status --help`).
Nothing here is guessed.

## 0. Before any gate

Use the authoritative virtualenv binary only. Do not use `/usr/local/bin/musicvault`
(stale 2.1.7.3) or the outer Termux binary (stale 2.0.0).

```bash
cd /root/Music-Organiser-Google-Drive-
git fetch origin --tags
git checkout v2.2.7
.venv/bin/pip install --no-build-isolation --no-deps -e .
.venv/bin/musicvault backup --label pre_gate2
cd /tmp && /root/Music-Organiser-Google-Drive-/.venv/bin/musicvault --version
```

Expected: `musicvault 2.2.7`. Then return to the repo directory:

```bash
cd /root/Music-Organiser-Google-Drive-
.venv/bin/musicvault status --export-json /sdcard/Download/MusicVault/Exports/status_pre_gate2.json
```

Stop if `status` reports a schema version other than `4`, a missing Google credential, or a
`DRY_RUN` value you did not set.

## 1. Gate 2 — Sheet pilot, 2 rows / 3 cells

Goal: write exactly 3 cleared metadata cells in 2 rows, verify 3/3 by read-back, cause
0 unrelated writes, and prove a repeat run writes 0.

Step 1 — prepare (read-only; no write):

```bash
.venv/bin/musicvault sheet-batches --action prepare --scope source \
  --file-id <ID_A> --file-id <ID_B> --tab Tracks --export
```

Record from the output:

- `Queue digest` (the exact `queue_sha256`),
- `Queue file` path,
- the batch id that holds your two IDs (for example `b001`).

Step 2 — review the exact cells (read-only):

```bash
.venv/bin/musicvault sheet-batches --action preview \
  --queue-path <QUEUE_FILE> --batch-id <BATCH_ID>
```

Stop unless every printed change shows a non-empty `evidence=` value and the totals are
exactly 3 cells in 2 rows. A `[!] no provenance` line means: do not approve.

Step 3 — approve one named batch:

```bash
.venv/bin/musicvault sheet-batches --action approve \
  --queue-path <QUEUE_FILE> --confirm-sha256 <QUEUE_DIGEST> --batch-id <BATCH_ID>
```

Step 4 — execute (this is the only write step):

```bash
.venv/bin/musicvault sheet-batches --action run \
  --queue-path <QUEUE_FILE> --batch-id <BATCH_ID> --tab Tracks
```

Pass conditions: 3/3 cells verified, 0 mismatched, 0 unrelated cells written.
If the batch is held, the output names the reason; export diagnostics are written
automatically. Do not retry.

Step 5 — prove idempotence (no write):

```bash
.venv/bin/musicvault sheet-batches --action run \
  --queue-path <QUEUE_FILE> --batch-id <BATCH_ID> --tab Tracks
.venv/bin/musicvault sheet-batches --action reconcile \
  --queue-path <QUEUE_FILE> --tab Tracks
```

Expected: the second run reports the batch as already verified and writes 0 cells; reconcile
shows the queue totals add up with 0 uncertain rows.

If an outcome is uncertain, use the read-only recovery report and stop:

```bash
.venv/bin/musicvault sheet-batches --action recover \
  --queue-path <QUEUE_FILE> --batch-id <BATCH_ID> --tab Tracks
```

A `not_written` decision does not approve a retry. A retry needs a fresh prepare, review and
approval of a new digest.

## 2. Gate 3 — bounded Sheet bulk (<=25 rows per batch)

Only after Gate 2 passes. Prepare a fresh queue and approve one batch at a time. Never
approve a whole queue.

```bash
.venv/bin/musicvault sheet-batches --action prepare --scope all \
  --max-rows 25 --tab Tracks --export
.venv/bin/musicvault sheet-batches --action preview --queue-path <QUEUE_FILE> --batch-id <BATCH_ID>
.venv/bin/musicvault sheet-batches --action approve \
  --queue-path <QUEUE_FILE> --confirm-sha256 <QUEUE_DIGEST> --batch-id <BATCH_ID>
.venv/bin/musicvault sheet-batches --action run --queue-path <QUEUE_FILE> --batch-id <BATCH_ID>
.venv/bin/musicvault sheet-batches --action reconcile --queue-path <QUEUE_FILE>
```

Spot-check five rows in the live Sheet. Halt on any uncertain or mismatched cell. The
`--max-rows` value is bounded to 1–25 by the CLI.

## 3. Gate 4 — Vault parent moves (independent of Sheet gates)

Gate 4 needs its own approval. It does not require Gate 2 or Gate 3.

Step 1 — plan 2–5 exact tracks (read-only; nothing moves):

```bash
.venv/bin/musicvault parent-route-batch-plan --scope source \
  --file-id <ID_1> --file-id <ID_2> --max-items 5 \
  --export-json /sdcard/Download/MusicVault/Exports/parent_pilot_v227.json
```

The plan prints its exact digest. Ready IDs must equal your requested IDs. A held ID with
`requires_live_verification`, an unknown destination, or a disabled-provider-only route is a
stop. Existing Vault folders are reused; `Pop` maps to `Pop & Alternative` and `Hip-Hop` maps
to `Hip-Hop & Rap`. No folder is created by this command.

Step 2 — approve and execute the exact plan:

```bash
.venv/bin/musicvault parent-route-batch-execute \
  --plan /sdcard/Download/MusicVault/Exports/parent_pilot_v227.json \
  --confirm-sha256 <PLAN_DIGEST> \
  --approve-file-id <ID_1> --approve-file-id <ID_2> \
  --journal /sdcard/Download/MusicVault/Exports/parent_pilot_v227_journal.json
```

Pass conditions: each file shows the exact intended Vault parent and stays in the Vault root,
and every item is verified by read-back. A repeat of the same command with the same plan must
report 0 moves.

Step 3 — missing folders. If the plan reports a verified-missing folder (for example `Trance`,
`Electro`, `Soul`, `Happy Hardcore`), stop. Folder creation is a separate approval and is not
part of this gate.

## 4. Stop conditions (all gates)

- Any digest, plan or preview you did not personally read.
- Any cell with empty provenance, a formula, or a protected range.
- Any read-back mismatch, unknown result, or "uncertain" state.
- Any queue or plan prepared by an older version (`incompatible_legacy_queue`).
- Any request to approve more than 25 rows or more than 5 move IDs in one step.

## 5. Read-only evidence to keep for review

```bash
.venv/bin/musicvault status --export-json /sdcard/Download/MusicVault/Exports/status_post.json
.venv/bin/musicvault sheet-field-plan --scope all --limit 30
.venv/bin/musicvault reliability --scope all
```

These three commands write nothing. Keep the JSON files with the queue, approval, recovery and
journal artifacts so a reviewer can compare before and after.
