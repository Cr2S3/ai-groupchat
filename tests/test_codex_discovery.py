"""Codex 自动发现、会话恢复退回新会话、工作区位置检查、提示词里的完整路径要求。"""
import asyncio
from contextlib import ExitStack
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from groupchat.agents.codex_appserver import CodexAppServer, RpcReplyError, find_codex
from groupchat.board import Task
from groupchat.bus import Bus
from groupchat.gitops import Git, WorkspaceError
from run import Board, DEMO_CONFIG, Orchestrator


class DiscoveryTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows packaged Codex")
    def test_registered_app_wins_over_stale_desktop_cache_but_not_a_pinned_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            cached = Path(tmp, "OpenAI/Codex/bin/old/codex.exe")
            package = Path(tmp, "Codex 更新")
            current = package / "app/resources/codex.exe"
            for exe in (cached, current):
                exe.parent.mkdir(parents=True)
                exe.touch()
            with mock.patch("os.environ", {"LOCALAPPDATA": tmp}), \
                    mock.patch("groupchat.agents.codex_appserver.install_locations",
                               return_value=[Path(tmp, "incomplete"), package]) as query, \
                    mock.patch("shutil.which", return_value=None) as which:
                self.assertEqual(find_codex(), str(current))
                query.assert_called_once_with("OpenAI.Codex")
                which.return_value = str(cached)
                self.assertEqual(find_codex("codex.exe"), str(current))
                query.reset_mock()
                self.assertEqual(find_codex(str(cached)), str(cached))
                which.return_value = str(Path(tmp, "npm/codex.cmd"))
                self.assertEqual(find_codex(), which.return_value)
                query.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows packaged Codex")
    def test_package_query_failure_keeps_legacy_install_working(self):
        with tempfile.TemporaryDirectory() as tmp:
            cached = Path(tmp, "OpenAI/Codex/bin/old/codex.exe")
            cached.parent.mkdir(parents=True)
            cached.touch()
            for error in (OSError(), subprocess.TimeoutExpired("powershell", 10)):
                with self.subTest(error=error), mock.patch("os.environ", {"LOCALAPPDATA": tmp}), \
                        mock.patch("shutil.which", return_value=None), \
                        mock.patch("groupchat.agents.codex_appserver.install_locations", side_effect=error):
                    self.assertEqual(find_codex(), str(cached))

    def test_picks_newest_desktop_app_binary_when_not_on_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = Path(tmp, "OpenAI", "Codex", "bin", "aaaa", "codex.exe")
            new = Path(tmp, "OpenAI", "Codex", "bin", "bbbb", "codex.exe")
            for i, p in enumerate((old, new)):
                p.parent.mkdir(parents=True)
                p.write_text("x")
                os.utime(p, (time.time() + i * 100,) * 2)
            with mock.patch("shutil.which", return_value=None), mock.patch("os.environ", {"LOCALAPPDATA": tmp}):
                self.assertEqual(find_codex("codex"), str(new))

    def test_explicit_path_wins_and_missing_gives_clear_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp, "my-codex.exe")
            exe.write_text("x")
            self.assertEqual(find_codex(str(exe)), str(exe))
            with mock.patch("shutil.which", return_value=None), mock.patch("os.environ", {"LOCALAPPDATA": tmp}):
                with self.assertRaisesRegex(FileNotFoundError, "找不到 Codex"):
                    find_codex("codex")


class ResumeFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_connection_failure_is_not_a_new_assignment(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
            bus = Bus(Path(tmp, "chat.db"))
            cleanup.callback(bus.db.close)
            ex = CodexAppServer("Codex", "", {}, Path(tmp), bus)
            ex._request = mock.AsyncMock(side_effect=ConnectionError("connection closed"))
            task = Task(1, "t", "Codex", "do it", thread_id="old-thread")
            with self.assertRaises(ConnectionError):
                await ex.run(task, "prompt")
            ex._request.assert_awaited_once()
            self.assertEqual(task.thread_id, "old-thread")

    def test_failed_file_change_is_labeled_as_failed(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
            bus = Bus(Path(tmp, "chat.db"))
            cleanup.callback(bus.db.close)
            ex = CodexAppServer("Codex", "", {}, Path(tmp), bus)
            ex._on_item_completed({"type":"fileChange", "status":"failed",
                                   "changes":[{"path":"hello.py"}]}, {}, "")
            self.assertIn("文件操作失败", bus.history()[-1]["text"])

    async def test_any_resume_error_falls_back_to_new_thread(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
            bus = Bus(Path(tmp, "chat.db"))
            cleanup.callback(bus.db.close)
            ex = CodexAppServer("Codex", "", {}, Path(tmp), bus)
            calls = []

            async def rpc(method, params, timeout):
                calls.append(method)
                if method == "thread/resume":
                    raise RpcReplyError("Codex thread/resume 出错：{'message': 'invalid params: something new'}")
                if method == "thread/start":
                    return {"thread": {"id": "fresh"}}
                if method == "turn/start":
                    ex._route("turn/completed", {"threadId": "fresh", "turn": {"id": "t1", "status": "completed"}})
                    return {"turn": {"id": "t1"}}
                return {}
            ex._request = rpc
            task = Task(id=1, title="x", assignee="Codex", instructions="i", thread_id="old-thread")
            res = await asyncio.wait_for(ex.run(task, "prompt"), 5)
            self.assertTrue(res.ok)
            self.assertEqual(calls, ["thread/resume", "thread/start", "turn/start"])
            self.assertEqual(task.thread_id, "fresh")
            self.assertTrue(any("新开一个会话" in m["text"] for m in bus.history()))


class WorkspaceTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(os.name == "nt", "Windows off-mode launch")
    async def test_off_mode_completes_handshake(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
            ws = Path(tmp)
            (ws / "app-server").write_text(
                "import json, sys\n"
                "for line in sys.stdin:\n"
                "    msg = json.loads(line)\n"
                "    if 'id' in msg: print(json.dumps({'id': msg['id'], 'result': {}}), flush=True)\n",
                encoding="utf-8")
            bus = Bus(ws / "chat.db")
            cleanup.callback(bus.db.close)
            ex = CodexAppServer("Codex", "", {"command": sys.executable, "windows_job": "off"}, ws, bus)
            try:
                await asyncio.wait_for(ex.start(), 5)
                self.assertTrue(ex.alive())
                self.assertIsNone(ex._job)
            finally:
                await ex.stop()

    async def test_cli_rejects_nested_workspace_before_creating_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            await Git(Path(tmp))._run("init", "-q")
            sub = Path(tmp, "sub")
            sub.mkdir()
            runner = Path(__file__).resolve().parents[1] / "run.py"
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-X", "utf8", str(runner), "--demo", "--no-browser", "-w", str(sub),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            out, err = await asyncio.wait_for(proc.communicate(), 5)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("仓库根目录", err.decode("utf-8"))
            self.assertNotIn("已启动", out.decode("utf-8"))
            self.assertFalse((sub / ".groupchat").exists())

    async def test_subfolder_of_existing_repo_gives_friendly_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            await Git(Path(tmp))._run("init", "-q")
            sub = Path(tmp, "sub")
            sub.mkdir()
            with self.assertRaisesRegex(WorkspaceError, "仓库根目录"):
                await Git(sub).ensure_repo()

    async def test_task_prompt_demands_absolute_paths(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
            ws = Path(tmp)
            bus = Bus(ws / ".groupchat" / "chat.db")
            cleanup.callback(bus.db.close)
            o = Orchestrator(DEMO_CONFIG, ws, bus, Board(ws / ".groupchat" / "board.json"), Git(ws))
            o.dispatch("Codex", "t", "do it", ["ok"], [], [])
            prompt = o._task_prompt(o.board.get(1))
            self.assertIn("完整路径", prompt)
            self.assertIn(str(ws), prompt)


if __name__ == "__main__":
    unittest.main()
