# research-pr-stats

Script to get metrics from GitHub for the number of PRs and pushes to PRs for a GitHub org
(or multiple orgs). Also tracks active developers per month.

Reports min, max, median, and mean on a monthly basis and for the full time window.

## Setup

```bash
uv sync
cp .env.example .env
# edit .env
```

### Credentials

**Option 1 — `.env` file:**

```text
GITHUB_TOKEN=ghp_...
```

**Option 2 — macOS Keychain** (leave `GITHUB_TOKEN` empty in `.env`):

```bash
python -c "import keyring; keyring.set_password('github-pr-stats', 'token', 'ghp_...')"
```

**Option 3 — 1Password** (requires the `op` CLI, signed in):

```bash
uv sync --extra onepassword
op item create --title github-pr-stats --category login password=ghp_...
```

Set `KEYRING_SERVICE` to the item title (`github-pr-stats` by default). The token must be in the
item's **Password** field. `onepassword-keyring` is automatically preferred over macOS Keychain
when installed.

`KEYRING_SERVICE` and `KEYRING_FIELD` are configurable in `.env` for all keyring backends.

The token needs `read:org` and `repo` scopes (classic), or Contents + Metadata read (fine-grained).

**Option 4 — GitHub App** (takes precedence over all token-based options when `GITHUB_APP_ID` is
set; the app must be installed on each org being queried):

```text
GITHUB_APP_ID=123456
GITHUB_APP_PRIVATE_KEY_PATH=/path/to/private-key.pem
# or paste the PEM inline: GITHUB_APP_PRIVATE_KEY=-----BEGIN RSA PRIVATE KEY-----...
```

Required app permissions: **Repository contents** (read), **Pull requests** (read),
**Members** (read). GitHub Apps have a higher rate limit (15,000 req/hr per installation)
than personal access tokens (5,000 req/hr), so consider raising `--calls-per-hour` accordingly.

## Usage

```bash
uv run pr_stats.py --orgs my-org                         # last 3 months
uv run pr_stats.py --orgs my-org another-org --months 6
uv run pr_stats.py --orgs my-org --include-archived      # include archived repos
uv run pr_stats.py --orgs my-org --calls-per-hour 2000   # stricter rate limit
uv run pr_stats.py --orgs my-org --checkpoint ''         # disable checkpointing
```

### Resuming interrupted runs

By default a checkpoint file is written after each repo completes, named `.pr_stats_<hash>.json`
where the hash is derived from `--orgs`, `--months`, and `--include-archived`. Re-running the same
command resumes automatically. The file is deleted on successful completion.

## Output

**Monthly table** — per calendar month:

| Column                        | Description                                   |
|-------------------------------|-----------------------------------------------|
| PRs                           | PRs opened that month                         |
| Total Pushes                  | Sum of pushes across all PRs                  |
| Pushes/PR Min/Max/Median/Mean | Distribution of pushes per PR                 |
| Active Devs                   | Unique developers who opened or reviewed a PR |
| Authors                       | Unique PR authors                             |
| Reviewers                     | Unique PR reviewers                           |

**Overall table** — across the full window, with min/max/median/mean across months and a
unique-total count for developer metrics.

## Linting

Markdown files must pass `markdownlint-cli2` before committing:

```bash
make lint-md
```
