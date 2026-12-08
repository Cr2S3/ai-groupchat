import os
import tempfile
import time
import unittest
from pathlib import Path

from groupchat.agents.base import ExecResult
from run import Board, Bus, DEMO_CONFIG, Git, Orchestrator


class CheckpointRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ws = Path(temp.name)
        self.git = Git(self.ws)

    async def test_same_length_same_timestamp_drafts_and_checkpoints(self):
        await self.git.ensure_repo()
        path = self.ws / "out.txt"
        stamp = int(time.time()) - 3600
        def write(contents):
            path.write_bytes(contents)
            os.utime(path, (stamp, stamp))
        write(b"attempt 1")
        await self.git.checkpoint("first")
        head = await self.git.head()
        before = await self.git.snapshot("refs/groupchat/test/before")
        write(b"attempt 2")
        after = await self.git.snapshot("refs/groupchat/test/after")
        self.assertNotEqual(before, after)
        self.assertFalse(await self.git.is_clean(after))
        self.assertEqual(await self.git.head(), head)
        self.assertEqual(await self.git._run("show", ":out.txt"), "attempt 1")
        await self.git.checkpoint("second")
        self.assertEqual(await self.git._run("show", "HEAD:out.txt"), "attempt 2")
        self.assertTrue(await self.git.is_clean())

    async def test_existing_unborn_repo_keeps_its_index_and_drafts(self):
        await self.git._run("init")
        draft = self.ws / "draft.txt"
        draft.write_text("staged version", encoding="utf-8")
        await self.git._run("add", "draft.txt")
        draft.write_text("working version", encoding="utf-8")
        (self.ws / "later.txt").write_text("for later", encoding="utf-8")
        index = await self.git._run("write-tree")

        await self.git.ensure_repo()
        self.assertEqual(await self.git.head(), "")
        self.assertEqual(await self.git._run("write-tree"), index)
        self.assertEqual(await self.git._run("show", ":draft.txt"), "staged version")
        self.assertEqual(draft.read_text(encoding="utf-8"), "working version")
        self.assertIn("?? later.txt", await self.git._run("status", "--porcelain"))

    async def test_git_subdirectory_does_not_create_nested_repo(self):
        await self.git._run("init")
        root_file = self.ws / "root.txt"
        root_file.write_text("initial", encoding="utf-8")
        await self.git.checkpoint("root")
        head = await self.git.head()
        sub = self.ws / "sub"
        sub.mkdir()
        (sub / "draft.txt").write_text("in parent repo", encoding="utf-8")

        with self.assertRaises((RuntimeError, ValueError, SystemExit)):
            await Git(sub).ensure_repo()
        self.assertFalse((sub / ".git").exists())
        self.assertEqual(await self.git.head(), head)
        self.assertIn("?? sub/draft.txt", await self.git._run("status", "--porcelain", "-uall"))

    async def test_answer_preserves_first_segments_diff_and_snapshots(self):
        await self.git.ensure_repo()
        data = self.ws / ".groupchat"
        board = Board(data / "board.json")
        bus = Bus(data / "chat.db")
        self.addCleanup(bus.db.close)
        orch = Orchestrator(DEMO_CONFIG, self.ws, bus, board, self.git)
        orch.dispatch("Codex", "write", "two parts", [], [], [], "write")
        executor = orch.executors["Codex"]

        async def ask(task, prompt):
            (self.ws / "part1.txt").write_text("first", encoding="utf-8")
            return ExecResult(True, "【提问】第二部分写什么？", "thread-1")

        async def finish(task, prompt):
            (self.ws / "part2.txt").write_text("second", encoding="utf-8")
            return ExecResult(True, "完成", "thread-1")

        executor.run = ask
        await orch._execute(board.ready())
        task = board.get(1)
        self.assertEqual(task.status, "asking")
        self.assertEqual(task.attempts, 0)
        first_path = self.ws / task.last_diff
        first_diff = first_path.read_text(encoding="utf-8")
        self.assertIn("part1.txt", first_diff)
        ref_args = ("for-each-ref", "--format=%(refname) %(objectname)", "refs/groupchat/")
        refs = set((await self.git._run(*ref_args)).splitlines())
        self.assertTrue(refs)

        orch.answer(1, "写第二部分")
        executor.run = finish
        await orch._execute(board.ready())
        self.assertEqual(task.status, "review")
        self.assertEqual(task.attempts, 1)
        self.assertIn("part2.txt", (self.ws / task.last_diff).read_text(encoding="utf-8"))
        self.assertEqual(first_path.read_text(encoding="utf-8"), first_diff)
        self.assertTrue(refs.issubset(set((await self.git._run(*ref_args)).splitlines())))
