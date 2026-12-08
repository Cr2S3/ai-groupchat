import asyncio
import json
import shutil
import socket
import sys
import tempfile
import threading
import unittest
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import run


class AutoWorkspaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_managed_child_reopens_its_chat_in_the_hub_offline_and_online(self):
        with tempfile.TemporaryDirectory() as temp:
            hub = (Path(temp) / "群聊项目").resolve()
            data = hub / ".groupchat"
            git = run.Git(hub, enabled=False)
            manager = run.ChatManager(run.DEMO_CONFIG, hub, git)
            chat_id = str(uuid.uuid4())
            try:
                await manager.create(chat_id)
                child = manager.orch.ws
                await manager.select("default")
            finally:
                await manager.close()

            with patch.object(sys, "argv", ["run.py", "-w", str(child)]), \
                    patch.object(run, "prepare_git"), patch.object(run, "serve", new_callable=AsyncMock) as serve:
                await run.main()
                args, _, workspace, state_dir, _ = serve.await_args.args
                self.assertEqual((workspace, state_dir, args.chat_id), (hub, data, chat_id))
            with patch.object(sys, "argv", ["run.py", "-w", str(child), "--open-in", "claude"]), \
                    patch.object(run, "open_in_app") as launch:
                await run.main()
                launch.assert_called_once_with("claude", child)

            server_args = SimpleNamespace(port=None, auto_workspace=True, pick_workspace=False,
                                          demo=False, no_browser=True, goal=None)
            server = asyncio.create_task(run.serve(server_args, run.DEMO_CONFIG, hub, data, git))
            try:
                for _ in range(120):
                    if server.done():
                        await server
                    if (data / "instance.json").is_file():
                        break
                    await asyncio.sleep(.025)
                self.assertTrue((data / "instance.json").is_file())
                with patch.object(run.webbrowser, "open") as opened:
                    self.assertTrue(await asyncio.to_thread(run.open_existing_chat, data, False, chat_id))
                    opened.assert_called_once()
                self.assertEqual(run.selected_workspace(hub), child)
                self.assertFalse((child / ".groupchat" / "chats.sqlite3").exists())
            finally:
                server.cancel()
                await asyncio.wait_for(asyncio.gather(server, return_exceptions=True), 5)

    async def test_app_shortcuts_open_the_project_without_starting_a_chat_server(self):
        with tempfile.TemporaryDirectory() as temp:
            shared = Path(temp) / "Codex" / "群聊项目"
            custom = Path(temp) / "自选项目"
            for app, args, expected in [("claude", [], shared), ("codex", ["-w", str(custom)], custom)]:
                with self.subTest(app=app), patch.object(sys, "argv", ["run.py", "--open-in", app, *args]), \
                        patch.object(run, "default_workspace", return_value=shared), \
                        patch.object(run, "open_in_app") as open_app, patch.object(run, "pick_workspace") as picker, \
                        patch.object(run, "prepare_git") as git, patch.object(run, "serve", new_callable=AsyncMock) as serve:
                    open_app.side_effect = lambda name, path: self.assertTrue(path.is_dir())
                    await run.main()
                    open_app.assert_called_once_with(app, expected.resolve())
                    picker.assert_not_called()
                    git.assert_not_called()
                    serve.assert_not_awaited()

    async def test_default_launch_creates_project_and_reopens_it_while_running(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp) / "Codex" / "群聊项目"
            data = project / ".groupchat"
            with patch.object(sys, "argv", ["run.py"]), patch.object(run, "default_workspace", return_value=project), \
                    patch.object(run, "pick_workspace") as picker, patch.object(run, "prepare_git"), \
                    patch.object(run.Git, "validate_workspace", new_callable=AsyncMock), \
                    patch.object(run, "open_existing_chat", return_value=True) as reopen, \
                    patch.object(run, "serve", new_callable=AsyncMock) as serve:
                await run.main()
                args, cfg, workspace, state_dir, _ = serve.await_args.args
                self.assertTrue(project.is_dir())
                self.assertEqual((workspace, state_dir), (project.resolve(), data.resolve()))
                self.assertTrue(args.auto_workspace)
                self.assertIsNone(args.goal)
                self.assertEqual(cfg["lead"]["type"], "claude")
                with run.workspace_lock(data):
                    await run.main()
                picker.assert_not_called()
                serve.assert_awaited_once()
                reopen.assert_called_once_with(data.resolve(), False, None)

    async def test_explicit_workspace_remains_independent_of_default(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp) / "自选项目"
            with patch.object(sys, "argv", ["run.py", "-w", str(project)]), \
                    patch.object(run, "default_workspace") as default, patch.object(run, "pick_workspace") as picker, \
                    patch.object(run, "prepare_git"), patch.object(run.Git, "validate_workspace", new_callable=AsyncMock), \
                    patch.object(run, "serve", new_callable=AsyncMock) as serve:
                await run.main()
                self.assertEqual(serve.await_args.args[2], project.resolve())
                self.assertFalse(serve.await_args.args[0].auto_workspace)
                default.assert_not_called()
                picker.assert_not_called()


class ProjectPickerTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_returns_before_loading_config_or_starting_server(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            argv = ["run.py", "--pick-workspace", "--config", str(root / "missing.json")]
            with patch.object(sys, "argv", argv), patch.object(run, "pick_workspace", return_value=None), \
                    patch.object(run, "prepare_git") as prepare, patch.object(run, "serve", new_callable=AsyncMock) as serve:
                await run.main()
            prepare.assert_not_called()
            serve.assert_not_awaited()
            self.assertEqual(list(root.iterdir()), [])

    async def test_selected_project_is_passed_to_real_mode_without_an_initial_goal(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp) / "样品 A & B (50%!)"
            project.mkdir()
            with patch.object(sys, "argv", ["run.py", "--pick-workspace"]), \
                    patch.object(run, "pick_workspace", return_value=project), patch.object(run, "prepare_git"), \
                    patch.object(run.Git, "validate_workspace", new_callable=AsyncMock), \
                    patch.object(run, "serve", new_callable=AsyncMock) as serve:
                await run.main()
            serve.assert_awaited_once()
            args, cfg, workspace, data, _ = serve.await_args.args
            self.assertEqual(workspace, project.resolve())
            self.assertEqual(data, project.resolve() / ".groupchat")
            self.assertIsNone(args.goal)
            self.assertEqual(cfg["lead"]["type"], "claude")


class ExistingChatTests(unittest.TestCase):
    identity = "1234567890abcdef1234567890abcdef"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name) / "project" / ".groupchat"
        self.data.mkdir(parents=True)

    def write_instance(self, port, identity, *, demo=False):
        saved = {"port": port, "id": identity, "workspace": str(self.data.parent.resolve()), "demo": demo}
        (self.data / "instance.json").write_text(json.dumps(saved), encoding="utf-8")

    @contextmanager
    def instance_server(self):
        seen = []
        identity = self.identity

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                body = json.dumps({"id": identity}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            thread.start()
            try:
                yield server.server_port, seen
            finally:
                server.shutdown()
                thread.join()

    def test_only_matching_instance_on_loopback_opens_browser(self):
        with self.instance_server() as (port, seen), patch.object(run.webbrowser, "open", return_value=True) as opened:
            self.write_instance(port, "fedcba0987654321fedcba0987654321")
            self.assertFalse(run.open_existing_chat(self.data))
            opened.assert_not_called()
            self.write_instance(port, self.identity)
            self.assertTrue(run.open_existing_chat(self.data))
            opened.assert_called_once()
            self.assertEqual(opened.call_args.args[0].rstrip("/"), f"http://127.0.0.1:{port}")
            self.assertEqual(seen, ["/api/instance", "/api/instance"])

    def test_copied_workspace_does_not_reopen_original_project(self):
        with self.instance_server() as (port, _), patch.object(run.webbrowser, "open") as opened:
            self.write_instance(port, self.identity)
            copied = self.data.parent.with_name("copy")
            shutil.copytree(self.data.parent, copied)
            self.assertFalse(run.open_existing_chat(copied / ".groupchat"))
            opened.assert_not_called()

    def test_live_demo_cannot_be_reopened_as_real_chat(self):
        with self.instance_server() as (port, seen), patch.object(run.webbrowser, "open") as opened:
            self.write_instance(port, self.identity, demo=True)
            with self.assertRaisesRegex(run.WorkspaceBusy, "演示"):
                run.open_existing_chat(self.data)
            opened.assert_not_called()
            self.assertEqual(seen, ["/api/instance"])

    def test_closed_or_invalid_port_does_not_open_browser(self):
        with socket.socket() as unused, patch.object(run.webbrowser, "open") as opened:
            unused.bind(("127.0.0.1", 0))
            for port in [unused.getsockname()[1], 0, 65536, "http://example.invalid/"]:
                with self.subTest(port=port):
                    self.write_instance(port, "1234567890abcdef1234567890abcdef")
                    self.assertFalse(run.open_existing_chat(self.data))
            opened.assert_not_called()
