# MusicVault Local v0.3.0 — Move Review & Approval (Owner Guide)

App `0.3.0-alpha.1` · Engine `2.2.8.1` (integrated with `release/v2.2.9-rc3`) · Schema `4` · Loopback `127.0.0.1` only · **Read-only by default** · **Release gate: HOLD until owner validation**

Candidate branch: `app/local-v0.3.0-move-review-candidate`

This candidate turns MusicVault Local into a phone-friendly human review and approval surface for the existing guarded parent routing engine (`master_parent` / `parent_route_batch`) — without creating a second routing engine, without changing `musicvault` package version (`2.2.8.1`) or `SCHEMA_VERSION = 4`, and without running autonomous live moves.

---

## 1. Install in Termux (Isolated Candidate)

Do **not** overwrite your existing `v0.2.0` checkout or production `.venv`:

```bash
git clone https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-.git ~/mv_local_v030
cd ~/mv_local_v030
git checkout app/local-v0.3.0-move-review-candidate

python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -e ".[local-app]"
```

Confirm versions before starting:

```bash
~/mv_local_v030/.venv/bin/musicvault-local --version
# MusicVault Local 0.3.0-alpha.1
```

---

## 2. Stage 1 Owner Validation — Preview & Persistent Review Against Snapshot (ZERO Live Moves)

First, create a read-only SQLite snapshot so production DB is untouched during preview validation:

```bash
python3 ~/mv_local_v030/tools/stage_a_snapshot.py backup \
  ~/.config/musicvault/musicvault.db \
  ~/mv_v030_preview_snapshot.db
```

Launch Move Review with **review writes enabled** (approvals, persistent rejections, deferrals, exports) and **live Drive moves DISABLED** on port `8873`:

```bash
~/mv_local_v030/.venv/bin/musicvault-local \
  --db ~/mv_v030_preview_snapshot.db \
  --config-dir ~/.config/musicvault \
  --export-dir ~/storage/downloads/MusicVault/v030_exports \
  --review-state ~/mv_v030_preview_review_state.json \
  --enable-review-writes \
  --port 8873
```

*(Optional: pass `--plan /path/to/master_parent_plan.json` to inspect a saved master pilot plan offline with full 101 + 32 + 774 partition visibility.)*

Open on your phone browser:

**`http://127.0.0.1:8873/`**

### Stage 1 Checklist (Zero Live Drive Mutations)
1. Tap the top-level **Move Review** tab. Verify the provenance strip shows exact-ID totals, reconciled partition counts, source mode, and last refresh time.
2. Search for `My Heart` or `Take Me High`, filter by proposed genre / route scope / confidence / missing folder, and sort/group by destination.
3. Select rows on page 1, switch to page 2, and confirm the selection count persists and explicitly notes off-page selections (`Checkbox selection is not authorization`).
4. Mark an incorrect proposal as **Mark Incorrect** (try both simple rejection with no reason and rejection with category/note). Restart the server and reload the page — confirm the rejection persists and shows `Blocked in Engine: YES`.
5. Test **Preview Manual Lock Correction** on the snapshot DB: verify the preview diff, `preview_hash`, and that confirming locks `USER_LOCKED` without touching Google Sheets and **without** auto-approving the new proposal.
6. Approve 2–4 correct items, open **Approved Queue**, and click **Build Fresh Execution Manifest** — confirm it stays in `preview_export_only` mode with zero Drive mutations and surfaces the exact CLI handoff.
7. Export a timestamped **Review Report (CSV/JSON)** and **Review Labels (JSON)** under **Execution & Exports**, and confirm download works cleanly.

---

## 3. Stage 2 Owner Validation — Controlled 1–4 Item Live Pilot (ONLY After Stage 1 Passes)

Only after you have verified Stage 1 on the phone and confirmed your rejections/corrections:

```bash
~/mv_local_v030/.venv/bin/musicvault-local \
  --db ~/.config/musicvault/musicvault.db \
  --config-dir ~/.config/musicvault \
  --export-dir ~/storage/downloads/MusicVault/v030_exports \
  --enable-live-moves \
  --port 8873
```

Open **`http://127.0.0.1:8873/`** → **Move Review**:
1. Tap **Refresh Live** (read-only live Drive + Sheets preflight).
2. Confirm every rejected proposal stays blocked (`REJECTED`) and cannot enter an execution manifest.
3. Approve **1–4** verified existing-destination tracks.
4. Open **Approved Queue**, set batch count `1–4`, tap **Build Fresh Execution Manifest**, inspect every `current_path → destination_path`, plan SHA-256, and policy flags. Leave missing-folder checkboxes unchecked unless explicitly approving folder creation.
5. Tick the confirmation checkbox and tap **Execute Approved Batch**.
6. Verify pre-execution SQLite backup (`integrity_check = ok`), real-time journal progress, read-back confirmation, updated Source/Vault counts, and exported journal + rollback manifest in `~/storage/downloads/MusicVault/v030_exports`.

---

## 4. Default Read-Only Mode

Omitting `--enable-review-writes` and `--enable-live-moves` starts in **strictly read-only mode** (HTTP `405` on all POST/PUT/PATCH/DELETE requests, identical to v0.2.0):

```bash
~/mv_local_v030/.venv/bin/musicvault-local \
  --db ~/.config/musicvault/musicvault.db \
  --config-dir ~/.config/musicvault \
  --port 8873
```

---

## 5. Rollback & Recovery

- **Process rollback (preview/review only):** Stop `musicvault-local` (`Ctrl+C`) and continue using `~/mv_local_v020` on port `8872` or `~/mv_local_v011` on port `8767`. Review state lives separately in `move_review_state.json`; removing or moving it restores unreviewed state without altering SQLite.
- **Drive move recovery (if a live move pilot ran):** A SQLite backup protects local DB state **only** — it does **not** undo Google Drive parent moves. Every live execution preserves exact `original_parents` in the journal (`mv_journal_*.json`) and exports a digest-bound rollback plan (`mv_rollback_*.json`), also viewable via **Rollback Preview** in **Execution & Exports** or via CLI:
  ```bash
  musicvault master-parent-rollback --manifest-id <MANIFEST_ID>
  ```
