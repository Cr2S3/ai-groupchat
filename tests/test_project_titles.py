import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import run
from groupchat.projects import ChatError, managed_project_owner, selected_workspace, task_label


class ProjectTitleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.hub = Path(temp.name).resolve()
        self.git = run.Git(self.hub, enabled=False)
        self.chats = run.ChatManager(run.DEMO_CONFIG, self.hub, self.git)
        self.chat = str(uuid.uuid4())
        await self.chats.create(self.chat)
        self.draft = self.chats.orch.ws

    async def asyncTearDown(self):
        await self.chats.close()

    async def test_title_is_readable_safe_and_only_assigned_once(self):
        self.assertEqual(task_label("请 Claude 派单给 Codex 帮我整理实验记录。然后做图"), "整理实验记录")
        self.assertEqual(task_label("任务名：CON.txt"), "任务-CON.txt")
        self.assertLessEqual(len(task_label("项目名称：" + "🌳实验" * 100)), 36)
        (self.draft / "已有材料.txt").write_text("保留", encoding="utf-8")
        await self.chats.name_first_task("任务名：图表 / 核对?\n另有要求")
        titled = self.chats.orch.ws
        self.assertEqual(titled.name, "图表 核对 · " + self.draft.name)
        self.assertEqual((titled / "已有材料.txt").read_text(encoding="utf-8"), "保留")
        self.assertEqual(selected_workspace(self.hub), titled)
        self.assertEqual(managed_project_owner(titled), (self.hub, self.chat))
        await self.chats.name_first_task("另一条要求")
        self.assertEqual(self.chats.orch.ws, titled)

    async def test_file_only_collision_and_restart(self):
        unrelated = self.draft.with_name("实验记录 · " + self.draft.name)
        unrelated.mkdir()
        await self.chats.name_first_task("", [{"name": "实验记录.xlsx"}])
        titled = self.chats.orch.ws
        self.assertNotEqual(titled, unrelated)
        self.assertTrue(titled.name.startswith("实验记录 · "))
        self.assertEqual(list(unrelated.iterdir()), [])
        await self.chats.close()
        self.chats = run.ChatManager(run.DEMO_CONFIG, self.hub, self.git)
        self.assertEqual(self.chats.orch.ws, titled)

    async def test_interrupted_rename_resolves_offline_and_recovers_at_startup(self):
        target = self.draft.with_name("旧数据分析 · " + self.draft.name)
        with self.chats.catalog:
            self.chats.catalog.execute("INSERT INTO project_renames VALUES (?,?)", (self.chat, target.name))
        await self.chats.close()
        self.draft.rename(target)
        self.assertEqual(selected_workspace(self.hub), target)
        self.assertEqual(managed_project_owner(target), (self.hub, self.chat))
        self.chats = run.ChatManager(run.DEMO_CONFIG, self.hub, self.git)
        self.assertEqual(self.chats.orch.ws, target)
        self.assertEqual(self.chats.catalog.execute("SELECT COUNT(*) FROM project_renames").fetchone()[0], 0)

    async def test_locked_directory_keeps_chat_usable_for_retry(self):
        await self.chats.start()
        with patch.object(Path, "rename", side_effect=PermissionError("in use")):
            with self.assertRaises(ChatError):
                await self.chats.name_first_task("测试")
        self.assertEqual(selected_workspace(self.hub), self.draft)
        self.assertFalse(self.chats.worker.done())
        await self.chats.name_first_task("测试")
        self.assertEqual(self.chats.orch.ws.name, "测试 · " + self.draft.name)
