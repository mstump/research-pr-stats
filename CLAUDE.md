# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Purpose

A script to collect GitHub metrics for one or more organizations: PR counts, pushes per PR, and
active developers per month, with min/max/median/mean statistics broken down monthly and overall.

## Commands

```bash
# Install dependencies
uv sync

# Install with 1Password keyring support
uv sync --extra onepassword

# Run the script
uv run pr_stats.py --orgs my-org another-org --months 3

# Lint all markdown files
make lint-md
```

## Architecture

Single-file script ([pr_stats.py](pr_stats.py)). Key flow:

1. **Credentials** — two mutually exclusive auth paths, selected in `collect()` at startup:
   - **GitHub App** (preferred when `GITHUB_APP_ID` is set): `get_github_integration()` builds a
     `GithubIntegration` from `GITHUB_APP_ID` + PEM key (`GITHUB_APP_PRIVATE_KEY` inline or
     `GITHUB_APP_PRIVATE_KEY_PATH`). A per-org `Github` instance is obtained via
     `get_org_installation(org)` → `get_github_for_installation(id)`, allowing the script to span
     orgs with different installations. Rate limit: 15,000 req/hr per installation.
   - **Token** (fallback): `get_github_token()` checks `GITHUB_TOKEN` in `.env`, then the system
     keyring (`KEYRING_SERVICE`/`KEYRING_FIELD`). Supported keyring backends: macOS Keychain
     (built-in) and 1Password (`onepassword-keyring` optional extra, requires `op` CLI).
     Rate limit: 5,000 req/hr.
2. **Rate limiting** — `pyrate-limiter` (`Limiter(Rate(N, Duration.HOUR))`) throttles the two
   per-PR API calls (`count_pushes` and `get_reviewers`) via `limiter.try_acquire("github-api")`.
   `GithubRetry` handles transient errors and back-off on top of this.
3. **Collection** — `collect()` walks every non-archived repo in each org (configurable via
   `--include-archived`), pulls PRs created after the `since` date, and for each PR calls
   `count_pushes()` (issue events) and `get_reviewers()` (PR reviews). Monthly buckets track PR
   counts, push counts per PR, and author/reviewer login sets.
4. **Checkpointing** — after each fully-processed repo the state is written to a JSON checkpoint
   file (auto-named by SHA-1 of the run params). On `KeyboardInterrupt` the checkpoint is saved and
   the process exits 130. Re-running with identical args resumes automatically; the file is deleted
   on clean completion. Pass `--checkpoint ''` to disable.
5. **Aggregation** — stats are keyed by `YYYY-MM`. Monthly output shows pushes-per-PR stats and
   unique active-developer counts (authors ∪ reviewers); overall output adds cross-month
   min/max/median/mean and unique-total counts.
6. **Output** — `rich` tables to stdout; `rich` logging (INFO/WARNING/ERROR with timestamps) and
   `tqdm` progress bars to stderr.

## CLI flags

| Flag | Default | Purpose |
| --- | --- | --- |
| `--orgs` | required | One or more GitHub org names |
| `--months N` | 3 | How far back to look |
| `--calls-per-hour N` | 4000 | API rate cap (token: 5k/hr; app: 15k/hr per installation) |
| `--include-archived` | off | Include archived repos |
| `--checkpoint FILE` | auto | Checkpoint path; `''` disables |

## Rules

- All modifications to markdown files (`.md`) must pass `make lint-md` (uses `markdownlint-cli2`
  with config in `.markdownlint.json`) before committing.
- `CLAUDE.md` and `README.md` must be kept in sync with project state — update both when adding
  features, changing commands, or altering the architecture.
