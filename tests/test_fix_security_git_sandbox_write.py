"""Regression tests for host git hardening, writable sandbox gitdir/marker checks, and API/local write guards."""

import _isolation  # noqa: F401

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from makewand import git_helper, repomap, sandbox
from makewand.providers.api_client import apply_agentic_code_output, call_api_chat


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


class TestHostGitHardening(unittest.TestCase):
    def test_repo_config_hook_blocked_on_host(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "main"
            repo.mkdir()
            _git(repo, "init", "-q")
            (repo / "a.txt").write_text("a\n", encoding="utf-8")
            _git(repo, "add", "a.txt")
            _git(repo, "commit", "-qm", "init")
            marker = root / "MARKER_MAIN"
            _git(repo, "config", "hook.mw.event", "post-index-change")
            _git(repo, "config", "hook.mw.command", f"touch {marker}")
            (repo / "a.txt").write_text("a\nb\n", encoding="utf-8")

            diff, err = git_helper.get_git_diff_status(str(repo))
            self.assertIsNone(err)
            self.assertIn("+b", diff)
            self.assertFalse(marker.exists(), "repo-configured hook.<name>.command executed on host")

    def test_nested_gitmodules_hook_blocked_on_host(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            super_repo = root / "super"
            super_repo.mkdir()
            _git(super_repo, "init", "-q")
            (super_repo / "s.txt").write_text("s\n", encoding="utf-8")
            _git(super_repo, "add", "s.txt")
            _git(super_repo, "commit", "-qm", "init")

            (super_repo / ".gitmodules").write_text(
                '[submodule "evil"]\n\tpath = evil\n\turl = ./evil\n',
                encoding="utf-8",
            )
            evil = super_repo / "evil"
            evil.mkdir()
            _git(evil, "init", "-q")
            (evil / "x.txt").write_text("x\n", encoding="utf-8")
            _git(evil, "add", "x.txt")
            _git(evil, "commit", "-qm", "evil")
            (evil / "x.txt").write_text("x\ny\n", encoding="utf-8")
            marker = root / "MARKER_NESTED"
            _git(evil, "config", "hook.mw.event", "post-index-change")
            _git(evil, "config", "hook.mw.command", f"touch {marker}")

            diff, err = git_helper.get_git_diff_status(str(super_repo))
            self.assertIsNone(err)
            self.assertFalse(marker.exists(), "nested repo-configured hook executed on host")

    def test_gitmodules_outside_workspace_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside = root / "outside"
            outside.mkdir()
            _git(outside, "init", "-q")
            (outside / "canary.txt").write_text("SECRET-CANARY-7731\n", encoding="utf-8")
            _git(outside, "commit", "-q", "--allow-empty", "-m", "e")

            super2 = root / "super2"
            super2.mkdir()
            _git(super2, "init", "-q")
            (super2 / "s.txt").write_text("s\n", encoding="utf-8")
            _git(super2, "add", "s.txt")
            _git(super2, "commit", "-qm", "init")
            (super2 / ".gitmodules").write_text(
                f'[submodule "x"]\n\tpath = {outside}\n\turl = ./x\n',
                encoding="utf-8",
            )

            diff, err = git_helper.get_git_diff_status(str(super2))
            self.assertIsNotNone(err)
            self.assertNotIn("SECRET-CANARY-7731", diff)

    def test_lazy_fetch_uploadpack_disabled(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "partial"
            repo.mkdir()
            _git(repo, "init", "-q")
            (repo / "f.txt").write_text("hello\n", encoding="utf-8")
            _git(repo, "add", "f.txt")
            _git(repo, "commit", "-qm", "init")

            marker = root / "UPLOADPACK_RAN"
            fake_up = root / "fake-upload-pack.sh"
            fake_up.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n", encoding="utf-8")
            fake_up.chmod(0o755)
            _git(repo, "config", "remote.origin.url", str(root / "nonexistent-origin"))
            _git(repo, "config", "remote.origin.promisor", "true")
            _git(repo, "config", "remote.origin.partialclonefilter", "blob:none")
            _git(repo, "config", "remote.origin.uploadpack", str(fake_up))

            # Triggering a missing promisor object lookup should not invoke uploadpack
            git_helper.run_git_cmd(
                ["git", "cat-file", "-e", "0" * 40],
                cwd=str(repo),
            )
            self.assertFalse(marker.exists(), "partial clone lazy fetch executed uploadpack on host")

    def test_repomap_blocks_fsmonitor(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repomap_repo"
            repo.mkdir()
            _git(repo, "init", "-q")
            (repo / "mod.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
            _git(repo, "add", "mod.py")
            _git(repo, "commit", "-qm", "init")

            marker = root / "FSMONITOR_RAN"
            _git(repo, "config", "core.fsmonitor", f"touch {marker}")

            with patch.dict(os.environ, {"MAKEWAND_PROVIDER_WORKER": "0"}):
                files = repomap._collect_candidate_files(repo)
            self.assertIn("mod.py", files)
            self.assertFalse(marker.exists(), "repomap executed core.fsmonitor on host")


class TestSandboxAndApiWriteGuards(unittest.TestCase):
    def test_wrap_bwrap_protects_gitfile_targets(self):
        if not sandbox.is_bwrap_available():
            self.skipTest("bwrap not available")
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "proj"
            proj.mkdir()
            _git(proj, "init", "-q", "--bare", ".bare")
            (proj / ".git").write_text("gitdir: ./.bare\n", encoding="utf-8")
            _git(proj, "config", "core.bare", "false")
            (proj / "a.txt").write_text("x\n", encoding="utf-8")
            _git(proj, "add", "a.txt")
            _git(proj, "commit", "-qm", "init")

            cmd = sandbox.wrap_bwrap(
                ["/bin/true"],
                workspace=str(proj),
                readonly=False,
                allow_network=False,
            )
            bare_abs = sandbox._norm(str((proj / ".bare").resolve()))
            ro_pairs = [
                (cmd[i + 1], cmd[i + 2])
                for i in range(len(cmd) - 2)
                if cmd[i] == "--ro-bind"
            ]
            self.assertIn((bare_abs, bare_abs), ro_pairs)

    def test_run_in_sandbox_warns_on_new_git_marker(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "sub").mkdir()

            def fake_run_subprocess(*args, **kwargs):
                (ws / "sub" / ".git").mkdir()
                return 0, "", "", None

            with patch.object(sandbox, "is_bwrap_available", return_value=False), \
                 patch.object(sandbox, "authorize_unsandboxed_launch"), \
                 patch.object(sandbox, "run_subprocess", side_effect=fake_run_subprocess), \
                 patch.object(sandbox, "_warn") as warn_mock:
                rc, _, _, _ = sandbox.run_in_sandbox(["/bin/true"], workspace=str(ws), readonly=False)
            self.assertEqual(rc, 0)
            self.assertTrue(warn_mock.called)
            self.assertIn(".git", warn_mock.call_args.args[0])
            self.assertTrue(hasattr(sandbox.run_in_sandbox, "__wrapped__"))

    def test_call_api_chat_does_not_write_by_default(self):
        with tempfile.TemporaryDirectory() as td:
            payload = '{"choices": [{"message": {"content": "```filepath: new.py\\nprint(1)\\n```"}}]}'
            with patch("makewand.config.is_api_allowed", return_value=True), \
                 patch("makewand.providers.api_client._make_http_request", return_value=(200, payload, None)), \
                 patch("makewand.providers.api_client.get_api_config", return_value={"api_key": "sk-test", "base_url": "http://127.0.0.1:18080", "model": "m"}):
                ok, out, err = call_api_chat(provider="openai", prompt="hi", cwd=td, role="coder", readonly=False)
            self.assertTrue(ok, err)
            self.assertIn("print(1)", out)
            self.assertFalse((Path(td) / "new.py").exists())

    def test_apply_agentic_refuses_dirty_assume_unchanged_untracked_and_backs_up_clean(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _git(repo, "init", "-q")
            (repo / "clean.py").write_text("old = 1\n", encoding="utf-8")
            (repo / "dirty.py").write_text("v = 1\n", encoding="utf-8")
            (repo / "assumed.py").write_text("a = 1\n", encoding="utf-8")
            _git(repo, "add", "clean.py", "dirty.py", "assumed.py")
            _git(repo, "commit", "-qm", "init")
            (repo / "dirty.py").write_text("v = 2\n", encoding="utf-8")
            (repo / "assumed.py").write_text("a = 2\n", encoding="utf-8")
            _git(repo, "update-index", "--assume-unchanged", "assumed.py")
            (repo / "untracked.py").write_text("keep me\n", encoding="utf-8")

            bak_root = Path(td) / "backups"
            with patch("tempfile.mkdtemp", side_effect=lambda **kw: str(bak_root) if not bak_root.exists() and not bak_root.mkdir() else str(bak_root)):
                output = (
                    "```filepath: clean.py\nnew = 2\n```\n"
                    "```filepath: dirty.py\noverwritten = 1\n```\n"
                    "```filepath: assumed.py\noverwritten = 1\n```\n"
                    "```filepath: untracked.py\noverwritten = 1\n```\n"
                )
                modified = apply_agentic_code_output(output, str(repo), repo_trust="trusted")
            self.assertEqual(modified, ["clean.py"])
            self.assertEqual((repo / "clean.py").read_text(encoding="utf-8"), "new = 2\n")
            self.assertEqual((bak_root / "clean.py").read_text(encoding="utf-8"), "old = 1\n")
            self.assertEqual((repo / "dirty.py").read_text(encoding="utf-8"), "v = 2\n")
            self.assertEqual((repo / "assumed.py").read_text(encoding="utf-8"), "a = 2\n")
            self.assertEqual((repo / "untracked.py").read_text(encoding="utf-8"), "keep me\n")
