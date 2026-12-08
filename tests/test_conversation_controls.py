import asyncio
import os
from unittest.mock import AsyncMock
import tempfile
import unittest
from pathlib import Path

from groupchat.agents.base import ExecResult
from run import Board, Bus, DEMO_CONFIG, Git, Orchestrator


class ConversationControlsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        ws = Path(scratch.name)
        data = ws / ".groupchat"
        self.bus = Bus(data / "chat.db")
        self.addCleanup(self.bus.db.close)
        self.o = Orchestrator(DEMO_CONFIG, ws, self.bus, Board(data / "board.json"), Git(ws, enabled=False))

    def task(self):
        self.o.dispatch("Codex", "处理数据", "处理", ["读回结果"], [], [], "one")
        return self.o.board.get(1)

    async def test_pause_during_lead_step_blocks_next_executor(self):
        self.task()
        deciding = asyncio.Event()
        decided = asyncio.Event()
        executed = asyncio.Event()

        async def decide(prompt):
            deciding.set()
            await decided.wait()

        async def execute(tasks):
            executed.set()
            self.o.stop_requested = True
            return []

        self.o.lead.step = decide
        self.o._execute = execute
        work = asyncio.create_task(self.o._work_loop("开始"))
        try:
            await asyncio.wait_for(deciding.wait(), 2)
            self.o.pause()
            decided.set()
            await asyncio.sleep(.05)
            self.assertFalse(executed.is_set(), "暂停后仍派发了新一批任务")
            self.o.resume()
            await asyncio.wait_for(work, 2)
            self.assertTrue(executed.is_set())
        finally:
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)

    async def test_stop_while_waiting_preserves_next_human_message(self):
        asked = asyncio.Event()

        async def decide(prompt):
            self.o.ask_human("选择哪个数据源？")
            asked.set()

        self.o.lead.step = decide
        work = asyncio.create_task(self.o._work_loop("开始"))
        try:
            await asyncio.wait_for(asked.wait(), 2)
            await self.o.stop()
            await asyncio.wait_for(asyncio.shield(work), .5)
            self.assertFalse(self.o.waiting_question)
            self.o.human_say("开始下一件任务")
            self.assertEqual(self.o.inbox, ["开始下一件任务"])
        finally:
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)

    def test_ending_failed_work_does_not_accept_it(self):
        task = self.task()
        task.status = "review"
        self.assertIn("错误", self.o.review(task.id, "accept", "环境阻塞", []))
        self.assertIn("错误", self.o.review(task.id, "accept", "环境阻塞",
                                          [{"met": False, "evidence": "找不到文件"}]))
        self.assertEqual(task.status, "review")
        self.o.review(task.id, "failed", "找不到文件，指令是到此结束")
        self.o.finish("没有完成")
        self.assertEqual(task.status, "failed")
        self.assertIn("失败", self.bus.history()[-1]["text"])

    async def test_snapshot_failure_leaves_reviewable_task(self):
        task = self.task()
        self.o.git.snapshot = AsyncMock(side_effect=["baseline", RuntimeError("disk full")])
        self.o.executors["Codex"].run = AsyncMock(return_value=ExecResult(True, "finished"))
        with self.assertRaisesRegex(RuntimeError, "disk full"):
            await self.o._execute([task])
        self.assertEqual(task.status, "interrupted")
        self.assertIn("disk full", task.last_error)
        self.o.cancel(task.id, "replan")
        self.assertEqual(task.status, "cancelled")

    async def test_failed_cleanup_prevents_new_dispatch_execution(self):
        task = self.task()
        ex = self.o.executors["Codex"]
        ex.run = AsyncMock(side_effect=ConnectionError("pipe lost"))
        ex.stop = AsyncMock(side_effect=RuntimeError("tree still active"))
        with self.assertRaisesRegex(RuntimeError, "无法确认"):
            await self.o._execute([task])
        self.assertEqual(task.status, "interrupted")
        self.o.review(task.id, "reject", "retry")
        with self.assertRaisesRegex(RuntimeError, "暂缓派单"):
            await self.o._execute([task])
        ex.run.assert_awaited_once()

    async def test_user_stop_interrupts_before_task_timeout(self):
        task = self.task()
        started, ended = asyncio.Event(), asyncio.Event()
        async def run(task, prompt):
            started.set()
            await ended.wait()
            return ExecResult(False, "stopped", "th", "interrupted")
        ex = self.o.executors["Codex"]
        ex.run = run
        ex.interrupt = AsyncMock(side_effect=ended.set)
        work = asyncio.create_task(self.o._execute([task]))
        await asyncio.wait_for(started.wait(), 2)
        await self.o.stop()
        reports = await asyncio.wait_for(work, 2)
        self.assertIn("用户请求停止", reports[0])
        self.assertEqual(task.status, "review")
        self.assertEqual(task.thread_id, "th")

    async def test_failed_lead_start_closes_started_executors(self):
        ex = self.o.executors["Codex"]
        ex.stop = AsyncMock()
        self.o.lead.start = AsyncMock(side_effect=RuntimeError("lead unavailable"))
        with self.assertRaisesRegex(RuntimeError, "lead unavailable"):
            await self.o.run()
        ex.stop.assert_awaited_once()

    @unittest.skipUnless(os.name == "nt", "Windows filenames")
    def test_overlapping_file_aliases(self):
        self.assertFalse(self.o._disjoint({"src/Foo.py"}, ["./SRC/foo.py"]))
        self.assertFalse(self.o._disjoint({"."}, ["docs/readme.md"]))

    async def test_quoted_marker_is_an_ordinary_report(self):
        task = self.task()

        async def reply(task, prompt):
            return ExecResult(True, "@Claude 已更新文档，其中的示例是「@Claude 【提问】如何使用工具？」。", "thread")

        self.o.executors["Codex"].run = reply
        await self.o._execute([task])
        self.assertEqual(task.status, "review")
        self.assertEqual(task.questions, [])

    async def test_fourth_question_reports_failure_to_lead(self):
        task = self.task()
        task.questions = [{"q": str(i), "a": "已答"} for i in range(3)]

        async def reply(task, prompt):
            return ExecResult(True, "@Claude 【提问】还能再确认一次吗？", "thread")

        self.o.executors["Codex"].run = reply
        report, = await self.o._execute([task])
        self.assertEqual(len(task.questions), 3)
        self.assertNotIn("执行状态：成功", report)
        self.assertRegex(report, "失败|超限|上限|未完成")
