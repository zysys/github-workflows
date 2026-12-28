"""72-hour upstream committer-time grace; not protection against forged timestamps."""

from __future__ import annotations

import base64
import os
import subprocess
import time
from pathlib import Path


class AssemblyError(RuntimeError):
    pass


class ReconciliationRequired(AssemblyError):
    """The mirror holds commits upstream lacks; reconciling it needs an owner decision."""

    def __init__(self, message: str, decision: dict):
        super().__init__(message)
        self.decision = decision


def failure_text(proc: subprocess.CompletedProcess[str]) -> str:
    return " | ".join(
        stream.strip() for stream in (proc.stderr, proc.stdout) if stream.strip()
    )


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=240,
    )
    if check and proc.returncode:
        raise AssemblyError(f"git {' '.join(args)}: {failure_text(proc)}")
    return proc


def origin_auth() -> list[str]:
    """`git -c` arguments that authenticate fetches from the repository's own origin.

    The workflow checks every clone out with `persist-credentials: false`, so a private
    repository's `origin` would refuse an anonymous fetch. The token comes from the
    environment (`GH_TOKEN`) and is used only for origin fetches, never for upstream.
    """
    token = os.environ.get("GH_TOKEN", "").strip()
    if not token:
        return []
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"]


def out(repo: Path, *args: str) -> str:
    return git(repo, *args).stdout.strip()


GRACE_SECONDS = 72 * 60 * 60


def gh(*args: str) -> str:
    proc = subprocess.run(
        ["gh", *args], capture_output=True, text=True, check=False, timeout=120
    )
    if proc.returncode:
        raise AssemblyError(f"gh {' '.join(args)}: {failure_text(proc)}")
    return proc.stdout.strip()


def upstream_graph(repo: Path, tips: list[str]) -> dict[str, int]:
    graph: dict[str, int] = {}
    for line in out(
        repo, "log", "--topo-order", "--reverse", "--format=%H %ct %P", *tips
    ).splitlines():
        sha, stamp, *parents = line.split()
        graph[sha] = max([int(stamp), *(graph[parent] for parent in parents)])
    return graph


def eligible_commit(repo: Path, tip: str, graph: dict[str, int], cutoff: int) -> str:
    for sha in out(repo, "rev-list", "--first-parent", tip).splitlines():
        if graph[sha] <= cutoff:
            return sha
    raise AssemblyError(
        "upstream quarantine: no commit has 72-hour-old complete ancestry"
    )


def sync_action(repo: Path, current: str, eligible: str) -> str:
    if out(repo, "rev-parse", current) == out(repo, "rev-parse", eligible):
        return "none"
    if (
        git(
            repo, "merge-base", "--is-ancestor", current, eligible, check=False
        ).returncode
        == 0
    ):
        return "fast_forward"
    if (
        git(
            repo, "merge-base", "--is-ancestor", eligible, current, check=False
        ).returncode
        == 0
    ):
        return "none"
    raise AssemblyError(
        "mirror diverged: move its commits to a topic branch; refusing to build"
    )


WORKFLOW_DIR = ".github/workflows/"


def workflow_changes(repo: Path, current: str, eligible: str) -> list[str]:
    """Workflow files the fast-forward would change.

    GitHub refuses a GITHUB_TOKEN ref update that touches them (403 "Resource not
    accessible by integration"), so the sync names them instead of failing opaquely.
    """
    return [
        path
        for path in out(
            repo, "diff", "--name-only", f"{current}...{eligible}", "--", WORKFLOW_DIR
        ).splitlines()
        if path
    ]


def observe_upstream(repo: Path, upstream: str) -> tuple[str, dict[str, int]]:
    branch = gh("api", f"repos/{upstream}", "--jq", ".default_branch")
    git(
        repo,
        "fetch",
        "--quiet",
        "--no-tags",
        f"https://github.com/{upstream}.git",
        "+refs/heads/*:refs/fork-upstream/*",
        "--prune",
    )
    tips = out(
        repo, "for-each-ref", "--format=%(objectname)", "refs/fork-upstream/"
    ).splitlines()
    tip = out(repo, "rev-parse", f"refs/fork-upstream/{branch}")
    return tip, upstream_graph(repo, tips)


def validate_upstream(
    repo: Path, plan: dict, graph: dict[str, int], cutoff: int
) -> None:
    for entry in [{"sha": plan["base"]}, *plan["branches"]]:
        for sha in out(repo, "rev-list", entry["sha"]).splitlines():
            if sha in graph and graph[sha] > cutoff:
                ready = time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime(graph[sha] + GRACE_SECONDS)
                )
                raise AssemblyError(
                    f"upstream quarantine: {sha} ancestry is too young; eligible at {ready}; rebase the carry onto the eligible base"
                )


def assembly_plan(repo: Path, plan: dict, upstream: str, *, pinned: bool) -> dict:
    tip, graph = observe_upstream(repo, upstream)
    cutoff = int(time.time()) - GRACE_SECONDS
    if (
        pinned
        and git(
            repo, "merge-base", "--is-ancestor", plan["base"], tip, check=False
        ).returncode
        != 0
    ):
        raise AssemblyError(
            f"pinned base {plan['base']} is not an ancestor of observed upstream tip {tip}"
        )
    if not pinned:
        if (
            git(
                repo, "merge-base", "--is-ancestor", plan["base"], tip, check=False
            ).returncode
            != 0
        ):
            raise AssemblyError("mirror diverged from upstream; refusing assembly")
        plan["base"] = eligible_commit(repo, tip, graph, cutoff)
    validate_upstream(repo, plan, graph, cutoff)
    return plan


def mirror_divergence(
    repo: Path, github_repo: str, mirror: str, upstream: str, tip: str, current: str
) -> dict:
    """The owner decision for a mirror branch that holds commits upstream lacks.

    A fast-forward-only mirror cannot heal its own divergence: every sync retries the
    same refusal until an owner either preserves those commits on a topic branch and
    resets the mirror, or reconciles the mirror by hand.
    """
    counts = out(
        repo, "rev-list", "--left-right", "--count", f"{tip}...{current}"
    ).split()
    behind, ahead = (int(value) for value in counts) if len(counts) == 2 else (0, 0)
    mirror_only: list[dict[str, str]] = []
    for line in out(
        repo,
        "rev-list",
        "--reverse",
        "--no-commit-header",
        "--format=%H %s",
        f"{tip}..{current}",
    ).splitlines():
        sha, _, subject = line.partition(" ")
        if sha:
            mirror_only.append({"sha": sha, "subject": subject})
    name = github_repo.split("/")[-1]
    return {
        "decision": "reconcile-mirror",
        "repo": github_repo,
        "mirror": mirror,
        "upstream": upstream,
        "mirrorHead": current,
        "upstreamHead": tip,
        "ahead": ahead,
        "behind": behind,
        "mirrorOnly": mirror_only,
        "options": [
            {
                "id": "preserve-and-reset",
                "description": (
                    f"preserve the mirror-only commits on a topic branch and reset {mirror} "
                    f"to upstream (`fork sync {name}` does both); then re-run this workflow"
                ),
            },
            {
                "id": "skip-mirror-sync",
                "description": (
                    f"leave {mirror} as it is and reconcile it by hand before the next release run"
                ),
            },
        ],
    }


def reconciliation_message(decision: dict) -> str:
    commits = ", ".join(entry["sha"][:12] for entry in decision["mirrorOnly"]) or "none"
    name = decision["repo"].split("/")[-1]
    return (
        f"mirror {decision['mirror']} diverged from upstream {decision['upstream']}: "
        f"{decision['ahead']} ahead, {decision['behind']} behind "
        f"(mirror-only commits: {commits}); owner decision required: preserve the mirror-only "
        f"commits on a topic branch and reset the mirror (`fork sync {name}`), or reconcile it "
        "by hand; stopped before assembly because a fast-forward-only sync cannot self-heal"
    )


def observe_tip(repo: Path, upstream: str) -> str:
    """Fetch upstream's default branch and return its tip commit."""
    branch = gh("api", f"repos/{upstream}", "--jq", ".default_branch")
    git(
        repo,
        "fetch",
        "--quiet",
        "--no-tags",
        f"https://github.com/{upstream}.git",
        f"+refs/heads/{branch}:refs/fork-upstream/{branch}",
    )
    return out(repo, "rev-parse", f"refs/fork-upstream/{branch}")


def preflight(repo: Path, github_repo: str, mirror: str, upstream: str = "") -> dict:
    """Compare the mirror with upstream before any sync or assembly.

    Returns a proceed decision when the mirror is equal to or strictly behind upstream and
    a structured reconciliation decision when it holds commits upstream lacks. The preflight
    never rewrites the mirror: a divergence is the owner's decision, not another retry.
    """
    parent = upstream or gh(
        "api", f"repos/{github_repo}", "--jq", ".parent.full_name // empty"
    )
    if not parent:
        raise AssemblyError("no upstream parent; refusing unverified sync")
    tip = observe_tip(repo, parent)
    current = gh(
        "api", f"repos/{github_repo}/git/ref/heads/{mirror}", "--jq", ".object.sha"
    )
    git(
        repo,
        *origin_auth(),
        "fetch",
        "--quiet",
        "--no-tags",
        "origin",
        f"refs/heads/{mirror}",
    )
    if (
        git(repo, "merge-base", "--is-ancestor", current, tip, check=False).returncode
        != 0
    ):
        return mirror_divergence(repo, github_repo, mirror, parent, tip, current)
    return {
        "decision": "proceed",
        "repo": github_repo,
        "mirror": mirror,
        "upstream": parent,
        "mirrorHead": current,
        "upstreamHead": tip,
    }


def sync(repo: Path, github_repo: str, mirror: str, upstream: str = "") -> dict:
    parent = upstream or gh(
        "api", f"repos/{github_repo}", "--jq", ".parent.full_name // empty"
    )
    if not parent:
        raise AssemblyError("no upstream parent; refusing unverified sync")
    tip, graph = observe_upstream(repo, parent)
    eligible = eligible_commit(repo, tip, graph, int(time.time()) - GRACE_SECONDS)
    current = gh(
        "api", f"repos/{github_repo}/git/ref/heads/{mirror}", "--jq", ".object.sha"
    )
    git(
        repo,
        *origin_auth(),
        "fetch",
        "--quiet",
        "--no-tags",
        "origin",
        f"refs/heads/{mirror}",
    )
    if (
        git(repo, "merge-base", "--is-ancestor", current, tip, check=False).returncode
        != 0
    ):
        decision = mirror_divergence(repo, github_repo, mirror, parent, tip, current)
        raise ReconciliationRequired(reconciliation_message(decision), decision)
    action = sync_action(repo, current, eligible)
    if action == "fast_forward":
        try:
            gh(
                "api",
                "--method",
                "PATCH",
                f"repos/{github_repo}/git/refs/heads/{mirror}",
                "-f",
                f"sha={eligible}",
                "-F",
                "force=false",
            )
        except AssemblyError as exc:
            if "HTTP 403" not in str(exc):
                raise
            workflows = workflow_changes(repo, current, eligible)
            if not workflows:
                raise
            if os.environ.get("FORK_DEFER_WORKFLOW_CROSSING") == "1":
                return {
                    "action": "deferred",
                    "base": eligible,
                    "workflows": workflows,
                    "detail": (
                        f"mirror fast-forward {current}..{eligible} changes "
                        f"{', '.join(workflows)}; the authorized sync owns this update"
                    ),
                }
            raise AssemblyError(
                f"{exc}; mirror fast-forward {current}..{eligible} changes "
                f"{', '.join(workflows)}. A 403 here is typically because GITHUB_TOKEN "
                "cannot hold the workflows permission, so a job token can't update a ref "
                "across these files. Run fork sync with an identity that may write workflow "
                "files (a GitHub App installation token or a fine-grained PAT with "
                "contents:write and workflows, stored once in its vault item), or press "
                "Sync fork on the mirror once, then re-run this workflow. Keep the eligible "
                "SHA and fast-forward-only policy"
            ) from exc
    return {
        "action": action,
        "base": eligible,
        "detail": f"72h upstream quarantine: eligible base {eligible}; mirror {current} ({action}); never rewound",
    }
