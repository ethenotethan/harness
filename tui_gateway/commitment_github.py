"""Read bounded public GitHub evidence; never interpret PR prose or run tools."""
import json
import re
import time

import httpx

API_BASE = "https://api.github.com"
MAX_PULL_REQUESTS = 8
_PR = re.compile(r"https://github\.com/([a-zA-Z0-9-]{1,39})/([a-zA-Z0-9_.-]{1,100})/pull/([1-9][0-9]{0,9})/?")
_SHA = re.compile(r"[a-f0-9]{40}")


class EvidenceUnavailable(ValueError):
    """A complete, bound observation could not be obtained."""


def pull_url(url: str) -> str:
    match = _PR.fullmatch(url)
    if not match or match[2] in {".", ".."}:
        raise ValueError("expected a canonical GitHub pull request URL")
    return f"https://github.com/{match[1].lower()}/{match[2].lower()}/pull/{match[3]}"


def _read(client, path, deadline):
    if time.monotonic() >= deadline:
        raise EvidenceUnavailable("GitHub evidence deadline exceeded")
    with client.stream("GET", path) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes(chunk_size=8192):
            body.extend(chunk)
            if len(body) > 2_000_000 or time.monotonic() >= deadline:
                raise EvidenceUnavailable("GitHub evidence exceeds read limits")
    value = json.loads(body)
    if not isinstance(value, dict):
        raise EvidenceUnavailable("invalid GitHub evidence response")
    return value


def _check_state(body, sha):
    runs, total = body["check_runs"], body["total_count"]
    if type(total) is not int or not isinstance(runs, list) or len(runs) != total or total > 100:
        return "unknown"  # no complete bounded view; do not declare green
    if not runs:
        return "unknown"
    if any(run["head_sha"] != sha for run in runs):
        raise EvidenceUnavailable("GitHub check does not match the pull request head")
    completed = [r["conclusion"] for r in runs if r["status"] == "completed"]
    if any(c in {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"}
           for c in completed):
        return "failing"
    if len(completed) != total:
        return "pending"
    return "passing" if "success" in completed and all(c in {"success", "neutral", "skipped"} for c in completed) else "unknown"


def _observe(client, url, deadline):
    owner, repo, _, number = url.removeprefix("https://github.com/").split("/")
    prefix = f"/repos/{owner}/{repo}"
    pr = _read(client, f"{prefix}/pulls/{number}", deadline)
    sha, state, merged = pr["head"]["sha"], pr["state"], pr["merged"]
    if (pull_url(pr["html_url"]) != url or type(pr["number"]) is not int or pr["number"] != int(number)
            or not _SHA.fullmatch(sha) or state not in {"open", "closed"}
            or type(merged) is not bool or (merged and state != "closed")):
        raise EvidenceUnavailable("GitHub pull request identity or state mismatch")
    check_runs = _read(client, f"{prefix}/commits/{sha}/check-runs?per_page=100&filter=latest", deadline)
    return {"url": url, "head_sha": sha, "state": "merged" if merged else state,
            "checks": _check_state(check_runs, sha)}


def observe(pull_requests):
    deadline = time.monotonic() + 18
    try:
        with httpx.Client(base_url=API_BASE, timeout=4, trust_env=False, follow_redirects=False,
                          headers={"Accept": "application/vnd.github+json"}) as client:
            return [_observe(client, url, deadline) for url in pull_requests]
    except EvidenceUnavailable:
        raise
    except (httpx.HTTPError, ValueError, KeyError, TypeError, RecursionError) as exc:
        raise EvidenceUnavailable("GitHub pull request or check evidence unavailable") from exc


def next_step(observations):
    """Return a review recommendation, never completion evidence."""
    rules = (
        ("GitHub checks failed", "Investigate failing checks", lambda row: row["checks"] == "failing"),
        ("Pull requests closed without merge", "Review closed pull requests", lambda row: row["state"] == "closed"),
        ("GitHub checks not verified", "Verify checks for", lambda row: row["checks"] != "passing"),
        ("Pull requests still open", "Review open pull requests", lambda row: row["state"] == "open"),
    )
    for blocker, action, matches in rules:
        links = [row["url"] for row in observations if matches(row)]
        if links:
            return dict(blocker=blocker, next_action=f"{action}: {', '.join(links)}",
                        next_actor="user", status="needs_you")
    return dict(blocker=None, next_action="Review merged pull requests against the completion criteria",
                next_actor="user", status="needs_you")
