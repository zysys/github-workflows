#!/usr/bin/env python3
"""Assemble a fork build: the fork's mirror branch (upstream's default branch, fast-forwarded
daily) plus the topic branches listed in `.fork/branches`, merged in order, with conflict
resolutions replayed from a committed rerere cache.

One script owns the merge rules for both sides: the reusable `fork.yml` workflow runs it in
CI and the local `fork` tool runs it to reproduce and resolve a conflict.

    fork.py assemble --repo DIR --branches FILE [--base-branch main] [--rr-cache DIR] [--fetch]
                     [--plan PLAN.json] [--keep-conflict] [--out OUT.json]
    fork.py record --repo DIR --rr-cache DIR

`assemble` prints (and writes to --out) one JSON object:
    {"status": "ok", "base": sha, "head": sha, "tree": sha,
     "branches": [{"name", "sha", "state": "merged"|"in_base"}], "warnings": [...]}
or, exit 3, {"status": "conflict", "branch", "files": [...], ...}.

Merge commits use a fixed identity and the base commit's date, so every runner that
assembles the same plan produces the same head SHA.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
from pathlib import Path

IDENTITY = ("fork-assemble", "fork-assemble@users.noreply.github.com")
EXIT_CONFLICT = 3
GENERATORS_PATH = ".fork/generators"
MERGERS_PATH = ".fork/mergers"
MERGER_ATTRIBUTES_BEGIN = "# fork-assemble mergers: begin"
MERGER_ATTRIBUTES_END = "# fork-assemble mergers: end"
# Characters that would change a gitattributes pattern's meaning or split it.
MERGER_PATH_UNSAFE = re.compile(r"[\s*?\[\]\\\"!]")
GENERATORS_COMMIT = "chore(fork): regenerate generated artifacts"
GENERATOR_TIMEOUT_SECONDS = 3600
# The same merge on every machine: no hooks, no signing, one conflict style (rerere keys
# recorded resolutions on the conflict text), rerere on.
GIT_CONFIG = [
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "merge.conflictStyle=merge",
    "-c",
    "rerere.enabled=true",
    "-c",
    "rerere.autoupdate=true",
]
EXIT_USAGE = 2


class AssemblyError(RuntimeError):
    pass


def git(
    repo: Path, *args: str, env: dict[str, str] | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo), *GIT_CONFIG, *args],
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
        check=False,
    )
    if check and proc.returncode != 0:
        raise AssemblyError(
            f"git {' '.join(args)} failed ({proc.returncode}): {failure_text(proc)}"
        )
    return proc


def failure_text(proc: subprocess.CompletedProcess[str]) -> str:
    """Why a git command failed. `git commit` and `git merge` explain themselves on stdout."""
    return " | ".join(
        stream.strip() for stream in (proc.stderr, proc.stdout) if stream.strip()
    )


def out(repo: Path, *args: str) -> str:
    return git(repo, *args).stdout.strip()


def read_branch_list(path: Path) -> list[str]:
    """One branch per line; blank lines and `#` comments are ignored; duplicates are an error."""
    names: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line in names:
            raise AssemblyError(f"{path}: branch {line} is listed twice")
        names.append(line)
    return names


def config_manifest(repo: Path, manifest_path: str) -> str:
    """Read optional config from origin/fork, never from a carried topic's tree."""
    ref = "refs/remotes/origin/fork"
    if git(repo, "rev-parse", "--verify", "--quiet", ref, check=False).returncode:
        return ""
    if not out(repo, "ls-tree", "--name-only", ref, "--", manifest_path):
        return ""
    return git(repo, "show", f"{ref}:{manifest_path}").stdout


def generator_manifest(repo: Path) -> str:
    return config_manifest(repo, GENERATORS_PATH)


def merger_manifest(repo: Path) -> str:
    return config_manifest(repo, MERGERS_PATH)


def declared_generators(text: str) -> list[tuple[str, str, list[str]]]:
    """Tab-separated cwd, shell command, and one or more literal output paths."""
    generators = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0]
        if not line.strip():
            continue
        fields = [field.strip() for field in line.split("\t")]
        if len(fields) < 3 or not fields[1]:
            raise AssemblyError(
                f"{GENERATORS_PATH}:{number}: expected cwd, command, and output paths separated by tabs"
            )
        cwd, command, *paths = fields
        for index, name in enumerate([cwd, *paths]):
            path = Path(name)
            if (
                not name
                or path.is_absolute()
                or ".." in path.parts
                or ".git" in path.parts
                or (index > 0 and path == Path("."))
            ):
                raise AssemblyError(
                    f"{GENERATORS_PATH}:{number}: unsafe repository path {name!r}"
                )
        generators.append(
            (str(Path(cwd)), command, [str(Path(path)) for path in paths])
        )
    return generators


def declared_mergers(text: str) -> list[tuple[str, str]]:
    """Tab-separated repository path and shell command. Only whole-line `#` comments are
    ignored, so a command may contain `#`."""
    mergers: list[tuple[str, str]] = []
    for number, raw in enumerate(text.splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        fields = [field.strip() for field in raw.split("\t")]
        if len(fields) != 2 or not fields[1]:
            raise AssemblyError(
                f"{MERGERS_PATH}:{number}: expected a path and a command separated by one tab"
            )
        name, command = fields
        path = Path(name)
        if (
            not name
            or path.is_absolute()
            or ".." in path.parts
            or ".git" in path.parts
            or path == Path(".")
            or name.endswith("/")
            or MERGER_PATH_UNSAFE.search(name)
        ):
            raise AssemblyError(
                f"{MERGERS_PATH}:{number}: unsafe repository path {name!r}"
            )
        if any(str(path) == known for known, _ in mergers):
            raise AssemblyError(
                f"{MERGERS_PATH}:{number}: duplicate merger for {name!r}"
            )
        mergers.append((str(path), command))
    return mergers


def merger_config(mergers: list[tuple[str, str]]) -> list[str]:
    """`git -c` arguments defining one merge driver per merger. Git expands `%` sequences in
    a driver, so the command's own `%` is escaped; the three placeholders are appended."""
    config: list[str] = []
    for number, (_, command) in enumerate(mergers):
        driver = f"{command.replace('%', '%%')} %O %A %B"
        config += ["-c", f"merge.fork-merger-{number}.driver={driver}"]
    return config


def wire_mergers(repo: Path, mergers: list[tuple[str, str]]) -> None:
    """Point each merger's path at its driver in the clone's `info/attributes`, which outranks
    the tree's `.gitattributes`. Rewrites only the block this function owns."""
    location = Path(out(repo, "rev-parse", "--git-path", "info/attributes"))
    attributes = location if location.is_absolute() else repo / location
    current = attributes.read_text(encoding="utf-8") if attributes.exists() else ""
    block = re.compile(
        rf"{re.escape(MERGER_ATTRIBUTES_BEGIN)}\n.*?{re.escape(MERGER_ATTRIBUTES_END)}\n",
        re.DOTALL,
    )
    kept = block.sub("", current)
    if mergers:
        if kept and not kept.endswith("\n"):
            kept += "\n"
        lines = [MERGER_ATTRIBUTES_BEGIN]
        lines += [
            f"/{path} merge=fork-merger-{number}"
            for number, (path, _) in enumerate(mergers)
        ]
        kept += "\n".join([*lines, MERGER_ATTRIBUTES_END]) + "\n"
    if kept != current:
        attributes.parent.mkdir(parents=True, exist_ok=True)
        attributes.write_text(kept, encoding="utf-8")


def regenerate_artifacts(
    repo: Path, generators: list[tuple[str, str, list[str]]], env: dict[str, str]
) -> None:
    """Run the full declaration, then commit only its changed outputs once."""
    if not generators:
        return
    paths = list(
        dict.fromkeys(path for _, _, outputs in generators for path in outputs)
    )
    basis = out(repo, "rev-parse", "HEAD")
    if (repo / "bun.lock").is_file():
        try:
            install = subprocess.run(
                ["bun", "install", "--frozen-lockfile", "--ignore-scripts"],
                cwd=repo,
                capture_output=True,
                text=True,
                check=False,
                timeout=GENERATOR_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AssemblyError(
                f"generator dependency installation failed: {exc}"
            ) from exc
        if install.returncode:
            raise AssemblyError(
                f"generator dependency installation failed ({install.returncode}): {failure_text(install)}"
            )
    for cwd, command, _ in generators:
        directory = repo / cwd
        if not directory.resolve().is_relative_to(repo.resolve()):
            raise AssemblyError(f"generator cwd escapes repository: {cwd}")
        try:
            proc = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", command],
                cwd=directory,
                capture_output=True,
                text=True,
                check=False,
                timeout=GENERATOR_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AssemblyError(f"generator {command!r} failed: {exc}") from exc
        if proc.returncode:
            raise AssemblyError(
                f"generator {command!r} failed ({proc.returncode}): {failure_text(proc)}"
            )
    if out(repo, "rev-parse", "HEAD") != basis:
        raise AssemblyError("generator changed assembly HEAD; preserve the workspace")
    changed = git(
        repo, "diff", "HEAD", "--name-only", "--no-renames", "-z"
    ).stdout.split("\0")
    undeclared = [path for path in changed if path and path not in paths]
    if undeclared:
        raise AssemblyError(
            "generators changed undeclared tracked files: " + ", ".join(undeclared)
        )
    for path in paths:
        if not (repo / path).resolve().is_relative_to(repo.resolve()):
            raise AssemblyError(f"generator output escapes repository: {path}")
        if (repo / path).is_dir():
            raise AssemblyError(
                f"generator output must name a file, not a directory: {path}"
            )
    # Literal pathspecs and --only keep unrelated staged or untracked files out.
    specs = [
        f":(literal){path}"
        for path in paths
        if path in changed or (repo / path).exists()
    ]
    if not specs:
        return
    git(repo, "add", "-f", "-A", "--", *specs)
    staged = git(repo, "diff", "--cached", "--quiet", "--", *specs, check=False)
    if staged.returncode not in (0, 1):
        raise AssemblyError(
            f"cannot inspect generated artifacts: {failure_text(staged)}"
        )
    if staged.returncode == 1:
        git(
            repo,
            "commit",
            "--only",
            "-m",
            GENERATORS_COMMIT,
            "-m",
            "Fork-Assembly-Base: true",
            "--",
            *specs,
            env=env,
        )


def rr_cache_dir(repo: Path) -> Path:
    common = Path(out(repo, "rev-parse", "--git-common-dir"))
    return (common if common.is_absolute() else repo / common) / "rr-cache"


def install_rr_cache(repo: Path, cache: Path | None) -> None:
    if cache is None or not cache.is_dir():
        return
    target = rr_cache_dir(repo)
    target.mkdir(parents=True, exist_ok=True)
    for entry in cache.iterdir():
        if entry.is_dir():
            shutil.copytree(entry, target / entry.name, dirs_exist_ok=True)


def record_rr_cache(repo: Path, cache: Path) -> list[str]:
    """Record the resolutions in the working tree (`git rerere`), then copy every entry that holds
    a resolution (a postimage) into `cache`."""
    git(repo, "rerere")
    source = rr_cache_dir(repo)
    copied: list[str] = []
    if not source.is_dir():
        return copied
    cache.mkdir(parents=True, exist_ok=True)
    for entry in sorted(source.iterdir()):
        if not entry.is_dir() or not any(
            p.name.startswith("postimage") for p in entry.iterdir()
        ):
            continue
        dest = cache / entry.name
        dest.mkdir(exist_ok=True)
        for item in entry.iterdir():
            if item.name.startswith(("preimage", "postimage")):
                shutil.copy2(item, dest / item.name)
        copied.append(entry.name)
    return copied


def fetch(repo: Path, base_branch: str, branches: list[str]) -> None:
    refspecs = [
        f"+refs/heads/{b}:refs/remotes/origin/{b}" for b in [base_branch, *branches]
    ]
    git(
        repo,
        *quarantine_policy().origin_auth(),
        "fetch",
        "--quiet",
        "--no-tags",
        "origin",
        *refspecs,
    )


def ensure_commit(repo: Path, sha: str) -> None:
    """Make a plan's pinned base present in the clone.

    The planning job may pin an eligible upstream commit that is ahead of the mirror, because the
    72-hour quarantine can open between the mirror sync and the plan. Later jobs clone only the
    mirror, so the commit is fetched by id from the fork, whose network holds upstream's objects.
    """
    if git(repo, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0:
        return
    proc = git(repo, "fetch", "--quiet", "--no-tags", "origin", sha, check=False)
    if proc.returncode != 0:
        raise AssemblyError(
            f"planned base {sha} is not in this clone and could not be fetched: {failure_text(proc)}"
        )


def quarantine_policy():
    if __package__:
        from . import quarantine
    else:
        import quarantine
    return quarantine


SOURCE_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
IDENTIFIER = re.compile(r"^[A-Za-z_$][\w$]*$")
IMPORT_STATEMENT = re.compile(
    r'''^[ \t]*import\s+(?:type\s+)?(?P<clause>\{[^}]*\}|\*\s+as\s+[A-Za-z_$][\w$]*|[A-Za-z_$][\w$]*(?:\s*,\s*(?:\{[^}]*\}|\*\s+as\s+[A-Za-z_$][\w$]*))?)\s+from\s+["'](?P<specifier>[^"']+)["']''',
    re.MULTILINE | re.DOTALL,
)
REEXPORT_STATEMENT = re.compile(
    r'''^[ \t]*export\s+(?:type\s+)?(?P<clause>\{[^}]*\})\s+from\s+["'](?P<specifier>[^"']+)["']''',
    re.MULTILINE | re.DOTALL,
)
EXPORT_DECLARATION = re.compile(
    r"\bexport\s+(?:declare\s+)?(?:abstract\s+)?(?:async\s+)?(?:const|let|var|function\s*\*?|class|interface|type|enum|namespace|module)\s+([A-Za-z_$][\w$]*)"
)
EXPORT_LIST = re.compile(r"\bexport\s+(?:type\s+)?\{([^}]*)\}")


def _listed_imports(block: str) -> list[str]:
    names: list[str] = []
    for raw in block.split(","):
        item = raw.strip()
        if item.startswith("type "):
            item = item[5:].strip()
        if not item:
            continue
        name = re.split(r"\s+as\s+", item, maxsplit=1)[0].strip()
        if IDENTIFIER.fullmatch(name):
            names.append(name)
    return names


def _import_clause_symbols(clause: str) -> list[str]:
    clause = clause.strip()
    if clause.startswith("{"):
        return _listed_imports(clause[1 : clause.rindex("}")])
    if clause.startswith("*"):
        return []
    if "{" in clause:
        before, _, rest = clause.partition("{")
        symbols = []
        default = before.strip().rstrip(",").strip()
        if IDENTIFIER.fullmatch(default):
            symbols.append("default")
        symbols += _listed_imports(rest.rsplit("}", 1)[0])
        return symbols
    return ["default"] if IDENTIFIER.fullmatch(clause) else []


def imported_symbols(text: str) -> list[tuple[str, list[str]]]:
    """Local-module imports as (specifier, symbols required from that module)."""
    found: list[tuple[str, list[str]]] = []
    for pattern in (IMPORT_STATEMENT, REEXPORT_STATEMENT):
        for match in pattern.finditer(text):
            symbols = _import_clause_symbols(match.group("clause"))
            if symbols:
                found.append((match.group("specifier"), symbols))
    return found


def exported_symbols(text: str) -> set[str]:
    """Names a module exports, for matching against imports of its base version."""
    names = {match.group(1) for match in EXPORT_DECLARATION.finditer(text)}
    if re.search(r"\bexport\s+default\b", text) or re.search(r"\bexport\s*=", text):
        names.add("default")
    for match in EXPORT_LIST.finditer(text):
        for raw in match.group(1).split(","):
            item = raw.strip()
            if item.startswith("type "):
                item = item[5:].strip()
            if not item:
                continue
            parts = re.split(r"\s+as\s+", item, maxsplit=1)
            exported = (parts[1] if len(parts) == 2 else parts[0]).strip()
            if IDENTIFIER.fullmatch(exported):
                names.add(exported)
    names.update(re.findall(r"\bexports\.([A-Za-z_$][\w$]*)", text))
    return names


def _resolve_module(directory: str, specifier: str, base_paths: set[str]) -> str | None:
    if specifier.startswith("/"):
        candidate = specifier.lstrip("/")
    elif specifier.startswith("."):
        candidate = posixpath.normpath(posixpath.join(directory, specifier))
    else:
        return None
    if candidate.startswith("../") or candidate in ("..", "."):
        return None
    candidates = [candidate]
    if not candidate.endswith(SOURCE_SUFFIXES):
        for suffix in SOURCE_SUFFIXES:
            candidates.append(candidate + suffix)
        for suffix in SOURCE_SUFFIXES:
            candidates.append(posixpath.join(candidate, "index" + suffix))
    for path in candidates:
        if path in base_paths:
            return path
    return None


def _matching_modules(specifier: str, base_paths: set[str]) -> list[str]:
    """Candidate base modules for a rerere postimage whose original path is not recorded."""
    if not specifier.startswith("."):
        return []
    relative = specifier
    while relative.startswith("./") or relative.startswith("../"):
        relative = relative[2:] if relative.startswith("./") else relative[3:]
    relative = posixpath.normpath(relative)
    if relative in ("", ".") or relative.startswith(".."):
        return []
    for suffix in SOURCE_SUFFIXES:
        if relative.endswith(suffix):
            relative = relative[: -len(suffix)]
            break
    matches = []
    for path in sorted(base_paths):
        if not path.endswith(SOURCE_SUFFIXES):
            continue
        stem = path.rsplit(".", 1)[0]
        if stem == relative or stem.endswith("/" + relative):
            matches.append(path)
        elif stem.endswith("/index") and (
            stem[: -len("/index")] == relative
            or stem[: -len("/index")].endswith("/" + relative)
        ):
            matches.append(path)
    return matches


def check_symbols(repo: Path, plan: dict, rr_cache: Path | None) -> None:
    """Fail before assembly when carried code or a cached resolution imports a symbol the base
    no longer exports."""
    base = plan["base"]
    base_paths = {
        path
        for path in out(repo, "ls-tree", "-r", "--name-only", base).splitlines()
        if path
    }
    exports_cache: dict[str, set[str]] = {}

    def exports_of(path: str) -> set[str]:
        if path not in exports_cache:
            exports_cache[path] = exported_symbols(
                git(repo, "show", f"{base}:{path}").stdout
            )
        return exports_cache[path]

    for entry in plan.get("branches", []):
        name, sha = entry["name"], entry["sha"]
        if (
            git(repo, "merge-base", "--is-ancestor", sha, base, check=False).returncode
            == 0
        ):
            continue
        proc = git(
            repo,
            "diff",
            "--name-only",
            "--diff-filter=ACMR",
            "-z",
            base,
            sha,
            check=False,
        )
        if proc.returncode != 0:
            raise AssemblyError(
                f"cannot inspect {name} at {sha} before assembly: {failure_text(proc)}"
            )
        for file in proc.stdout.split("\0"):
            if not file or not file.endswith(SOURCE_SUFFIXES):
                continue
            content = git(repo, "show", f"{sha}:{file}").stdout
            for specifier, symbols in imported_symbols(content):
                if not specifier.startswith((".", "/")):
                    continue
                module = _resolve_module(posixpath.dirname(file), specifier, base_paths)
                if module is None:
                    raise AssemblyError(
                        f"branch {name} file {file} imports {symbols[0]} from {specifier!r}, "
                        f"which is absent on base {base[:12]}"
                    )
                missing = [symbol for symbol in symbols if symbol not in exports_of(module)]
                if missing:
                    raise AssemblyError(
                        f"branch {name} file {file} imports missing symbol {', '.join(missing)} "
                        f"from {specifier!r} ({module} on base {base[:12]} does not export it)"
                    )

    if rr_cache is None or not rr_cache.is_dir():
        return
    for entry in sorted(rr_cache.iterdir()):
        if not entry.is_dir():
            continue
        for postimage in sorted(entry.iterdir()):
            if not postimage.name.startswith("postimage") or not postimage.is_file():
                continue
            try:
                content = postimage.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for specifier, symbols in imported_symbols(content):
                if not specifier.startswith((".", "/")):
                    continue
                module = _resolve_module("", specifier, base_paths)
                modules = [module] if module else _matching_modules(specifier, base_paths)
                if not modules:
                    raise AssemblyError(
                        f"rr-cache {entry.name}/{postimage.name} imports {symbols[0]} "
                        f"from {specifier!r}, which is absent on base {base[:12]}"
                    )
                available: set[str] = set()
                for candidate in modules:
                    available |= exports_of(candidate)
                missing = [symbol for symbol in symbols if symbol not in available]
                if missing:
                    raise AssemblyError(
                        f"rr-cache {entry.name}/{postimage.name} imports missing symbol "
                        f"{', '.join(missing)} from {specifier!r} (absent on base {base[:12]})"
                    )

def resolve_plan(repo: Path, base_branch: str, branches: list[str]) -> dict:
    proc = git(
        repo,
        "rev-parse",
        "--verify",
        f"refs/remotes/origin/{base_branch}^{{commit}}",
        check=False,
    )
    if proc.returncode != 0:
        raise AssemblyError(f"the mirror branch {base_branch} is not on origin")
    base = proc.stdout.strip()
    resolved = []
    for name in branches:
        proc = git(
            repo,
            "rev-parse",
            "--verify",
            f"refs/remotes/origin/{name}^{{commit}}",
            check=False,
        )
        if proc.returncode != 0:
            raise AssemblyError(
                f"branch {name} is listed in .fork/branches but is not on origin: push it or remove the line"
            )
        resolved.append({"name": name, "sha": proc.stdout.strip()})
    return {
        "base_branch": base_branch,
        "base": base,
        "branches": resolved,
        "generators": generator_manifest(repo),
        "mergers": merger_manifest(repo),
    }


def merge_env(repo: Path, base: str) -> dict[str, str]:
    date = out(repo, "show", "-s", "--format=%ct", base)
    stamp = f"@{date} +0000"
    return {
        "GIT_AUTHOR_NAME": IDENTITY[0],
        "GIT_AUTHOR_EMAIL": IDENTITY[1],
        "GIT_COMMITTER_NAME": IDENTITY[0],
        "GIT_COMMITTER_EMAIL": IDENTITY[1],
        "GIT_AUTHOR_DATE": stamp,
        "GIT_COMMITTER_DATE": stamp,
    }


def unmerged(repo: Path) -> list[str]:
    return [
        f for f in out(repo, "diff", "--name-only", "--diff-filter=U").splitlines() if f
    ]


def assemble(repo: Path, plan: dict, *, keep_conflict: bool) -> dict:
    manifest = plan.get("generators", "")
    generators = declared_generators(manifest)
    mergers_text = plan.get("mergers", "")
    mergers = declared_mergers(mergers_text)
    driver_config = merger_config(mergers)
    wire_mergers(repo, mergers)
    base = plan["base"]
    env = merge_env(repo, base)
    git(repo, "checkout", "--quiet", "--detach", base)
    result_branches = []
    warnings: list[str] = []
    for entry in plan["branches"]:
        name, sha = entry["name"], entry["sha"]
        if (
            git(repo, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode
            != 0
        ):
            raise AssemblyError(
                f"{name} at {sha} is not in this clone: fetch the fork's branches first"
            )
        if (
            git(
                repo, "merge-base", "--is-ancestor", sha, "HEAD", check=False
            ).returncode
            == 0
        ):
            state = (
                "in_base"
                if git(
                    repo, "merge-base", "--is-ancestor", sha, base, check=False
                ).returncode
                == 0
                else "merged"
            )
            if state == "in_base":
                warnings.append(
                    f"{name} is already in main (upstream merged it): remove it from .fork/branches"
                )
            result_branches.append({**entry, "state": state})
            continue
        message = f"fork: merge {name}"
        proc = git(
            repo,
            *driver_config,
            "merge",
            "--no-ff",
            "--no-edit",
            "-m",
            message,
            sha,
            env=env,
            check=False,
        )
        if proc.returncode != 0:
            files = unmerged(repo)
            if files:
                if not keep_conflict:
                    git(repo, "merge", "--abort", check=False)
                return {
                    "status": "conflict",
                    "base": base,
                    "branch": name,
                    "sha": sha,
                    "files": files,
                    "merged": result_branches,
                    "hint": f"{name} conflicts with main or an earlier branch in {', '.join(files)}. "
                    "Resolve it once with `fork resolve`; the resolution is recorded in .fork/rr-cache "
                    "and replayed on every later build.",
                }
            if (
                git(
                    repo, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False
                ).returncode
                != 0
            ):
                raise AssemblyError(
                    f"merging {name} failed ({proc.returncode}) before any conflict: {failure_text(proc)}"
                )
            # rerere resolved and staged every conflict: finish the merge deterministically.
            git(repo, "commit", "--no-verify", "-m", message, env=env)
        result_branches.append({**entry, "state": "merged"})
    regenerate_artifacts(repo, generators, env)
    head = out(repo, "rev-parse", "HEAD")
    return {
        "status": "ok",
        "base_branch": plan.get("base_branch", "main"),
        "base": base,
        "head": head,
        "tree": out(repo, "rev-parse", "HEAD^{tree}"),
        "branches": result_branches,
        "warnings": warnings,
        "generators": manifest,
        "mergers": mergers_text,
    }


def cmd_assemble(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    install_rr_cache(repo, Path(args.rr_cache) if args.rr_cache else None)
    if args.plan:
        plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
        if args.fetch:
            fetch(
                repo,
                plan.get("base_branch", args.base_branch),
                [b["name"] for b in plan["branches"]],
            )
            ensure_commit(repo, plan["base"])
    else:
        names = read_branch_list(Path(args.branches)) if args.branches else []
        if args.fetch:
            fetch(repo, args.base_branch, names)
        plan = resolve_plan(repo, args.base_branch, names)
    if args.base:
        if args.plan:
            raise AssemblyError("--base cannot be combined with --plan")
        if not args.upstream:
            raise AssemblyError("--base requires --upstream to enforce quarantine")
        if len(args.base) != 40 or any(
            c not in "0123456789abcdefABCDEF" for c in args.base
        ):
            raise AssemblyError(
                f"--base requires a full 40-character commit SHA: {args.base}"
            )
        plan["base"] = args.base.lower()
    if args.upstream:
        plan = quarantine_policy().assembly_plan(
            repo, plan, args.upstream, pinned=bool(args.plan or args.base)
        )
    check_symbols(repo, plan, Path(args.rr_cache) if args.rr_cache else None)
    result = assemble(repo, plan, keep_conflict=args.keep_conflict)
    text = json.dumps(result, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)
    for warning in result.get("warnings", []):
        print(f"::warning title=fork branch::{warning}", file=sys.stderr)
    if result["status"] == "conflict":
        print(f"::error title=Assembly conflict::{result['hint']}", file=sys.stderr)
        return EXIT_CONFLICT
    return 0


def cmd_record(args: argparse.Namespace) -> int:
    copied = record_rr_cache(Path(args.repo).resolve(), Path(args.rr_cache))
    print(json.dumps({"recorded": copied}))
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    result = quarantine_policy().sync(
        Path(args.repo), args.github_repo, args.mirror, args.upstream
    )
    print(json.dumps(result))
    if result.get("action") == "deferred":
        print(
            f"::notice title=Deferred to the authorized sync::{result['detail']}",
            file=sys.stderr,
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    a = sub.add_parser("assemble", help="merge main + listed branches")
    a.add_argument("--base", help="exact full upstream commit SHA; requires --upstream")
    a.add_argument("--repo", required=True)
    a.add_argument(
        "--upstream", help="upstream owner/repo: enforce 72-hour ancestry grace"
    )
    a.add_argument("--branches", help=".fork/branches file (ignored with --plan)")
    a.add_argument(
        "--base-branch",
        default="main",
        help="mirror branch on origin the build starts from",
    )
    a.add_argument(
        "--plan", help="JSON from an earlier assemble: merge exactly these SHAs"
    )
    a.add_argument("--rr-cache", help="committed rerere cache to replay")
    a.add_argument(
        "--fetch",
        action="store_true",
        help="fetch main and the listed branches from origin first",
    )
    a.add_argument(
        "--keep-conflict",
        action="store_true",
        help="leave a conflicted merge in place to resolve",
    )
    a.add_argument("--out", help="also write the JSON result here")
    a.set_defaults(func=cmd_assemble)
    r = sub.add_parser(
        "record", help="copy recorded resolutions into the committed rerere cache"
    )
    r.add_argument("--repo", required=True)
    r.add_argument("--rr-cache", required=True)
    r.set_defaults(func=cmd_record)
    s = sub.add_parser("sync", help="fast-forward only to quarantined upstream")
    s.add_argument("--repo", required=True)
    s.add_argument("--github-repo", required=True)
    s.add_argument("--mirror", required=True)
    s.add_argument(
        "--upstream",
        default="",
        help="upstream owner/repo for a repo that is not a GitHub fork (private mods); default: the fork parent",
    )
    s.set_defaults(func=cmd_sync)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (AssemblyError, quarantine_policy().AssemblyError) as exc:
        print(f"::error title=fork assemble::{exc}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
