#!/usr/bin/env python3
"""GitHub PR and push-to-PR statistics collector.

Usage:
    uv run pr_stats.py --orgs my-org another-org --months 3
"""

import argparse
import hashlib
import json
import logging
import os
import statistics
from collections import defaultdict
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import keyring
from dotenv import load_dotenv
from github import Auth, Github, GithubException, GithubIntegration, GithubRetry
from pyrate_limiter import Duration, Limiter, Rate
from rich import box
from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table
from tqdm import tqdm

CALLS_PER_HOUR_DEFAULT = 4000
CONCURRENCY_DEFAULT = 4

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    datefmt="[%X]",
    handlers=[RichHandler(show_path=False, rich_tracebacks=True)],
)
log = logging.getLogger("pr-stats")
console = Console()


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------

def get_github_token() -> str:
    """Return a GitHub personal access token from env or macOS Keychain.

    Checks GITHUB_TOKEN first; falls back to keyring.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT).
    Exits with an error message if no token is found.
    """
    token = os.getenv("GITHUB_TOKEN")
    if token:
        return token

    service = os.getenv("KEYRING_SERVICE", "github-pr-stats")
    account = os.getenv("KEYRING_ACCOUNT", "token")
    token = keyring.get_password(service, account)
    if token:
        return token

    raise SystemExit(
        "No GitHub token found.\n"
        "  Option 1: Set GITHUB_TOKEN in .env\n"
        "  Option 2: Store in macOS Keychain, then set KEYRING_SERVICE and KEYRING_ACCOUNT in .env\n"
        f"  Currently looking in keychain service={service!r}, account={account!r}\n"
        "  To store: python -c \"import keyring; keyring.set_password('github-pr-stats', 'myusername', 'ghp_...')\""
    )


def get_github_integration() -> GithubIntegration | None:
    """Return a GithubIntegration if GitHub App credentials are configured, else None."""
    app_id = os.getenv("GITHUB_APP_ID")
    if not app_id:
        return None

    private_key = os.getenv("GITHUB_APP_PRIVATE_KEY")
    if not private_key:
        key_path = os.getenv("GITHUB_APP_PRIVATE_KEY_PATH")
        if key_path:
            try:
                private_key = Path(key_path).read_text()
            except OSError as e:
                raise SystemExit(f"Cannot read GITHUB_APP_PRIVATE_KEY_PATH={key_path!r}: {e}") from e

    if not private_key:
        raise SystemExit(
            "GITHUB_APP_ID is set but no private key found.\n"
            "  Set GITHUB_APP_PRIVATE_KEY (PEM contents) or GITHUB_APP_PRIVATE_KEY_PATH (path to .pem file)."
        )

    return GithubIntegration(
        auth=Auth.AppAuth(int(app_id), private_key),
        per_page=100,
        retry=GithubRetry(),
    )


# ---------------------------------------------------------------------------
# Checkpoint helpers
# ---------------------------------------------------------------------------

def checkpoint_default(orgs: list[str], months: int, include_archived: bool) -> Path:
    """Return the default checkpoint path derived from a SHA-1 hash of the run parameters."""
    key = ",".join(sorted(orgs)) + f":{months}:{include_archived}"
    h = hashlib.sha1(key.encode()).hexdigest()[:8]
    return Path(f".pr_stats_{h}.json")


def checkpoint_load(path: Path, params: dict) -> tuple[dict, set[str]]:
    """Return (monthly, completed_repos) from checkpoint, or empty state on mismatch/missing."""
    if not path.exists():
        return {}, set()
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as e:
        log.warning("Ignoring unreadable checkpoint %s: %s", path, e)
        return {}, set()

    if data.get("params") != params:
        log.warning("Checkpoint params mismatch — starting fresh (delete %s to suppress)", path)
        return {}, set()

    monthly = {
        ym: {
            "pr_count": d["pr_count"],
            "push_counts": d["push_counts"],
            "authors": set(d.get("authors", [])),
            "reviewers": set(d.get("reviewers", [])),
        }
        for ym, d in data.get("monthly", {}).items()
    }
    completed: set[str] = set(data.get("completed_repos", []))
    log.info("Resuming from checkpoint %s — %d repo(s) already done", path, len(completed))
    return monthly, completed


def checkpoint_save(path: Path, params: dict, completed: set[str], monthly: dict) -> None:
    """Persist current collection state to a JSON checkpoint file.

    Sets are serialized as sorted lists so the file is valid JSON.
    Silently logs a warning if the file cannot be written.
    """
    data = {
        "params": params,
        "completed_repos": sorted(completed),
        "monthly": {
            ym: {
                "pr_count": d["pr_count"],
                "push_counts": d["push_counts"],
                "authors": sorted(d.get("authors", set())),
                "reviewers": sorted(d.get("reviewers", set())),
            }
            for ym, d in monthly.items()
        },
    }
    try:
        path.write_text(json.dumps(data, indent=2))
    except OSError as e:
        log.warning("Could not save checkpoint: %s", e)


# ---------------------------------------------------------------------------
# GitHub helpers
# ---------------------------------------------------------------------------

def since_date(months: int) -> datetime:
    """Return midnight UTC on the first day of the month that is `months` before the current month."""
    now = datetime.now(timezone.utc)
    month = now.month - months
    year = now.year
    while month <= 0:
        month += 12
        year -= 1
    return datetime(year, month, 1, tzinfo=timezone.utc)



def count_pushes(repo, pr_number: int) -> int:
    """Count distinct pushes to a PR using the timeline API.

    Consecutive 'committed' timeline events belong to the same push; each new group
    of committed events (separated by any other event) represents a separate push.
    Falls back to 1 if the timeline cannot be fetched.
    """
    pushes = 0
    in_push = False
    try:
        for event in repo.get_issue(pr_number).get_timeline():
            if event.event == "committed":
                if not in_push:
                    pushes += 1
                    in_push = True
            else:
                in_push = False
    except GithubException:
        pass
    return max(pushes, 1)


def get_reviewers(pr) -> set[str]:
    """Return the set of logins who submitted a review on the PR."""
    reviewers: set[str] = set()
    try:
        for review in pr.get_reviews():
            if review.user:
                reviewers.add(review.user.login)
    except GithubException:
        pass
    return reviewers


def _fetch_pr_data(repo, pr, limiter) -> tuple[str, int, str | None, set[str]]:
    """Fetch push count and reviewers for one PR; runs in a thread-pool worker.

    Returns (ym, push_count, author_login, reviewer_set).
    """
    ym = pr.created_at.strftime("%Y-%m")
    author = pr.user.login if pr.user else None
    limiter.try_acquire("github-api")
    pushes = count_pushes(repo, pr.number)
    limiter.try_acquire("github-api")
    reviewers = get_reviewers(pr)
    return ym, pushes, author, reviewers


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------

def collect(
    orgs: list[str],
    months: int,
    calls_per_hour: int,
    include_archived: bool = False,
    checkpoint_path: Path | None = None,
    progress_every: int = 0,
    concurrency: int = CONCURRENCY_DEFAULT,
) -> dict[str, dict]:
    """Collect PR and push statistics for the given orgs over the past `months` months.

    Walks every non-archived repo in each org (or all repos when include_archived is True),
    fetches PRs created after the since date, and for each PR records the push count and
    reviewer logins. Results are bucketed by YYYY-MM.

    Saves a checkpoint after each completed repo when checkpoint_path is provided.
    On KeyboardInterrupt the checkpoint is saved and the process exits with code 130.

    When progress_every > 0, prints incremental summary stats after every N completed repos.

    Returns a dict mapping YYYY-MM strings to dicts with keys:
        pr_count    (int)       — number of PRs opened that month
        push_counts (list[int]) — pushes per PR
        authors     (set[str])  — PR author logins
        reviewers   (set[str])  — reviewer logins
    """
    limiter = Limiter(Rate(calls_per_hour, Duration.HOUR))
    since = since_date(months)

    integration = get_github_integration()
    _token_g: Github | None = None
    if integration is None:
        _token_g = Github(auth=Auth.Token(get_github_token()), per_page=100, retry=GithubRetry())
        log.info("Authenticating with personal access token")
    else:
        log.info("Authenticating as GitHub App %s", os.getenv("GITHUB_APP_ID"))

    def github_for_org(org_name: str) -> Github:
        """Return a Github client scoped to the given org.

        With token auth, the same client is reused for all orgs.
        With GitHub App auth, a per-org installation client is obtained.
        """
        if _token_g is not None:
            return _token_g
        assert integration is not None
        installation = integration.get_org_installation(org_name)
        return integration.get_github_for_installation(installation.id)

    params = {"orgs": sorted(orgs), "months": months, "include_archived": include_archived}
    loaded_monthly, completed_repos = (
        checkpoint_load(checkpoint_path, params) if checkpoint_path else ({}, set())
    )

    monthly: dict[str, dict] = defaultdict(lambda: {"pr_count": 0, "push_counts": [], "authors": set(), "reviewers": set()})
    for ym, d in loaded_monthly.items():
        monthly[ym] = d
    repos_processed = 0

    for org_name in orgs:
        log.info("Fetching org: %s", org_name)
        try:
            g = github_for_org(org_name)
            org = g.get_organization(org_name)
        except GithubException as e:
            log.error("Failed to load org %s: %s", org_name, e)
            continue

        log.info("Loading repos for %s…", org_name)
        repos = [
            r for r in tqdm(org.get_repos(), desc=f"{org_name}: discovering repos", unit="repo", leave=False)
            if include_archived or not r.archived
        ]
        skipped = [r for r in repos if r.full_name in completed_repos]
        pending = [r for r in repos if r.full_name not in completed_repos]
        if skipped:
            log.info("Skipping %d already-completed repo(s) in %s", len(skipped), org_name)
        log.info("Found %d repo(s) to scan in %s", len(pending), org_name)

        try:
            for repo in tqdm(pending, desc=f"{org_name}: scanning repos", unit="repo"):
                pr_bar = tqdm(desc=f"  {repo.name}", unit="PR", leave=False)
                executor = ThreadPoolExecutor(max_workers=concurrency)
                try:
                    futures = {}
                    for pr in repo.get_pulls(state="all", sort="created", direction="desc"):
                        if pr.created_at < since:
                            break
                        futures[executor.submit(_fetch_pr_data, repo, pr, limiter)] = pr.number
                    for future in as_completed(futures):
                        try:
                            ym, pushes, author, reviewers = future.result()
                        except Exception as e:
                            log.error("%s: PR error — %s", repo.full_name, e)
                            continue
                        monthly[ym]["pr_count"] += 1
                        if author:
                            monthly[ym]["authors"].add(author)
                        monthly[ym]["push_counts"].append(pushes)
                        monthly[ym]["reviewers"].update(reviewers)
                        pr_bar.update(1)
                except GithubException as e:
                    log.error("%s: API error — %s", repo.full_name, e)
                except KeyboardInterrupt:
                    executor.shutdown(wait=False, cancel_futures=True)
                    raise
                finally:
                    executor.shutdown(wait=True, cancel_futures=False)
                    pr_bar.close()
                    if pr_bar.n:
                        log.info("  %s: %d PR(s) processed", repo.name, pr_bar.n)

                completed_repos.add(repo.full_name)
                repos_processed += 1
                if checkpoint_path:
                    checkpoint_save(checkpoint_path, params, completed_repos, monthly)
                if progress_every > 0 and repos_processed % progress_every == 0:
                    log.info("Progress update after %d repo(s):", repos_processed)
                    console.print()
                    print_monthly(monthly)
                    console.print()
                    print_overall(monthly, months)
                    console.print()

        except KeyboardInterrupt:
            if checkpoint_path:
                checkpoint_save(checkpoint_path, params, completed_repos, monthly)
                log.warning("Interrupted — progress saved to %s. Re-run with the same arguments to resume.", checkpoint_path)
            else:
                log.warning("Interrupted — no checkpoint configured, progress lost.")
            raise SystemExit(130)

    # Clean up checkpoint on successful completion
    if checkpoint_path and checkpoint_path.exists():
        checkpoint_path.unlink()
        log.info("Run complete — checkpoint %s removed", checkpoint_path)

    return dict(monthly)


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def stat_row(values: Sequence[int | float]) -> tuple[str, str, str, str, str, str]:
    """Return (min, max, median, mean, p75, p99) as formatted strings, or '-' for each if empty."""
    if not values:
        return "-", "-", "-", "-", "-", "-"
    sorted_vals = sorted(values)
    return (
        f"{min(values):.1f}",
        f"{max(values):.1f}",
        f"{statistics.median(values):.1f}",
        f"{statistics.mean(values):.1f}",
        f"{statistics.quantiles(sorted_vals, n=100)[74]:.1f}",
        f"{statistics.quantiles(sorted_vals, n=100)[98]:.1f}",
    )


def print_monthly(monthly: dict) -> None:
    """Print a rich table of per-month PR, push, and developer statistics to stdout."""
    table = Table(title="Monthly Statistics", box=box.MARKDOWN, title_justify="left")
    table.add_column("Month", style="bold")
    table.add_column("PRs", justify="right")
    table.add_column("Total Pushes", justify="right")
    table.add_column("Pushes/PR Min", justify="right")
    table.add_column("Pushes/PR Max", justify="right")
    table.add_column("Pushes/PR Median", justify="right")
    table.add_column("Pushes/PR Mean", justify="right")
    table.add_column("Active Devs", justify="right")
    table.add_column("Authors", justify="right")
    table.add_column("Reviewers", justify="right")

    for ym in sorted(monthly):
        d = monthly[ym]
        mn, mx, med, mean, *_ = stat_row(d["push_counts"])
        authors: set[str] = d.get("authors", set())
        reviewers: set[str] = d.get("reviewers", set())
        table.add_row(
            ym,
            str(d["pr_count"]),
            str(sum(d["push_counts"])),
            mn, mx, med, mean,
            str(len(authors | reviewers)),
            str(len(authors)),
            str(len(reviewers)),
        )

    console.print(table)


def print_overall(monthly: dict, months: int) -> None:
    """Print a rich table of aggregate statistics across the full time window to stdout.

    Shows total/unique counts alongside min/max/median/mean across months for PRs,
    pushes per PR, active developers, and PR authors.
    """
    all_pushes = [p for d in monthly.values() for p in d["push_counts"]]
    pr_counts = [d["pr_count"] for d in monthly.values()]
    monthly_active = [len(d.get("authors", set()) | d.get("reviewers", set())) for d in monthly.values()]
    monthly_authors = [len(d.get("authors", set())) for d in monthly.values()]


    table = Table(title=f"Overall Statistics (past {months} months)", box=box.MARKDOWN, title_justify="left")
    table.add_column("Metric", style="bold")
    table.add_column("Min", justify="right")
    table.add_column("Max", justify="right")
    table.add_column("Median", justify="right")
    table.add_column("Mean", justify="right")
    table.add_column("p75", justify="right")
    table.add_column("p99", justify="right")

    mn, mx, med, mean, p75, p99 = stat_row(pr_counts)
    table.add_row("PRs per month", mn, mx, med, mean, p75, p99)

    mn, mx, med, mean, p75, p99 = stat_row(all_pushes)
    table.add_row("Pushes per PR", mn, mx, med, mean, p75, p99)

    mn, mx, med, mean, p75, p99 = stat_row(monthly_active)
    table.add_row("Active devs per month", mn, mx, med, mean, p75, p99)

    mn, mx, med, mean, p75, p99 = stat_row(monthly_authors)
    table.add_row("PR authors per month", mn, mx, med, mean, p75, p99)

    console.print(table)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    """Parse CLI arguments, run collection, and print results."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--orgs", nargs="+", required=True, metavar="ORG", help="GitHub org name(s)")
    parser.add_argument("--months", type=int, default=3, metavar="N", help="Past months to analyze (default: 3)")
    parser.add_argument(
        "--calls-per-hour", type=int, default=CALLS_PER_HOUR_DEFAULT, metavar="N",
        help=f"Max GitHub API calls per hour (default: {CALLS_PER_HOUR_DEFAULT})",
    )
    parser.add_argument(
        "--include-archived", action="store_true", default=False,
        help="Include archived repositories (excluded by default)",
    )
    parser.add_argument(
        "--checkpoint", metavar="FILE", default=None,
        help="Checkpoint file for resuming interrupted runs (default: auto-named per params; pass '' to disable)",
    )
    parser.add_argument(
        "--progress-every", type=int, default=5, metavar="N",
        help="Print incremental summary stats after every N completed repos (default: 5; 0 disables)",
    )
    parser.add_argument(
        "--concurrency", type=int, default=CONCURRENCY_DEFAULT, metavar="N",
        help=f"Number of PRs to process concurrently (default: {CONCURRENCY_DEFAULT})",
    )
    args = parser.parse_args()

    if args.checkpoint == "":
        ckpt: Path | None = None
    elif args.checkpoint is None:
        ckpt = checkpoint_default(args.orgs, args.months, args.include_archived)
    else:
        ckpt = Path(args.checkpoint)

    monthly = collect(args.orgs, args.months, args.calls_per_hour, args.include_archived, ckpt, args.progress_every, args.concurrency)
    console.print()

    if not monthly:
        log.warning("No PRs found in the specified time range")
        return

    print_monthly(monthly)
    console.print()
    print_overall(monthly, args.months)


if __name__ == "__main__":
    main()
