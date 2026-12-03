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

## Current development focus

The v2.0.9 trial confirmed that research can run across both folders. Reliable subgenre resolution, recovery of missing fields, and acoustic reanalysis scheduling are still being tested. The goal is a repeatable workflow that sorts confidently matched tracks and leaves a clear review list for the rest.

See the [changelog](https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-/blob/b0bc79a1bd2dc0475fe9fbfe97c072e3397037ac/CHANGELOG.md) for version history.

## Data sources and acknowledgements

MusicVault uses external music metadata providers to help identify recordings and evaluate track metadata. Provider availability and permitted uses vary.

- [GetSongBPM](https://getsongbpm.com/) is credited for BPM and musical-key metadata in the original project.
