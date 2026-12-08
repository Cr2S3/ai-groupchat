"""Exercise the desktop server's chat lifecycle over loopback without calling models."""
import asyncio
import copy
import http.client
import json
import sqlite3
import sys
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import run
from groupchat.agents.base import ExecResult
from groupchat.agents.mock import MockExecutor, MockLead
from test_attachments import multipart


class ChatHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ws = Path(temp.name).resolve() / "共享项目"
        self.data = self.ws / ".groupchat"
        self.data.mkdir(parents=True)
        self.cfg = copy.deepcopy(run.DEMO_CONFIG)
        self.job = None
        self.git = run.Git(self.ws, enabled=False)
        self.addAsyncCleanup(self.stop_server)

    async def start_server(self):
        args = SimpleNamespace(port=None, auto_workspace=True, pick_workspace=False,
                               demo=False, no_browser=True, goal=None)
        self.job = asyncio.create_task(run.serve(args, self.cfg, self.ws, self.data, self.git))
        for _ in range(200):
            if self.job.done():
                await self.job
                self.fail("server exited before publishing a port")
            if (self.data / "instance.json").exists():
                self.port = json.loads((self.data / "instance.json").read_text(encoding="utf-8"))["port"]
                return
            await asyncio.sleep(.025)
        self.fail("server did not publish a port")

    async def stop_server(self):
        if self.job:
            self.job.cancel()
            await asyncio.wait_for(asyncio.gather(self.job, return_exceptions=True), 5)
            self.job = None

    async def request(self, method, path, obj=None, *, chat=None, body=b"", mime="application/json"):
        if obj is not None:
            body = json.dumps(obj).encode()
        def send():
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            headers = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": mime}
            if chat is not None:
                headers["X-GroupChat-Chat"] = chat
            try:
                conn.request(method, path, body, headers)
                response = conn.getresponse()
                status, data = response.status, response.read()
                return status, json.loads(data)
            finally:
                conn.close()
        return await asyncio.to_thread(send)

    async def snapshot(self, chat_id, *, until=None):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            writer.write(f"GET /api/events?chat={chat_id} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
            await writer.drain()
            headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            self.assertIn(b"200 OK", headers)
            events = []
            while True:
                line = await asyncio.wait_for(reader.readline(), 8)
                self.assertTrue(line, events)
                if line.startswith(b"data: "):
                    events.append(json.loads(line[6:]))
                    done = until(events) if until else events[-1]["op"] in ("history_done", "chat_changed")
                    if done:
                        return events
        finally:
            writer.close()
            await writer.wait_closed()

    @staticmethod
    def workspace_for(listing, chat_id):
        return Path(next(item["workspace"] for item in listing["chats"] if item["id"] == chat_id))

    async def test_legacy_project_new_chat_idempotent_restart_and_restore(self):
        old_file = self.data / "attachments" / "old" / "plan.txt"
        old_file.parent.mkdir(parents=True)
        old_file.write_text("原始资料", encoding="utf-8")
        attach = {"name": old_file.name, "path": old_file.relative_to(self.ws).as_posix(), "size": old_file.stat().st_size}
        bus = run.Bus(self.data / "chat.db")
        try:
            bus.post("你", "旧对话里发过的附件", human=True, attachments=[attach])
        finally:
            bus.db.close()
        board = run.Board(self.data / "board.json")
        board.goal = "升级前的目标"
        board.add(title="旧任务", instructions="读资料", assignee="Codex", status="done")
        await self.start_server()
        status, listing = await self.request("GET", "/api/chats")
        self.assertEqual(status, 200)
        self.assertEqual(listing["active"], "default")
        self.assertEqual([c["id"] for c in listing["chats"]], ["default"])
        self.assertEqual(self.workspace_for(listing, "default"), self.ws)

        new = str(uuid.uuid4())
        history_loaded = asyncio.Event()
        def switched(events):
            if events[-1]["op"] == "history_done":
                history_loaded.set()
            return events[-1]["op"] == "chat_changed"
        existing_tab = asyncio.create_task(self.snapshot("default", until=switched))
        self.addCleanup(existing_tab.cancel)
        await asyncio.wait_for(history_loaded.wait(), 3)
        responses = await asyncio.gather(*(self.request("POST", "/api/chats", {"request_id": new}, chat="default") for _ in range(2)))
        for status, listing in responses:
            self.assertEqual(status, 200, listing)
            self.assertEqual(listing["active"], new)
            self.assertCountEqual([c["id"] for c in listing["chats"]], ["default", new])
        workspace = self.workspace_for(listing, new)
        self.assertEqual(self.workspace_for(responses[0][1], new), workspace)
        self.assertTrue(workspace.is_dir())
        self.assertNotEqual(workspace, self.ws)
        self.assertNotIn(".groupchat", workspace.parts)
        self.assertEqual((await existing_tab)[-1]["active"], new)
        events = await self.snapshot(new)
        self.assertEqual(events[0]["board"], {"goal": "", "tasks": []})
        self.assertFalse(any(e.get("meta", {}).get("human") for e in events))
        stale, = await self.snapshot("default")
        self.assertEqual((stale["op"], stale["active"]), ("chat_changed", new))

        await self.stop_server()
        await self.start_server()
        restarted = (await self.request("GET", "/api/chats"))[1]
        self.assertEqual(restarted["active"], new)
        self.assertEqual(self.workspace_for(restarted, new), workspace)
        status, listing = await self.request("POST", "/api/chats/select", {"id": "default"}, chat=new)
        self.assertEqual(status, 200, listing)
        events = await self.snapshot("default")
        self.assertEqual(events[0]["board"]["goal"], "升级前的目标")
        self.assertEqual(events[0]["board"]["tasks"][0]["title"], "旧任务")
        restored, = [e for e in events if e.get("meta", {}).get("human")]
        self.assertEqual(restored["meta"]["attachments"], [attach])
        self.assertEqual(old_file.read_text(encoding="utf-8"), "原始资料")

    async def test_v350_nondefault_chat_keeps_its_original_shared_project(self):
        legacy = str(uuid.uuid4())
        with closing(sqlite3.connect(self.data / "chats.sqlite3")) as catalog, catalog:
            catalog.execute("""CREATE TABLE chats(seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL DEFAULT '', created REAL NOT NULL, round_count INTEGER NOT NULL DEFAULT 0,
                cost REAL NOT NULL DEFAULT 0, paused INTEGER NOT NULL DEFAULT 0)""")
            catalog.execute("CREATE TABLE selection(singleton INTEGER PRIMARY KEY, chat_id TEXT NOT NULL)")
            catalog.executemany("INSERT INTO chats(id,created) VALUES (?, 1)", [("default",), (legacy,)])
            catalog.execute("INSERT INTO selection VALUES (1,?)", (legacy,))
        old_data = self.data / "chats" / legacy
        old_data.mkdir(parents=True)
        board = run.Board(old_data / "board.json")
        board.goal = "升级前的任务"
        board.save()
        original = self.ws / "既有产物.txt"
        original.write_text("保留原路径", encoding="utf-8")
        await self.start_server()
        listing = (await self.request("GET", "/api/chats"))[1]
        self.assertEqual(listing["active"], legacy)
        self.assertEqual(self.workspace_for(listing, legacy), self.ws)
        self.assertEqual((await self.snapshot(legacy))[0]["board"]["goal"], board.goal)
        new = str(uuid.uuid4())
        status, listing = await self.request("POST", "/api/chats", {"request_id": new}, chat=legacy)
        self.assertEqual(status, 200, listing)
        self.assertNotEqual(self.workspace_for(listing, new), self.ws)
        self.assertFalse((self.workspace_for(listing, new) / original.name).exists())
        status, listing = await self.request("POST", "/api/chats/select", {"id": legacy}, chat=new)
        self.assertEqual(status, 200, listing)
        self.assertEqual(self.workspace_for(listing, legacy), self.ws)
        self.assertEqual(original.read_text(encoding="utf-8"), "保留原路径")

    async def test_web_and_offline_shortcuts_use_selected_project(self):
        await self.start_server()
        new = str(uuid.uuid4())
        status, listing = await self.request("POST", "/api/chats", {"request_id": new}, chat="default")
        self.assertEqual(status, 200, listing)
        selected = self.workspace_for(listing, new)
        with patch("groupchat.web.launch_project") as launch:
            for target in ("folder", "codex", "claude"):
                status, answer = await self.request("POST", "/api/project/open", {"target": target}, chat=new)
                self.assertEqual(status, 200, answer)
                launch.assert_called_once_with(target, selected)
                launch.reset_mock()
            status, _ = await self.request("POST", "/api/project/open", {"target": "folder"}, chat="default")
            self.assertEqual(status, 409)
            status, _ = await self.request("POST", "/api/project/open", {"target": "unknown"}, chat=new)
            self.assertTrue(400 <= status < 500)
            status, _ = await self.request("POST", "/api/project/open", {"target": "folder", "workspace": str(self.ws)}, chat=new)
            self.assertEqual(status, 400)
            launch.assert_not_called()
        await self.stop_server()
        for target in ("codex", "claude"):
            with patch.object(sys, "argv", ["run.py", "--open-in", target]), \
                    patch.object(run, "default_workspace", return_value=self.ws), \
                    patch.object(run, "open_in_app") as launch:
                await run.main()
                launch.assert_called_once_with(target, selected)

    async def test_preexisting_user_directory_is_neither_adopted_nor_hidden_by_git(self):
        self.git = run.Git(self.ws)
        await self.start_server()
        await self.request("GET", "/api/chats")
        occupied = self.ws / "对话项目" / "我自己的目录"
        occupied.mkdir(parents=True)
        user_file = occupied / "keep.txt"
        user_file.write_text("user", encoding="utf-8")
        new = str(uuid.uuid4())
        status, listing = await self.request("POST", "/api/chats", {"request_id": new}, chat="default")
        self.assertEqual(status, 200, listing)
        selected = self.workspace_for(listing, new)
        self.assertNotEqual(selected, occupied)
        self.assertEqual(selected.parent, occupied.parent)
        self.assertEqual(user_file.read_text(encoding="utf-8"), "user")
        self.assertEqual(await self.git._run("check-ignore", "--", str(user_file), check=False), "")
        self.assertIn("keep.txt", await self.git._run("ls-files", "--others", "--exclude-standard"))

    async def test_moved_project_is_not_silently_replaced_on_select(self):
        await self.start_server()
        new = str(uuid.uuid4())
        status, listing = await self.request("POST", "/api/chats", {"request_id": new}, chat="default")
        self.assertEqual(status, 200, listing)
        selected = self.workspace_for(listing, new)
        marker = selected / "用户文件.txt"
        marker.write_text("保留", encoding="utf-8")
        self.assertEqual((await self.request("POST", "/api/chats/select", {"id": "default"}, chat=new))[0], 200)
        moved = selected.with_name("用户移动的项目")
        selected.rename(moved)
        status, error = await self.request("POST", "/api/chats/select", {"id": new}, chat="default")
        self.assertEqual(status, 409, error)
        self.assertFalse(selected.exists())
        self.assertEqual((moved / marker.name).read_text(encoding="utf-8"), "保留")
        self.assertEqual((await self.request("GET", "/api/chats"))[1]["active"], "default")

    async def test_stale_or_unscoped_mutations_cannot_reach_another_chat(self):
        await self.start_server()
        new = str(uuid.uuid4())
        self.assertEqual((await self.request("POST", "/api/chats", {"request_id": new}, chat="default"))[0], 200)
        body, mime = multipart([("过期.bin", b"old tab")])
        for chat in ("default", None):
            for path, obj in [("/api/say", {"text": "另一标签页"}), ("/api/pause", {}), ("/api/stop", {}),
                              ("/api/models", {"models": {}}), ("/api/chats", {"request_id": str(uuid.uuid4())})]:
                with self.subTest(chat=chat, path=path):
                    status, result = await self.request("POST", path, obj, chat=chat)
                    self.assertEqual(status, 409, result)
            status, result = await self.request("POST", "/api/say", chat=chat, body=body, mime=mime)
            self.assertEqual(status, 409, result)
        self.assertFalse(list(self.ws.rglob("过期.bin")))
        events = await self.snapshot(new)
        self.assertFalse(events[0]["state"]["paused"])
        self.assertFalse(any(e.get("meta", {}).get("human") for e in events))
        self.assertEqual(len((await self.request("GET", "/api/chats"))[1]["chats"]), 2)

    async def test_reopening_a_chat_rebuilds_only_its_own_model_context(self):
        prompts = asyncio.Queue()
        async def answer(lead, prompt):
            lead.h.finish("收到")
            prompts.put_nowait(prompt)

        with patch.object(MockLead, "step", answer):
            await self.start_server()
            self.assertEqual((await self.request("POST", "/api/say", {"text": "only-in-first"}, chat="default"))[0], 200)
            self.assertIn("only-in-first", await asyncio.wait_for(prompts.get(), 3))
            new = str(uuid.uuid4())
            self.assertEqual((await self.request("POST", "/api/chats", {"request_id": new}, chat="default"))[0], 200)
            self.assertEqual((await self.request("POST", "/api/say", {"text": "only-in-second"}, chat=new))[0], 200)
            second = await asyncio.wait_for(prompts.get(), 3)
            self.assertIn("only-in-second", second)
            self.assertNotIn("only-in-first", second)
            self.assertEqual((await self.request("POST", "/api/chats/select", {"id": "default"}, chat=new))[0], 200)
            self.assertEqual((await self.request("POST", "/api/say", {"text": "follow-up"}, chat="default"))[0], 200)
            restored = await asyncio.wait_for(prompts.get(), 3)
            self.assertIn("only-in-first", restored)
            self.assertIn("follow-up", restored)
            self.assertNotIn("only-in-second", restored)

    async def test_failed_model_start_leaves_original_chat_available(self):
        await self.start_server()
        new = str(uuid.uuid4())
        async def fail_new(lead):
            if lead.h.chat_id == new:
                raise RuntimeError("model unavailable")
        with patch.object(MockLead, "start", fail_new):
            status, result = await self.request("POST", "/api/chats", {"request_id": new}, chat="default")
            self.assertEqual(status, 500, result)
        status, listing = await self.request("GET", "/api/chats")
        self.assertEqual(status, 200)
        self.assertEqual(listing["active"], "default")
        self.assertEqual(len(listing["chats"]), 1)
        self.assertFalse((await self.snapshot("default"))[0]["state"]["busy"])
        self.assertEqual((await self.request("POST", "/api/chats", {"request_id": new}, chat="default"))[0], 200)

    async def test_switch_while_an_attachment_is_still_arriving(self):
        await self.start_server()
        body, mime = multipart([("ongoing.dat", b"x" * 8192)])
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            head = (f"POST /api/say HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                    f"Content-Type: {mime}\r\nContent-Length: {len(body)}\r\n"
                    "X-GroupChat-Chat: default\r\n\r\n")
            writer.write(head.encode() + body[:-2048])
            await writer.drain()
            for _ in range(200):
                if list((self.data / "attachments").glob(".incoming-*")):
                    break
                await asyncio.sleep(.01)
            self.assertTrue(list((self.data / "attachments").glob(".incoming-*")))
            new = str(uuid.uuid4())
            status, result = await self.request("POST", "/api/chats", {"request_id": new}, chat="default")
            self.assertEqual(status, 200, result)
            writer.write(body[-2048:])
            await writer.drain()
            response = await asyncio.wait_for(reader.read(), 3)
            self.assertTrue(response.startswith(b"HTTP/1.1 409 "), response)
            self.assertFalse(list((self.data / "attachments").iterdir()))
            self.assertFalse(any(e.get("meta", {}).get("human") for e in await self.snapshot(new)))
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_busy_switch_and_diff_evidence_isolation(self):
        self.git = run.Git(self.ws)
        started, release = asyncio.Event(), asyncio.Event()
        lead_directories = {}
        async def decide(lead, prompt):
            board = lead.h.board
            lead_directories[lead.h.chat_id] = lead.workspace
            if not board.tasks:
                lead.h.dispatch("Codex", "记录目标", board.goal, ["检查输出"], ["result.txt"], [], "first")
                return
            for t in board.in_status("review"):
                lead.h.review(t.id, "accept", "已检查")
            lead.h.finish("完成")

        async def execute(executor, task, prompt):
            started.set()
            await release.wait()
            (executor.workspace / "result.txt").write_text(task.instructions, encoding="utf-8")
            return ExecResult(True, "written")

        async def wait_finished(chat):
            def complete(events):
                board = next((e for e in reversed(events) if e["op"] == "board"), None)
                return board and not board["state"]["busy"] and any(e.get("meta", {}).get("final") for e in events)
            events = await asyncio.wait_for(self.snapshot(chat, until=complete), 15)
            board = next(e["board"] for e in reversed(events) if e["op"] == "board")
            task, = board["tasks"]
            self.assertEqual((task["id"], task["status"]), (1, "done"))
            return task["last_diff"]

        with patch.object(MockLead, "step", decide), patch.object(MockExecutor, "run", execute):
            await self.start_server()
            try:
                new = str(uuid.uuid4())
                first_chat = str(uuid.uuid4())
                status, listing = await self.request("POST", "/api/chats", {"request_id": first_chat}, chat="default")
                self.assertEqual(status, 200, listing)
                provisional = self.workspace_for(listing, first_chat)
                request_id = str(uuid.uuid4())
                data, mime = multipart([("源数据.bin", b"old-marker")], text="old-marker", request_id=request_id)
                self.assertEqual((await self.request("POST", "/api/say", chat=first_chat, body=data, mime=mime))[0], 200)
                await asyncio.wait_for(started.wait(), 8)
                project_a = self.workspace_for((await self.request("GET", "/api/chats"))[1], first_chat)
                self.assertTrue(project_a.name.startswith("old-marker · "))
                self.assertFalse(provisional.exists())
                status, error = await self.request("POST", "/api/chats", {"request_id": new}, chat=first_chat)
                self.assertEqual(status, 409, error)
                self.assertEqual((await self.request("GET", "/api/chats"))[1]["active"], first_chat)
                release.set()
                first = project_a / await wait_finished(first_chat)
                before = first.read_bytes()
                self.assertIn(b"old-marker", before)
                status, listing = await self.request("POST", "/api/chats", {"request_id": new}, chat=first_chat)
                self.assertEqual(status, 200, listing)
                data, mime = multipart([("源数据.bin", b"new-marker")], text="new-marker", request_id=request_id)
                self.assertEqual((await self.request("POST", "/api/say", chat=new, body=data, mime=mime))[0], 200)
                project_b = self.workspace_for((await self.request("GET", "/api/chats"))[1], new)
                self.assertTrue(project_b.name.startswith("new-marker · "))
                self.assertNotEqual(project_a, project_b)
                second = project_b / await wait_finished(new)
                self.assertNotEqual(first, second)
                self.assertIn(b"+new-marker", second.read_bytes())
                self.assertEqual(first.read_bytes(), before)
                for chat_id, project, marker in ((first_chat, project_a, "old-marker"), (new, project_b, "new-marker")):
                    with self.subTest(project=project):
                        self.assertEqual(lead_directories[chat_id], project)
                        self.assertTrue((project / "result.txt").read_text(encoding="utf-8").startswith(marker))
                        attachment, = (project / ".groupchat" / "attachments").rglob("源数据.bin")
                        self.assertEqual(attachment.read_bytes(), marker.encode())
                        repo = run.Git(project)
                        root = (await repo._run("rev-parse", "--show-toplevel")).strip()
                        self.assertEqual(Path(root).resolve(), project)
                        refs = await repo._run("for-each-ref", "--format=%(refname)", "refs/groupchat")
                        self.assertEqual(sum(name.endswith("/before") for name in refs.splitlines()), 1, refs)
                self.assertFalse((self.ws / "result.txt").exists())
                self.assertEqual((await self.git._run("status", "--porcelain")).strip(), "")
            finally:
                release.set()
                await self.stop_server()
