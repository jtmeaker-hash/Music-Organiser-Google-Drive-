# MusicVault v2.2.0 — real-world key/BPM benchmark pack

This pack measures the 2.0.7 → 2.2.0 key change against independent reference labels. It is
**read-only**: `benchmark-key` reads two JSON exports and one CSV, performs no audio decode, no
network request, no database write and no tuning.

Nothing in this repository claims improved real-world accuracy. Synthetic fixtures in
`tests/test_v220_roadtrip.py` prove the tuning estimator and the conflict guards behave; they are not
evidence about real hardstyle/hardcore recordings. Until this pack is run on the device with
independently labelled tracks, accuracy is **unmeasured**.

## 1. Build the reference label set

Use exact Drive file IDs from the library, never fuzzy titles. One row per recording/edition; if a
track exists as both a radio edit and an extended mix, label each edition separately.

Template: [benchmark_reference_template.csv](benchmark_reference_template.csv)

Columns:

| Column | Required | Meaning |
| --- | --- | --- |
| `file_id` | yes | Exact Drive file ID from the Sheet/export |
| `expected_key` | one of key/BPM | Camelot (8A) or musical name (A minor) |
| `expected_bpm` | one of key/BPM | Integer or decimal BPM |
| `label_source` | strongly recommended | Who/what produced the label (e.g. "artist sheet", "vinyl sleeve", "independent DJ pool") |
| `edition` | optional | `extended_mix`, `radio_edit`, `bootleg`, `remaster` … |
| `notes` | optional | Ambiguity, key change, half-time feel |
| `genre` | optional | Used for per-genre reporting; not read by the scorer |

Rules:

- A label must be independent of MusicVault's own prediction. Do not copy the app's output, a
  provider tag, or GetSongBPM/AcousticBrainz values into `expected_key`.
- Leave `expected_key` blank when only BPM is known, and vice versa. A row with neither is rejected.
- Aim for at least 10–15 tracks per family so a single error does not dominate:
  Hardstyle, Rawstyle/Xtra Raw, Happy Hardcore, Hardcore, Uptempo, Frenchcore, plus controls
  (Techno, House, Drum & Bass, Dubstep).
- Keep a fixed denominator: the same `file_id` set must be used for the 2.0.7 and 2.2.0 runs.

## 2. Capture the 2.0.7 measurements (before upgrading)

On the current v2.1.7.3 installation, export what is already stored. No reanalysis:

```bash
musicvault validate --scope all --export-json /path/to/measurements_207.json
```

If the export does not include raw acoustic predictions for every labelled file, run a bounded
read-only acoustic pass for just those IDs:

```bash
musicvault analyze-acoustic --file-id <id> --file-id <id> ... --dry-run --export-json /path/to/pilot.json
```

The scorer reads `analyzer_version`, raw key/BPM, confidence and accepted confidence from
`results`. Keep the export untouched.

## 3. Capture the 2.2.0 measurements (candidate)

In the isolated v2.2.0 checkout, run the same selection and export:

```bash
musicvault analyze-acoustic --scope all --limit 0 --apply --journal /path/to/acoustic_220.jsonl
musicvault validate --scope all --export-json /path/to/measurements_220.json
```

BPM evidence from 2.0.7 remains valid, but the **key** path changed, so only key reanalysis is
required. Run it bounded and resumable; do not wipe `acoustic_analyses`.

## 4. Score both runs on the same references

```bash
musicvault benchmark-key \
  --labels /path/to/labels.csv \
  --measurements /path/to/measurements_207.json \
  --export-json /path/to/bench_207.json

musicvault benchmark-key \
  --labels /path/to/labels.csv \
  --measurements /path/to/measurements_220.json \
  --export-json /path/to/bench_220.json
```

Both invocations must report the same label count and the same measured-file intersection. If they
do not, stop and fix the selection before comparing.

## 5. Metrics to report

From each `bench_*.json`:

- **Key exact accuracy** — `key.raw_exact / key.key_measured` (exact Camelot only).
- **Accepted accuracy / wrong-accepted** — `key.accepted_exact`, `key.accepted_total`,
  `key.wrong_accepted`. This is the number that matters for live writes.
- **Confidence acceptance rate** — `accepted_total / key_measured` per confidence tier.
- **Error pattern** — `key.relations.relative`, `parallel`, `other` counts.
- **BPM exact / within 1 / octave errors** — `bpm.exact`, `bpm.within_1`, `bpm.octave_errors`.
- **Coverage** — measured / labelled, reported separately and never folded into accuracy.
- **Conflict rate** — from `musicvault key-recovery --export-json` on the same IDs:
  `counts.conflict / labelled` (sources disagree and were held, not applied).

Report every metric with its denominator and label provenance. A higher number on a different or
smaller denominator is not an improvement.

## 6. Acceptance thresholds for the release decision

Suggested, not automatic:

- No regression in accepted key accuracy on any genre family with at least 10 labels.
- Wrong-accepted keys must not increase.
- BPM octave errors must not increase; BPM evidence from 2.0.7 is explicitly preserved.
- Conflict rate may rise (the guard is working) but every conflict must be reviewed, not silenced.

If the labelled set is too small to support a claim, report the result as provisional and keep the
release decision on functional acceptance only.

## 7. What this pack does not do

- It does not download audio, call a provider or infer labels.
- It does not treat provider values or old predictions as ground truth.
- It does not prove correctness on genres with no labelled rows.
