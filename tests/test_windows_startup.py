"""Offline checks for the Git and Codex commands selected at startup."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from groupchat import gitops
from groupchat.agents import codex_appserver


@unittest.skipUnless(os.name == "nt", "Windows Git locations")
class GitDiscoveryTests(unittest.TestCase):
    def test_preserves_git_already_on_user_path(self):
        env = {"PATH": r"D:\custom tools"}
        with patch.object(gitops.os, "environ", env), \
             patch.object(gitops.shutil, "which", return_value=r"D:\custom tools\git.exe"), \
             patch.object(gitops.subprocess, "run") as query:
            gitops.prepare_git()
        self.assertEqual(env, {"PATH": r"D:\custom tools"})
        query.assert_not_called()

    def test_finds_user_install_and_appends_it_without_querying_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            git = Path(tmp) / "Programs/Git/cmd/git.exe"
            git.parent.mkdir(parents=True)
            git.touch()
            env = {"PATH": r"D:\custom tools", "LOCALAPPDATA": tmp}
            with patch.object(gitops.os, "environ", env), \
                 patch.object(gitops.shutil, "which", return_value=None), \
                 patch.object(gitops.subprocess, "run") as query:
                gitops.prepare_git()
            self.assertEqual(env["PATH"].split(os.pathsep), [r"D:\custom tools", str(git.parent)])
            query.assert_not_called()

    def test_finds_bundled_git_in_installed_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp) / "Runtime with spaces"
            git = runtime / "dependencies/native/git/cmd/git.exe"
            git.parent.mkdir(parents=True)
            git.touch()
            env = {"PATH": "", "SystemRoot": tmp}
            # The newest reported runtime is incomplete. Pick the first usable one.
            result = SimpleNamespace(stdout=f"{Path(tmp) / 'Incomplete'}\n{runtime}\n", returncode=0)
            with patch.object(gitops.os, "environ", env), \
                 patch.object(gitops.shutil, "which", return_value=None), \
                 patch.object(gitops.subprocess, "run", return_value=result) as query:
                gitops.prepare_git()
            self.assertEqual(env["PATH"], str(git.parent))
            self.assertIn("Get-AppxPackage", query.call_args.args[0][-1])


@unittest.skipUnless(os.name == "nt", "Windows Python selection")
class ExecutorEnvironmentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.alias = self.home / "Local/Microsoft/WindowsApps/python.exe"
        self.native = self.home / "native/bin/python.exe"
        self.cache = self.home / ".cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe"
        for exe in (self.alias, self.native, self.cache):
            exe.parent.mkdir(parents=True)
            exe.touch()

    def select(self, first, *later):
        entries = [str(exe.parent) for exe in (first, *later)]
        parent_env = {"LOCALAPPDATA": str(self.home / "Local"), "PATH": os.pathsep.join(entries),
                      "EXISTING_SETTING": "keep"}
        original = parent_env.copy()
        with patch.object(codex_appserver.os, "environ", parent_env), \
             patch.object(codex_appserver.shutil, "which", return_value=str(first)), \
             patch.object(Path, "home", return_value=self.home):
            child = codex_appserver.windows_executor_env()
        self.assertEqual(parent_env, original)
        if child is not None:
            self.assertIsNot(child, parent_env)
            self.assertEqual(child["EXISTING_SETTING"], "keep")
            self.assertEqual(child["PATH"].split(os.pathsep)[1:], entries)
        return child

    def test_already_selected_native_python_inherits_parent_environment(self):
        self.assertIsNone(self.select(self.native, self.alias))

    def test_alias_prefers_a_native_interpreter_later_on_path_over_cache(self):
        child = self.select(self.alias, self.native)
        self.assertEqual(child["PATH"].split(os.pathsep)[0], str(self.native.parent))

    def test_alias_uses_cached_interpreter_when_path_has_no_native_python(self):
        child = self.select(self.alias)
        self.assertEqual(child["PATH"].split(os.pathsep)[0], str(self.cache.parent))


@unittest.skipUnless(os.name == "nt", "Windows Codex startup")
class WindowsCommandTests(unittest.IsolatedAsyncioTestCase):
    async def check_command(self, cfg, expected_args):
        from groupchat.agents import windows_job

        exe = r"C:\test tools\codex.exe"
        spawn = AsyncMock(side_effect=FileNotFoundError("offline spawn boundary"))
        with tempfile.TemporaryDirectory() as tmp:
            runner = codex_appserver.CodexAppServer("Codex", "", cfg, Path(tmp), Mock())
            with patch.object(codex_appserver, "find_codex", return_value=exe), \
                 patch.object(windows_job, "WindowsJob", return_value=SimpleNamespace(stop=AsyncMock())), \
                 patch.object(codex_appserver.asyncio, "create_subprocess_exec", spawn):
                with self.assertRaisesRegex(FileNotFoundError, "offline spawn boundary"):
                    await runner.start()
            spawn.assert_awaited_once()
            self.assertEqual(spawn.await_args.args, (exe, "app-server", *expected_args))

    async def test_shipped_config_enables_prefer_mxc(self):
        config = Path(__file__).resolve().parents[1] / "config.json"
        executor = json.loads(config.read_text(encoding="utf-8"))["executors"][0]
        await self.check_command(executor, ["-c", "features.prefer_mxc=true"])

    async def test_explicit_false_and_omitted_flag_preserve_extra_args(self):
        for cfg in ({"prefer_mxc": False}, {}):
            with self.subTest(cfg=cfg):
                await self.check_command({**cfg, "extra_args": ["--listen", "stdio://"]},
                                         ["--listen", "stdio://"])
