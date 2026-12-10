from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import fork, quarantine

ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Test User",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test User",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        env=ENV,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def commit(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(content, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


class ForkAssembleTest(unittest.TestCase):
    """A bare `origin` holding main + topic branches, cloned fresh the way CI clones it."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(
            lambda: subprocess.run(["rm", "-rf", str(self.tmp)], check=False)
        )
        os.environ.update({k: v for k, v in ENV.items() if k.startswith("GIT_CONFIG")})
        seed = self.tmp / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        commit(
            seed,
            {"app.txt": "line one\nline two\nline three\n", "README": "upstream\n"},
            "upstream base",
        )
        git(seed, "switch", "-q", "-c", "feat/a")
        commit(seed, {"a.txt": "feature a\n"}, "add a")
        git(seed, "switch", "-q", "main")
        git(seed, "switch", "-q", "-c", "feat/b")
        commit(
            seed,
            {"app.txt": "line one\nline two (b)\nline three\n"},
            "b edits line two",
        )
        git(seed, "switch", "-q", "main")
        git(seed, "switch", "-q", "-c", "feat/c")
        commit(
            seed,
            {"app.txt": "line one\nline two (c)\nline three\n"},
            "c edits line two",
        )
        git(seed, "switch", "-q", "main")
        self.origin = self.tmp / "origin.git"
        subprocess.run(
            ["git", "clone", "-q", "--bare", str(seed), str(self.origin)],
            env=ENV,
            check=True,
        )
        self.seed = seed

    def clone(self, name: str) -> Path:
        dest = self.tmp / name
        subprocess.run(
            ["git", "clone", "-q", str(self.origin), str(dest)], env=ENV, check=True
        )
        return dest

    def branches_file(self, *names: str) -> Path:
        path = self.tmp / "branches"
        path.write_text(
            "# carried, in order\n" + "\n".join(names) + "\n", encoding="utf-8"
        )
        return path

    def assemble(self, repo: Path, *args: str) -> tuple[int, dict]:
        out = self.tmp / f"result-{repo.name}.json"
        code = fork.main(
            ["assemble", "--repo", str(repo), "--fetch", "--out", str(out), *args]
        )
        return code, json.loads(out.read_text(encoding="utf-8"))

    def test_same_plan_gives_same_head_on_every_clone(self) -> None:
        branches = self.branches_file("feat/a", "feat/b")
        code_1, first = self.assemble(self.clone("one"), "--branches", str(branches))
        code_2, second = self.assemble(self.clone("two"), "--branches", str(branches))
        self.assertEqual((code_1, code_2), (0, 0))
        self.assertEqual(first["head"], second["head"])
        self.assertEqual([b["state"] for b in first["branches"]], ["merged", "merged"])

    def test_plan_rebuilds_the_identical_merge(self) -> None:
        code, planned = self.assemble(
            self.clone("plan"),
            "--branches",
            str(self.branches_file("feat/a", "feat/b")),
        )
        self.assertEqual(code, 0)
        plan = self.tmp / "plan.json"
        plan.write_text(json.dumps(planned), encoding="utf-8")
        rebuilt_repo = self.clone("rebuild")
        code, rebuilt = self.assemble(rebuilt_repo, "--plan", str(plan))
        self.assertEqual(code, 0)
        self.assertEqual(rebuilt["head"], planned["head"])

    def test_conflict_names_branch_and_files_and_leaves_clean_tree(self) -> None:
        repo = self.clone("conflict")
        code, result = self.assemble(
            repo, "--branches", str(self.branches_file("feat/b", "feat/c"))
        )
        self.assertEqual(code, fork.EXIT_CONFLICT)
        self.assertEqual((result["branch"], result["files"]), ("feat/c", ["app.txt"]))
        self.assertEqual(git(repo, "status", "--porcelain"), "")

    def test_recorded_resolution_replays_on_a_fresh_clone(self) -> None:
        branches = self.branches_file("feat/b", "feat/c")
        cache = self.tmp / "rr-cache"
        # Resolve once, by hand, the way `fork resolve` does.
        work = self.clone("resolve")
        code, _ = self.assemble(work, "--branches", str(branches), "--keep-conflict")
        self.assertEqual(code, fork.EXIT_CONFLICT)
        (work / "app.txt").write_text(
            "line one\nline two (b and c)\nline three\n", encoding="utf-8"
        )
        recorded = fork.main(["record", "--repo", str(work), "--rr-cache", str(cache)])
        self.assertEqual(recorded, 0)
        self.assertTrue(any(cache.iterdir()))
        # A clean clone with only the committed cache now assembles without help.
        code, result = self.assemble(
            self.clone("replay"), "--branches", str(branches), "--rr-cache", str(cache)
        )
        self.assertEqual(code, 0, result)
        merged = git(self.tmp / "replay", "show", f"{result['head']}:app.txt")
        self.assertEqual(merged, "line one\nline two (b and c)\nline three")

    def test_merge_refused_without_a_conflict_is_reported_not_committed(self) -> None:
        git(self.seed, "switch", "-q", "-c", "feat/clash")
        commit(self.seed, {"clash.txt": "from the branch\n"}, "add clash")
        git(self.seed, "switch", "-q", "main")
        git(self.seed, "push", "-q", str(self.origin), "feat/clash")
        repo = self.clone("refused")
        (repo / "clash.txt").write_text("untracked local file\n", encoding="utf-8")
        out = self.tmp / "result-refused.json"
        argv = [
            "assemble",
            "--repo",
            str(repo),
            "--fetch",
            "--branches",
            str(self.branches_file("feat/clash")),
            "--out",
            str(out),
        ]
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = fork.main(argv)
        self.assertEqual(code, fork.EXIT_USAGE)
        self.assertIn("feat/clash", stderr.getvalue())
        self.assertIn("clash.txt", stderr.getvalue())
        self.assertNotIn("git commit", stderr.getvalue())

    def test_branch_upstream_already_merged_is_flagged(self) -> None:
        git(self.seed, "merge", "-q", "--ff-only", "feat/a")
        subprocess.run(
            ["git", "-C", str(self.seed), "push", "-q", str(self.origin), "main"],
            env=ENV,
            check=True,
        )
        code, result = self.assemble(
            self.clone("landed"), "--branches", str(self.branches_file("feat/a"))
        )
        self.assertEqual(code, 0)
        self.assertEqual(result["branches"][0]["state"], "in_base")
        self.assertIn("feat/a is already in main", result["warnings"][0])

    def test_missing_branch_is_a_usage_error(self) -> None:
        code = fork.main(
            [
                "assemble",
                "--repo",
                str(self.clone("missing")),
                "--fetch",
                "--branches",
                str(self.branches_file("feat/nope")),
            ]
        )
        self.assertEqual(code, fork.EXIT_USAGE)

    def test_failed_git_command_reports_stdout_and_stderr(self) -> None:
        repo = self.clone("failing")
        proc = subprocess.CompletedProcess(
            ["git"], 1, stdout="nothing to commit\n", stderr="hint: stage files\n"
        )
        self.assertEqual(
            fork.failure_text(proc), "hint: stage files | nothing to commit"
        )
        with self.assertRaises(fork.AssemblyError) as raised:
            fork.git(repo, "add", "absent.txt")
        self.assertIn("absent.txt", str(raised.exception))

    def test_duplicate_branch_line_is_refused(self) -> None:
        with self.assertRaises(fork.AssemblyError):
            fork.read_branch_list(self.branches_file("feat/a", "feat/a"))


class ForkGeneratorsTest(ForkAssembleTest):
    def declare(self, text: str) -> None:
        git(self.seed, "switch", "-q", "-c", "fork")
        commit(self.seed, {".fork/generators": text}, "declare generators")
        git(self.seed, "push", "-q", str(self.origin), "fork")
        git(self.seed, "switch", "-q", "main")

    def generate(self, repo: Path, *extra: str) -> tuple[int, dict, str]:
        result = self.tmp / f"generated-{repo.name}.json"
        stderr = io.StringIO()
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(stderr),
        ):
            code = fork.main(
                [
                    "assemble",
                    "--repo",
                    str(repo),
                    "--fetch",
                    "--branches",
                    str(self.branches_file("feat/a", "feat/b")),
                    "--out",
                    str(result),
                    *extra,
                ]
            )
        report = json.loads(result.read_text()) if result.exists() else {}
        return code, report, stderr.getvalue()

    def test_changed_outputs_form_one_deterministic_commit_after_all_topics(
        self,
    ) -> None:
        self.declare(
            "# cwd, command, output paths (tabs)\n"
            ".\tcat a.txt app.txt > generated.txt; echo scratch > scratch.txt\tgenerated.txt\n"
            ".\tcp generated.txt second.txt\tsecond.txt\n"
        )
        first = self.clone("generated-one")
        code, report, stderr = self.generate(first)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(
            git(first, "log", "-1", "--format=%s"),
            "chore(fork): regenerate generated artifacts",
        )
        self.assertEqual(
            git(
                first, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"
            ).splitlines(),
            ["generated.txt", "second.txt"],
        )
        self.assertEqual(
            (first / "generated.txt").read_text(),
            "feature a\nline one\nline two (b)\nline three\n",
        )
        self.assertEqual(
            git(
                first,
                "log",
                "-1",
                "--format=%(trailers:key=Fork-Assembly-Base,valueonly)",
            ),
            "true",
        )
        self.assertEqual(git(first, "rev-list", "--count", "HEAD^..HEAD"), "1")
        self.assertEqual(report["head"], git(first, "rev-parse", "HEAD"))
        self.assertEqual(report["tree"], git(first, "rev-parse", "HEAD^{tree}"))
        code, rebuilt, stderr = self.generate(self.clone("generated-two"))
        self.assertEqual(code, 0, stderr)
        self.assertEqual(report["head"], rebuilt["head"])

    def test_unchanged_outputs_make_no_commit(self) -> None:
        self.declare(
            ".\tcat app.txt > app.txt.tmp; mv app.txt.tmp app.txt; echo ran > ran-marker\tapp.txt\n"
        )
        repo = self.clone("unchanged")
        code, _, stderr = self.generate(repo)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(git(repo, "log", "-1", "--format=%s"), "fork: merge feat/b")
        self.assertEqual((repo / "ran-marker").read_text(), "ran\n")
        self.assertEqual(git(repo, "diff", "HEAD"), "")

    def test_bun_workspace_dependencies_install_once_before_generators(self) -> None:
        repo = self.clone("workspace-dependencies")
        commit(repo, {"bun.lock": "fixture lock\n"}, "declare Bun workspace")
        executable_dir = self.tmp / "bin"
        executable_dir.mkdir()
        bun = executable_dir / "bun"
        bun.write_text(
            "#!/bin/sh\nset -eu\n"
            '[ "$*" = "install --frozen-lockfile --ignore-scripts" ]\n'
            "[ -f bun.lock ]\n"
            "echo installed >> install-calls\n"
            "mkdir -p node_modules/workspace-dependency\n"
            "echo dependency-ready > node_modules/workspace-dependency/value\n"
        )
        bun.chmod(0o755)
        generators = [
            (
                ".",
                "cat node_modules/workspace-dependency/value > generated.txt",
                ["generated.txt"],
            ),
            (".", "cp generated.txt second.txt", ["second.txt"]),
        ]
        with patch.dict(os.environ, {"PATH": f"{executable_dir}:{os.environ['PATH']}"}):
            fork.regenerate_artifacts(repo, generators, ENV)
        self.assertEqual((repo / "generated.txt").read_text(), "dependency-ready\n")
        self.assertEqual((repo / "second.txt").read_text(), "dependency-ready\n")
        self.assertEqual((repo / "install-calls").read_text(), "installed\n")

    def test_bun_install_failure_prevents_generation(self) -> None:
        repo = self.clone("failed-install")
        commit(repo, {"bun.lock": "fixture lock\n"}, "declare Bun workspace")
        real_run = subprocess.run
        with patch.object(fork.subprocess, "run") as run:

            def execute(command, **kwargs):
                if command[0] == "bun":
                    return subprocess.CompletedProcess(
                        command, 9, "", "frozen lock mismatch"
                    )
                return real_run(command, **kwargs)

            run.side_effect = execute
            with self.assertRaisesRegex(fork.AssemblyError, "frozen lock mismatch"):
                fork.regenerate_artifacts(
                    repo, [(".", "touch generated.txt", ["generated.txt"])], ENV
                )
        self.assertFalse((repo / "generated.txt").exists())

    def test_bun_lock_without_generators_does_not_install(self) -> None:
        repo = self.clone("no-generators")
        (repo / "bun.lock").write_text("fixture lock\n")
        with patch.object(fork.subprocess, "run") as run:
            fork.regenerate_artifacts(repo, [], ENV)
        run.assert_not_called()

    def test_generator_failure_fails_assembly_with_stderr_and_no_commit(self) -> None:
        self.declare(
            ".\techo partial > generated.txt; echo broken-generator >&2; exit 7\tgenerated.txt\n"
        )
        repo = self.clone("failed-generator")
        code, _, stderr = self.generate(repo)
        self.assertEqual(code, fork.EXIT_USAGE)
        self.assertIn("broken-generator", stderr)
        self.assertEqual(git(repo, "log", "-1", "--format=%s"), "fork: merge feat/b")

    def test_undeclared_tracked_changes_fail_and_name_the_file(self) -> None:
        self.declare(
            ".\techo new > generated.txt; echo changed > README\tgenerated.txt\n"
        )
        repo = self.clone("undeclared")
        code, _, stderr = self.generate(repo)
        self.assertEqual(code, fork.EXIT_USAGE)
        self.assertIn("README", stderr)
        self.assertEqual(git(repo, "log", "-1", "--format=%s"), "fork: merge feat/b")

    def test_malformed_records_fail_with_line_number(self) -> None:
        for index, record in enumerate(
            [
                ".\techo incomplete",
                ".\t\toutput",
                "/tmp\techo x\toutput",
                "../elsewhere\techo x\toutput",
                ".\techo x\t/tmp/output",
                ".\techo x\tparent/../output",
                ".\techo x\t",
            ]
        ):
            with self.subTest(record=record):
                if index == 0:
                    self.declare("# comment\n" + record + "\n")
                else:
                    git(self.seed, "switch", "-q", "fork")
                    commit(
                        self.seed,
                        {".fork/generators": "# comment\n" + record + "\n"},
                        "change declaration",
                    )
                    git(self.seed, "push", "-q", str(self.origin), "fork")
                    git(self.seed, "switch", "-q", "main")
                code, _, stderr = self.generate(self.clone(f"invalid-{index}"))
                self.assertEqual(code, fork.EXIT_USAGE)
                self.assertIn(".fork/generators:2", stderr)

    def test_cwd_is_relative_to_assembled_root(self) -> None:
        self.declare(
            "subdir\tcat ../a.txt ../app.txt > ../generated.txt\tgenerated.txt\n"
        )
        repo = self.clone("cwd")
        (repo / "subdir").mkdir()
        code, _, stderr = self.generate(repo)
        self.assertEqual(code, 0, stderr)
        self.assertTrue((repo / "generated.txt").read_text().startswith("feature a\n"))

    def test_saved_plan_pins_generators_across_config_changes(self) -> None:
        self.declare(".\techo original > generated.txt\tgenerated.txt\n")
        code, planned, stderr = self.generate(self.clone("plan-generators"))
        self.assertEqual(code, 0, stderr)
        saved = self.tmp / "generators-plan.json"
        saved.write_text(json.dumps(planned))
        git(self.seed, "switch", "-q", "fork")
        commit(
            self.seed,
            {".fork/generators": ".\texit 9\tgenerated.txt\n"},
            "change generators",
        )
        git(self.seed, "push", "-q", str(self.origin), "fork")
        rebuilt = self.clone("replay-generators")
        code, report, stderr = self.generate(rebuilt, "--plan", str(saved))
        self.assertEqual(code, 0, stderr)
        self.assertEqual(report["head"], planned["head"])
        self.assertEqual((rebuilt / "generated.txt").read_text(), "original\n")

    def test_deleted_declared_output_is_committed(self) -> None:
        self.declare(".\trm README\tREADME\n")
        repo = self.clone("deleted-output")
        code, _, stderr = self.generate(repo)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(
            git(repo, "diff-tree", "--no-commit-id", "--name-status", "-r", "HEAD"),
            "D\tREADME",
        )

    def test_later_generator_failure_does_not_commit_earlier_output(self) -> None:
        self.declare(
            ".\techo first > generated.txt\tgenerated.txt\n.\techo later-failure >&2; exit 8\tsecond.txt\n"
        )
        repo = self.clone("partial")
        code, _, stderr = self.generate(repo)
        self.assertEqual(code, fork.EXIT_USAGE)
        self.assertIn("later-failure", stderr)
        self.assertEqual(git(repo, "log", "-1", "--format=%s"), "fork: merge feat/b")


class PlannedBaseFetchTest(ForkAssembleTest):
    def test_replay_fetches_a_planned_base_the_mirror_clone_lacks(self) -> None:
        git(self.origin, "config", "uploadpack.allowAnySHA1InWant", "true")
        planned = self.clone("planned")
        base = git(planned, "rev-parse", "origin/feat/a")
        plan = fork.resolve_plan(planned, "main", ["feat/b"])
        plan["base"] = base
        plan_file = self.tmp / "plan.json"
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
        replay = self.tmp / "replay"
        subprocess.run(
            [
                "git",
                "clone",
                "-q",
                "--single-branch",
                "-b",
                "main",
                f"file://{self.origin}",
                str(replay),
            ],
            env=ENV,
            check=True,
        )
        with self.assertRaises(subprocess.CalledProcessError):
            git(replay, "cat-file", "-e", f"{base}^{{commit}}")
        code = fork.main(
            ["assemble", "--repo", str(replay), "--fetch", "--plan", str(plan_file)]
        )
        self.assertEqual(code, 0)
        git(replay, "merge-base", "--is-ancestor", base, "HEAD")

    def test_unfetchable_planned_base_is_named_not_a_bad_object(self) -> None:
        repo = self.clone("unfetchable")
        missing = "0123456789abcdef0123456789abcdef01234567"
        with self.assertRaises(fork.AssemblyError) as raised:
            fork.ensure_commit(repo, missing)
        self.assertIn("planned base", str(raised.exception))


class PinnedBaseTest(ForkAssembleTest):
    def run_pinned(self, repo, base, tip, graph, cutoff):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(quarantine, "observe_upstream", return_value=(tip, graph)),
            patch.object(
                quarantine.time, "time", return_value=cutoff + quarantine.GRACE_SECONDS
            ),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = fork.main(
                [
                    "assemble",
                    "--repo",
                    str(repo),
                    "--base",
                    base,
                    "--upstream",
                    "example/upstream",
                ]
            )
        return code, stdout.getvalue(), stderr.getvalue()

    def test_exact_earlier_eligible_base_survives_upstream_advance(self):
        repo = self.clone("pinned-old")
        base = git(repo, "rev-parse", "HEAD")
        tip = git(repo, "rev-parse", "origin/feat/a")
        graph = quarantine.upstream_graph(repo, [tip])
        cutoff = max(graph.values())
        git(repo, "update-ref", "refs/remotes/origin/main", tip)
        code, report, stderr = self.run_pinned(repo, base, tip, graph, cutoff)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(report)["base"], base)
        self.assertEqual(json.loads(report)["head"], base)

    def test_base_outside_observed_upstream_is_refused(self):
        repo = self.clone("pinned-diverged")
        tip = git(repo, "rev-parse", "HEAD")
        base = git(repo, "rev-parse", "origin/feat/b")
        graph = quarantine.upstream_graph(repo, [tip, base])
        code, _, stderr = self.run_pinned(repo, base, tip, graph, max(graph.values()))
        self.assertEqual(code, fork.EXIT_USAGE)
        self.assertIn("not an ancestor", stderr)

    def test_young_base_is_refused(self):
        repo = self.clone("pinned-young")
        tip = git(repo, "rev-parse", "origin/feat/a")
        graph = quarantine.upstream_graph(repo, [tip])
        code, _, stderr = self.run_pinned(repo, tip, tip, graph, graph[tip] - 1)
        self.assertEqual(code, fork.EXIT_USAGE)
        self.assertIn("too young", stderr)


class QuarantineTest(ForkAssembleTest):
    def test_cutoff_and_fast_forward(self) -> None:
        repo = self.clone("age")
        base = git(repo, "rev-parse", "HEAD")
        stamp = int(git(repo, "show", "-s", "--format=%ct", base))
        graph = quarantine.upstream_graph(repo, [base])
        self.assertEqual(quarantine.eligible_commit(repo, base, graph, stamp), base)
        with self.assertRaises(quarantine.AssemblyError):
            quarantine.eligible_commit(repo, base, graph, stamp - 1)
        self.assertEqual(quarantine.sync_action(repo, base, base), "none")
        self.assertEqual(
            quarantine.sync_action(repo, base, "origin/feat/a"), "fast_forward"
        )
        self.assertEqual(quarantine.sync_action(repo, "origin/feat/a", base), "none")
        with self.assertRaises(quarantine.AssemblyError):
            quarantine.sync_action(repo, "origin/feat/a", "origin/feat/b")

    def test_workflow_fast_forward_uses_token_and_diagnoses_only_403(self) -> None:
        repo = self.clone("workflow-ff")
        base = git(repo, "rev-parse", "HEAD")
        git(self.seed, "switch", "-q", "-c", "ci")
        commit(self.seed, {".github/workflows/ci.yml": "name: ci\n"}, "touch ci")
        git(self.seed, "push", "-q", str(self.origin), "ci")
        git(repo, "fetch", "-q", "origin", "ci")
        eligible = git(repo, "rev-parse", "origin/ci")
        graph = quarantine.upstream_graph(repo, [eligible])
        ref = "refs/heads/main"
        failures = (
            None,
            "HTTP 403: Resource not accessible by integration",
            "HTTP 500",
        )
        for failure in failures:
            with self.subTest(failure=failure):
                git(self.origin, "update-ref", ref, base)

                def answer(*args: str, failure: str | None = failure) -> str:
                    if args[:3] == ("api", "--method", "PATCH"):
                        if failure:
                            raise quarantine.AssemblyError(failure)
                        sha = args[args.index("-f") + 1].removeprefix("sha=")
                        if "force=false" not in args:
                            self.fail("sync must not force-update the mirror")
                        git(self.origin, "update-ref", ref, sha, base)
                        return ""
                    if args[1].endswith("/git/ref/heads/main"):
                        return base
                    return "upstream/repo"

                with (
                    patch.object(quarantine, "gh", side_effect=answer),
                    patch.object(
                        quarantine, "observe_upstream", return_value=(eligible, graph)
                    ),
                    patch.object(quarantine, "eligible_commit", return_value=eligible),
                ):
                    if failure:
                        with self.assertRaises(quarantine.AssemblyError) as raised:
                            quarantine.sync(repo, "o/fork", "main")
                        if "403" in failure:
                            self.assertIn(
                                ".github/workflows/ci.yml", str(raised.exception)
                            )
                            self.assertIn(eligible, str(raised.exception))
                        else:
                            self.assertEqual(str(raised.exception), failure)
                        self.assertEqual(git(self.origin, "rev-parse", ref), base)
                    else:
                        result = quarantine.sync(repo, "o/fork", "main")
                        self.assertEqual(result["action"], "fast_forward")
                        self.assertEqual(git(self.origin, "rev-parse", ref), eligible)

    def test_workflow_crossing_403_defers_when_the_run_allows_it(self) -> None:
        repo = self.clone("workflow-defer")
        base = git(repo, "rev-parse", "HEAD")
        git(self.seed, "switch", "-q", "-c", "ci")
        commit(self.seed, {".github/workflows/ci.yml": "name: ci\n"}, "touch ci")
        git(self.seed, "push", "-q", str(self.origin), "ci")
        git(repo, "fetch", "-q", "origin", "ci")
        eligible = git(repo, "rev-parse", "origin/ci")
        graph = quarantine.upstream_graph(repo, [eligible])
        ref = "refs/heads/main"
        git(self.origin, "update-ref", ref, base)

        def answer(*args: str) -> str:
            if args[:3] == ("api", "--method", "PATCH"):
                raise quarantine.AssemblyError(
                    "HTTP 403: Resource not accessible by integration"
                )
            if args[1].endswith("/git/ref/heads/main"):
                return base
            return "upstream/repo"

        with (
            patch.dict(os.environ, {"FORK_DEFER_WORKFLOW_CROSSING": "1"}),
            patch.object(quarantine, "gh", side_effect=answer),
            patch.object(
                quarantine, "observe_upstream", return_value=(eligible, graph)
            ),
            patch.object(quarantine, "eligible_commit", return_value=eligible),
        ):
            result = quarantine.sync(repo, "o/fork", "main")
        self.assertEqual(result["action"], "deferred")
        self.assertEqual(result["workflows"], [".github/workflows/ci.yml"])
        self.assertEqual(result["base"], eligible)
        self.assertEqual(git(self.origin, "rev-parse", ref), base)

    def test_plain_fast_forward_403_is_not_misreported_as_workflow_permission(
        self,
    ) -> None:
        repo = self.clone("plain-denied")
        base = git(repo, "rev-parse", "HEAD")
        eligible = git(repo, "rev-parse", "origin/feat/a")

        def answer(*args: str) -> str:
            if args[:3] == ("api", "--method", "PATCH"):
                raise quarantine.AssemblyError("HTTP 403: policy blocked")
            if args[1].endswith("/git/ref/heads/main"):
                return base
            return "upstream/repo"

        with (
            patch.object(quarantine, "gh", side_effect=answer),
            patch.object(quarantine, "observe_upstream", return_value=(eligible, {})),
            patch.object(quarantine, "eligible_commit", return_value=eligible),
            self.assertRaises(quarantine.AssemblyError) as raised,
        ):
            quarantine.sync(repo, "o/fork", "main")
        self.assertEqual(str(raised.exception), "HTTP 403: policy blocked")

    def test_carry_cannot_import_quarantined_upstream(self) -> None:
        repo = self.clone("carry-age")
        base = git(repo, "rev-parse", "HEAD")
        topic = git(repo, "rev-parse", "origin/feat/a")
        graph = quarantine.upstream_graph(repo, [topic])
        graph[topic] = graph[base] + 1
        with self.assertRaises(quarantine.AssemblyError):
            quarantine.validate_upstream(
                repo, {"base": base, "branches": [{"sha": topic}]}, graph, graph[base]
            )

    def test_safe_base_assembles_without_rewinding_newer_mirror(self) -> None:
        repo = self.clone("safe-base")
        base = git(repo, "rev-parse", "HEAD")
        newer = git(repo, "rev-parse", "origin/feat/a")
        git(repo, "update-ref", "refs/remotes/origin/main", newer)
        plan = fork.resolve_plan(repo, "main", ["feat/b"])
        graph = quarantine.upstream_graph(repo, [newer])
        cutoff = graph[base]
        graph[newer] = cutoff + 1
        with (
            patch.object(quarantine, "observe_upstream", return_value=(newer, graph)),
            patch.object(
                quarantine.time, "time", return_value=cutoff + quarantine.GRACE_SECONDS
            ),
        ):
            safe = quarantine.assembly_plan(
                repo, plan, "example/upstream", pinned=False
            )
        self.assertEqual(safe["base"], base)
        result = fork.assemble(repo, safe, keep_conflict=False)
        self.assertEqual(result["status"], "ok")
        self.assertEqual([b["name"] for b in result["branches"]], ["feat/b"])
        self.assertEqual(git(repo, "rev-parse", "origin/main"), newer)
        # A backdated descendant cannot erase a recent ancestor's grace period.
        self.assertEqual(quarantine.eligible_commit(repo, newer, graph, cutoff), base)


if __name__ == "__main__":
    unittest.main()
