# Genotek GEDCOM Export

Small utility to export a Genotek tree into `export.ged`, keep resumable state, and download linked files into `files/`.

## Quick Start

1. Create local config:

   cp .genotek-export.example.json .genotek-export.json

2. Edit `.genotek-export.json` with real credentials.
  `patient_id` is optional when using username/password and defaults to the current account patient after login.
  If you run with an access token only, keep providing `patient_id` explicitly.

3. Run full export:

   make full

4. Result files:
- `export.ged`
- `files/.export-state/tree.json` (raw cached tree payload from Genotek API)
- `files/.export-state/state.json` (processed export state for resume and offline GEDCOM build)
- downloaded files in `files/`

## Common Commands

- Full pipeline (tree + comments + files + gedcom):

  make full

- Tree + comments only (refresh state, no GEDCOM, no downloads):

  make manifest

- Continue comments/files/GEDCOM after interruption:

  make resume

- Download from existing manifest only:

  make download-only

- Rebuild GEDCOM from cached state only (offline):

  make gedcom

- Force tree refresh from API and continue:

  make refresh

- Combined dry-run (dedup analysis + rename planning):

  make dedup-prepare

- Combined apply (dedup analysis + rename apply):

  make dedup-apply

## Notes

- State and resume metadata are stored in `files/.export-state/`.
- Combined prepare/apply plan is written to `files/.export-state/dedup_plan.json` and contains both `dedup` and `rename` sections.
- `make` targets run with `--no-prompt`; keep credentials in `.genotek-export.json`.
- Use `EXTRA_ARGS` to pass custom flags:

  make comments EXTRA_ARGS="--comments-start-index 1 --comments-end-index 20"
