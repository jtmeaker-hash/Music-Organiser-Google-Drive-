# Bounded BPM / Key Benchmark Plan

**Status:** plan + offline scoring harness (v2.1.3). The reference **audio and independent labels are
not present in the development workspace**, so the benchmark has still **not** been run there and key
accuracy remains unproven. The previous user-reference pilot reportedly measured **5/16 correct keys
and 16/16 BPM**; its exact IDs and label provenance must be recovered and verified before those
numbers are treated as evidence. No algorithm was changed to fit that small set, and v2.1.3 does not
change the analyzer (still 2.0.7).

## Offline scoring (v2.1.3)

`benchmark-key` scores measurements that already exist. It never downloads audio, contacts a provider
or writes to the database, and it never tunes a threshold.

```bash
musicvault benchmark-key --labels expected.csv --measurements /tmp/key_bench_run1.json \
  --export-json /tmp/key_bench_report.json --export-csv /tmp/key_bench_rows.csv
```

`expected.csv` must carry `file_id,expected_key` and should carry `expected_bpm` and `label_source`
(where the reference came from). Missing `label_source` marks the accuracy provisional. The
measurements file is any `analyze-acoustic --export-json`, or a `validate`/`diagnose` export whose
records contain `acoustic_evidence.raw_prediction`.

Output: coverage, raw exact key accuracy, accepted exact accuracy (only when an export supplies an
accepted key), wrong-accepted count, unresolved count, `relative_major_minor` /
`parallel_major_minor` / `other` error patterns, BPM exact / within-1 / octave errors, bytes and
runtime. A provider tag or a MusicVault prediction is never accepted as ground truth.

The `analyze-acoustic ... --dry-run` run below (16 MiB/file, 160 MiB total) produces the measurements;
scoring them is then pure offline. If the 16-ID manifest is unavailable, score only the three known
references and report a 3-track diagnostic.

## Purpose

Measure whether the first-party acoustic analyzer improves real reference recordings without
regressing BPM, and without a full-library reanalysis. This is a diagnostic benchmark, not a write
authorization and not proof of production readiness.

## Reference set

Use **16 exact stable file IDs** in `refs.txt` (one per line). The set is:

- the exact recordings from the earlier 16-track user-reference pilot (import those exact IDs from
  that pilot manifest; do not substitute similar titles or editions); plus
- these three named comparisons, resolved to exact IDs with `diagnose --name` (ambiguous names must
  fail, never be guessed):
  - Coone — Dum: reference **155 BPM / 1A**
  - Act of Rage — Living Fast: reference **158 BPM / 11A** (engine previously 12B)
  - Saving Light (Hixxy Remix): reference **170 BPM / 9A** (engine previously 10B)

If the earlier 16-ID manifest is unavailable, run only the three known references and report the
result as a 3-track diagnostic. Do **not** invent IDs or duplicate a recording to reach 16.

Create `expected.csv`:

```csv
file_id,expected_bpm,expected_key
<exact_id>,155,1A
<exact_id>,158,11A
<exact_id>,170,9A
```

References are user comparisons. They are never written to the database, Sheet or folder names.

## Preconditions

- v2.1.1 installed, active `.venv`, new verified backup already created.
- Google authentication valid for bounded Drive Range reads.
- No concurrent `analyze-acoustic`, `validate`, `process` or move run.
- The benchmark uses `--dry-run`, which analyzes on a disposable temporary DB snapshot: **0 production
  DB mutations**. Only capped audio Range reads occur.

Verify the exact IDs first (read-only, 0 network, 0 writes):

```bash
cd /root/Music-Organiser-Google-Drive-
. .venv/bin/activate
musicvault diagnose --ids-file refs.txt --export-json /tmp/key_bench_ids.json
```

The selection must report `known_selected=16`, `unknown_file_ids=[]`. Stop otherwise.

## Run

Budget: **160 MiB total** and **10 MiB per file** for 16 references. This is a hard cap, not a target.

```bash
cd /root/Music-Organiser-Google-Drive-
. .venv/bin/activate

FILE_ARGS=()
while IFS= read -r id; do
  [ -n "$id" ] && FILE_ARGS+=(--file-id "$id")
done < refs.txt

# Repeat the exact same command twice to measure stability.
for run in 1 2; do
  musicvault analyze-acoustic --scope all "${FILE_ARGS[@]}" \
    --limit 16 --max-mib 160 --max-file-mib 10 --force --dry-run --verbose \
    --export-json "/tmp/key_bench_run${run}.json" \
    --export-csv "/tmp/key_bench_run${run}.csv"
done
```

`--force` is required because the benchmark must re-measure, not reuse a stored row. `--dry-run`
keeps every write in the disposable snapshot. Do not use `--limit 0`, a full-library scan, or a real
(apply) run for this benchmark.

## Compare

`analyze-acoustic` CSV columns include `file_id`, `bpm_display`, `bpm_confidence`, `key`,
`key_confidence`, `status`, `analyzer_version`, `seconds_analyzed`, `bytes_transferred`.

```bash
python - <<'PY'
import csv

expected = {}
with open("expected.csv", newline="", encoding="utf-8") as fh:
    for row in csv.DictReader(fh):
        expected[row["file_id"]] = (float(row["expected_bpm"]), row["expected_key"].strip().upper())

for run in (1, 2):
    rows = {}
    with open(f"/tmp/key_bench_run{run}.csv", newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            rows[row["file_id"]] = row

    bpm_ok = key_ok = measured = 0
    for fid, (exp_bpm, exp_key) in expected.items():
        row = rows.get(fid)
        if not row or row.get("status") != "completed":
            continue
        measured += 1
        try:
            got_bpm = float(row.get("bpm_display") or row.get("raw_bpm") or 0)
        except ValueError:
            got_bpm = 0.0
        got_key = (row.get("key") or "").strip().upper()
        bpm_ok += abs(got_bpm - exp_bpm) <= 1.0
        key_ok += got_key == exp_key
        print(f"run{run} {fid}: bpm {got_bpm:g} vs {exp_bpm:g} | key {got_key or '-'} vs {exp_key}")

    print(f"run{run}: measured={measured}/{len(expected)} bpm_within_1={bpm_ok} key_exact={key_ok}")
PY
```

## Acceptance and interpretation

- **BPM:** at least 15/16 within ±1 BPM, and no new BPM regression on a reference that was previously
  correct.
- **Key:** report the exact count. A change is only a candidate improvement if it reaches at least
  11/16 on the same references **and** is stable across both runs. A single run that happens to reach
  a number is not enough.
- **Stability:** the two runs must agree on BPM within ±1 and key exactly for at least 14/16
  references. Disagreement is a confidence problem, not a tuning opportunity.
- **Generalization:** split the 16 references into 12 development and 4 held-out references before
  changing any threshold. A threshold tuned on all 16 and then "validated" on the same 16 is not
  evidence. Do not change the detector solely to fit these references.
- **Byte accounting:** report total MiB, per-file MiB, `range_requests`, and any
  `paused_budget_exhausted` flag. A run that pauses at the cap is incomplete, not a failure of the
  detector.
- **No production writes:** confirm the run used `--dry-run` and no production `acoustic_analyses` or
  `candidates` rows changed. The benchmark result is a measurement, not a validation verdict.

## What this benchmark cannot prove

It cannot prove library-wide key accuracy, cannot authorize a Sheet write or Drive move, and cannot
establish that an analyzer version is current for production evidence. Those still require a new
verified backup, the bounded exact-ID pilot, and explicit authorization.
