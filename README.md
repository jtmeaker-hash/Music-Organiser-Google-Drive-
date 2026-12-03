# MusicVault

MusicVault is a Python command-line tool for organising a DJ library stored in **Google Drive** and indexed in **Google Sheets**. It runs on Linux and on Android through **Termux with Debian PRoot**. It helps you identify the right recording, verify genre, subgenre, BPM and key, and preview where tracks should go before changing anything in Drive.

> **Project status:** This branch is the project landing page. The CLI lives on [the development branch](https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-/tree/freebuff/v2080-progress). The most recent build confirmed in Termux is [v2.0.9](https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-/tree/b0bc79a1bd2dc0475fe9fbfe97c072e3397037ac). The v2.1.0 metadata and recovery work is still in development. v2.0.9 has been exercised in a small mixed-folder trial, not a full-library rollout.

## What it does

- Inventories both **Unsorted** and **Vault** using Google Drive file IDs, so similarly named mixes and edits remain distinct.
- Reads audio tags, researches recording metadata, and uses bounded acoustic analysis for BPM and key where needed.
- Tracks confidence and where each value came from. An imported tag, folder name, or artist hint is not enough on its own to verify a recording's metadata.
- Shows what is verified, pending, or held for review. A completed lookup does not mean every metadata field is resolved.
- Previews proposed Sheets updates and Drive moves separately. The sorting goal is to use a reliable parent genre when safe, flag unresolved subgenres for follow-up, and hold disputed parent genres.

## Getting started

Use the [v2.0.9 source tree](https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-/tree/b0bc79a1bd2dc0475fe9fbfe97c072e3397037ac) for the field-tested baseline, or the [development branch](https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-/tree/freebuff/v2080-progress) to follow ongoing work. The CLI is not installed from `main`. See the [Termux setup notes](https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-/blob/b0bc79a1bd2dc0475fe9fbfe97c072e3397037ac/docs/V203_TERMUX.md) for Debian PRoot prerequisites; those notes cover an older upgrade, so use the commands below for your first diagnostics on v2.0.9.

From an installed and configured MusicVault environment:

```bash
musicvault --version
musicvault status
musicvault research-status --scope library
musicvault validate --dry-run --scope library --limit 10
```

These commands check the local setup and show the current plan. The validation dry run does not call providers, download audio, or write to the database. Ordinary `research` is source-only; unified `validate` can plan for both folders. Removing `--dry-run` runs a real validation batch that may call providers, read audio from Drive, and save local checkpoints. A limit of `0` means all pending tracks, not zero tracks.

## Working safely

1. Stop active jobs and make a verified database backup before a production upgrade or live trial.
2. Start with a dry run and inspect the report. Keep the first live trial small before increasing the batch size.
3. Use `move-plan` and `sheets-sync` for previews. File moves and approval-gated Sheet updates use separate, explicitly approved operations. Validation itself does neither.
4. Keep OAuth tokens, API keys, configuration secrets, and live database backups out of Git.

## Known issues in v2.0.9

- **Subgenre and routing:** The first ten-track Termux trial matched all ten recordings, but none passed full metadata verification. All ten lacked a verified subgenre. HDRR can yield artist-level hints that need independent recording-level support. A parent-folder routing preview is a separate check; the trial did not test or authorize moves.
- **Acoustic scheduling:** Older analyses were marked current in the trial, so the validator did not schedule new acoustic work even though four keys were still missing. The earlier reference pilot also showed that musical-key accuracy needs more work.
- **Incomplete metadata after research:** Nine tracks moved to partial review and one stayed pending. Terminal research does not guarantee the missing fields are resolved or that another recovery step is queued.
- **Provider diagnostics:** The trial export could not tell whether individual provider results were fresh, cached, or held during resolution. Do not infer provider reliability from a single batch.
- **Rollout:** This is a small-batch development build. Full-library reliability and the one-button workflow are not yet verified.

See the [changelog](https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-/blob/b0bc79a1bd2dc0475fe9fbfe97c072e3397037ac/CHANGELOG.md) for version history.

## Data sources and acknowledgements

MusicVault uses these data sources where configured and permitted. A listed provider is not necessarily enabled, and catalogue data may be incomplete.

- [MusicBrainz](https://musicbrainz.org/doc/MusicBrainz_API): recording and release metadata.
- [Discogs](https://www.discogs.com/developers): releases, styles, genres and labels.
- [Hard Dance Release Radar (HDRR)](https://www.hdrr.info/): hard-dance release references and classification hints.
- [AudioMeta](https://audiometa.io/): track metadata, BPM and musical key.
- [SonoVault](https://sonovault.now/): track metadata and audio features, subject to configuration and provider policy.
- [Wikidata](https://www.wikidata.org/wiki/Wikidata:Data_access): supplementary catalogue and genre context.
- [GetSongBPM](https://getsongbpm.com/): BPM and musical-key metadata credit from the original project.
