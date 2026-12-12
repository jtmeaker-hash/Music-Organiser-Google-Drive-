# MusicVault Local v0.2.0 — owner install and acceptance checklist

App `0.2.0-alpha.1` · engine `2.2.8.1` · schema `4` · **strictly read-only** · localhost only

This candidate **adds views and metrics only**. It never writes to the database, Google Sheets or
Drive, never creates folders, never touches `.env`/`token.json`, and never starts or stops an engine
job. It does not change the engine version or schema.

Published branch: `app/local-v0.2.0-candidate`. Your v0.1.1 install on port 8767 is untouched.

> v0.2.0 is a **candidate**. Install it in a separate directory on a separate port and keep 8767
> running until you have checked it on the phone.

---

## 1. Install (Termux, isolated copy)

```bash
# 1. Fresh isolated checkout (never inside your running v0.1.1 directory)
git clone https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-.git ~/mv_local_v020
cd ~/mv_local_v020
git checkout app/local-v0.2.0-candidate

# 2. Isolated virtualenv (does not touch the CLI or your v0.1.1 venv)
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -e .
pip install -r musicvault/local_app/requirements-local-app.txt
```

Do **not** copy `.env` or `token.json` into this directory. The app reads only the SQLite database
and, optionally, the report directory.

## 2. Start on port 8872

```bash
~/mv_local_v020/.venv/bin/musicvault-local \
  --db ~/.config/musicvault/musicvault.db \
  --config-dir ~/.config/musicvault \
  --report-dir ~/mv_local_v020/docs \
  --port 8872
```

`--report-dir` is optional. It only enables the **Progress History** view: the app reads the dated
`benchmark_local_app_*.json` files in that directory. Without it, Progress History shows an explicit
“no report directory” state and nothing else changes.

Open **<http://127.0.0.1:8872/>** in Chrome on the phone. First load builds the library once; later
navigation is served from the same snapshot.

Flags: `--db` (required, existing DB, opened read-only), `--config-dir`, `--export-dir`,
`--report-dir`, `--host` (only `127.0.0.1` accepted), `--port`, `--demo-mode`, `--version`.

Check the build before you start:

```bash
~/mv_local_v020/.venv/bin/musicvault-local --version
# MusicVault Local 0.2.0-alpha.1
```

## 3. Measure the database is unchanged

```bash
sha256sum ~/.config/musicvault/musicvault.db   # record it
# ... use the app ...
sha256sum ~/.config/musicvault/musicvault.db   # must be identical
```

If an engine job writes during your test, the hash will change for that reason, not because of the
app. The app changes nothing.

---

## 4. Mobile acceptance checklist (8 steps)

1. **Dashboard loads.** Open the app. You see “Loading library snapshot…”, then KPI cards, the
   metadata-state table, placement bars, research/identity blocks and both charts. The badge says
   `app 0.2.0-alpha.1 · eng 2.2.8.1`, and the basis strip says **CURRENT LOCAL DB SNAPSHOT** with an
   as-of time.
2. **No false numbers.** “Written in Sheet” reads **unavailable**, not `0`. “Live preflight ready”
   reads **unavailable**, not `0`. There is no overall accuracy percentage anywhere.
3. **Filter and open a track.** Library → type a search, change placement/BPM/key/filters, page
   forward and back, tap one track. The detail sheet shows identity caveats (if any), per-field
   accepted vs durable vs lock, alternatives, and “Sheet value: not read”. Close it: your filters
   and page are still there.
4. **Reconciliation.** Field-row counts and distinct-track counts are shown separately. Buckets,
   field and confidence filters work; tapping a row opens the same track detail.
5. **Organisation.** Eleven tiles each show a numerator and a denominator; “correction needed”,
   “unknown placement” and “held” are separate. State chips filter the list. No move button exists.
6. **Progress History.** Files show capture time, denominator and scope. The cold-start series has
   points only where the definition and denominator match; a single point is labelled as a baseline.
   If you did not pass `--report-dir`, you get a clear empty state, not a fake chart.
7. **Activity.** With no engine job running you see “no live_progress directory” or “0 active” with
   an explicit reason — never invented activity. Start a CLI job in another Termux session: an active
   operation appears with stage and heartbeat. Rate and ETA show `unknown` until the engine measures
   them.
8. **Warm navigation and refresh.** Switch between all five tabs: each must appear in well under a
   second and never stay blank. Tap ↻: values refresh and the as-of time changes. Confirm no
   horizontal scrolling at your phone's width and that every button is easy to hit.

Report: first-load seconds, warm tab seconds, any blank panel, any layout overflow, and the two
database hashes.

## 5. Rollback

Stop the candidate with `Ctrl+C`, then start your unchanged v0.1.1 exactly as before:

```bash
~/mv_local_v011/.venv/bin/musicvault-local \
  --db ~/.config/musicvault/musicvault.db \
  --config-dir ~/.config/musicvault \
  --port 8767
```

If you still run v0.1.0 on 8765, use that directory and port instead. Nothing else has to be undone:
both versions are read-only, so rollback is only a process restart. You may delete `~/mv_local_v020`
afterwards.

## 6. Known limits of this candidate

- **No Android run was possible here.** Layout and timing on the phone are unverified; step 8 is the
  deciding measurement.
- Live Google Sheets cells and live Drive preflight are not read. Sheet values are shown only when
  the database already recorded one.
- v2.2.9 integration is provisional: RC2 is **not approved** and is not merged into this app.
- A track with no canonical membership row is not in the library scope at all, so “unknown
  membership” reads `0`; the app does not invent a location.
