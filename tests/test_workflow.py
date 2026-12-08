import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from run import Board, Bus, DEMO_CONFIG, Git, Orchestrator, workspace_lock
from groupchat.agents.base import ExecResult
from groupchat.agents.codex_appserver import CodexAppServer


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.data = self.ws / ".groupchat"
        self.bus = Bus(self.data / "chat.db")
        self.addCleanup(self.bus.db.close)
        self.board = Board(self.data / "board.json")
        self.git = Git(self.ws)
        self.o = Orchestrator(DEMO_CONFIG, self.ws, self.bus, self.board, self.git)

    def dispatch(self, key=None, title="One", deps=None):
        return self.o.dispatch("Codex", title, "edit", ["verify"], [], deps or [], key)

    def test_dispatch_replay(self):
        self.dispatch("one")
        self.o.board.get(1).status = "done"
        self.o.board.save()
        self.o.board = Board(self.board.path)
        self.assertIn("#1", self.dispatch("one"))
        self.assertIn("冲突", self.dispatch("one", "other"))
        self.assertIn("#2", self.dispatch("two"))
        self.assertEqual(len(self.o.board.tasks), 2)
        self.assertEqual(sum(m["kind"] == "task" for m in self.bus.history()), 2)

    def test_legacy_dispatch(self):
        self.dispatch()
        self.dispatch()
        self.assertEqual(len(self.board.ready()), 1)

    async def test_recovery_through_startup(self):
        self.dispatch("one")
        self.dispatch("two", "Two", [1])
        self.board.get(1).status = "running"
        self.board.get(1).attempts = 1
        self.board.save()
        self.o.board = Board(self.board.path)
        job = asyncio.create_task(self.o.run())
        try:
            for _ in range(100):
                if any("群成员已上线" in msg["text"] for msg in self.bus.history()):
                    break
                await asyncio.sleep(.02)
            self.assertTrue(any("群成员已上线" in msg["text"] for msg in self.bus.history()))
            self.assertEqual(self.o.board.get(1).status, "interrupted")
            self.assertFalse(self.o.board.ready())
            self.assertIn("错误", self.o.finish("done"))
            self.o.review(1, "reject", "check partial files")
            self.assertEqual([t.id for t in self.o.board.ready()], [1])
            self.assertEqual(self.o.board.get(1).attempts, 1)
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    def test_workspace_lock(self):
        with workspace_lock(self.data):
            with self.assertRaises(SystemExit), workspace_lock(self.data):
                pass
        with workspace_lock(self.data):
            pass

    async def test_dirty_index_and_self_commit(self):
        await self.git.ensure_repo()
        f = self.ws / "shared.txt"
        f.write_text("base\n")
        await self.git.checkpoint("base")
        f.write_text("staged\n")
        await self.git._run("add", "shared.txt")
        f.write_text("human draft\n")
        (self.ws / "private-draft.txt").write_text("untracked")
        index = await self.git._run("write-tree")
        head = await self.git.head()
        async def write(task, prompt):
            with f.open("a") as stream:
                stream.write("worker\n")
            return ExecResult(True, "ok")
        self.dispatch()
        self.o.executors["Codex"].run = write
        await self.o._execute(self.board.ready())
        diff = (self.ws / self.board.get(1).last_diff).read_text(encoding="utf-8")
        self.assertIn("+worker", diff)
        self.assertNotIn("+human draft", diff)
        self.assertNotIn("private-draft.txt", diff)
        self.assertEqual(await self.git._run("write-tree"), index)
        self.assertEqual(await self.git.head(), head)

        async def commit(task, prompt):
            (self.ws / "own.txt").write_text("own commit")
            await self.git._run("add", "own.txt")
            await self.git._run("-c","user.name=T","-c","user.email=t@test","commit","-m","own","--only","own.txt")
            return ExecResult(True, "ok")
        self.o.executors["Codex"].run = commit
        self.dispatch("next","Two")
        await self.o._execute(self.board.ready())
        self.assertIn("+own commit", (self.ws / self.board.get(2).last_diff).read_text(encoding="utf-8"))

    async def test_clean_executor_commit(self):
        await self.git.ensure_repo()
        async def commit(task, prompt):
            (self.ws / "own.txt").write_text("new file")
            await self.git.checkpoint("executor commit")
            return ExecResult(True, "ok")
        self.dispatch()
        self.o.executors["Codex"].run = commit
        reports = await self.o._execute(self.board.ready())
        self.assertIn("+new file", reports[0])
        self.assertEqual((await self.git._run("log", "-1", "--format=%s")).strip(), "executor commit")

    async def test_timeout_waits_for_correct_terminal_event(self):
        self.dispatch()
        ex = CodexAppServer("Codex", "", {}, self.ws, self.bus)
        self.o.executors["Codex"] = ex
        self.o.task_timeout = .05
        ack = asyncio.Event()
        async def rpc(method, params, timeout):
            if method == "thread/start":
                return {"thread": {"id": "th"}}
            if method == "turn/start":
                return {"turn": {"id": "current"}}
            self.assertEqual(params, {"threadId":"th","turnId":"current"})
            ack.set()
            return {}
        ex._request = rpc
        ex.alive = lambda: True   # 测试里不启动真实进程
        job = asyncio.create_task(self.o._run_one(self.board.get(1)))
        await asyncio.wait_for(ack.wait(), 2)
        def complete(turn):
            ex._route("turn/completed", {"threadId":"th","turn":{"id":turn,"status":"interrupted"}})
        complete("old")
        await asyncio.sleep(.03)
        self.assertFalse(job.done())
        complete("current")
        result = await asyncio.wait_for(job, 2)
        self.assertFalse(result.ok)
        self.assertEqual(result.thread_id, "th")

    async def test_no_stop_confirmation_force_kills_and_continues(self):
        """超时且不响应中断：强制结束执行者进程，任务进入待审核，程序不崩溃；下次派活前自动重启执行者。"""
        self.dispatch()
        ex = self.o.executors["Codex"]
        async def stuck(task, prompt):
            await asyncio.Event().wait()
        ex.run = stuck
        ex.interrupt = AsyncMock()
        state = {"alive": True, "starts": 0}
        async def stop():
            state["alive"] = False
        async def start():
            state["alive"] = True
            state["starts"] += 1
        ex.stop, ex.start, ex.alive = stop, start, lambda: state["alive"]
        self.o.task_timeout = .01
        await self.git.ensure_repo()
        reports = await self.o._execute(self.board.ready())
        ex.interrupt.assert_awaited_once()
        self.assertFalse(state["alive"])
        self.assertEqual(self.board.get(1).status, "review")
        self.assertIn("强制结束", reports[0])
        # 再派一次活：执行者先被重新启动
        async def ok(task, prompt):
            return ExecResult(True, "done")
        ex.run = ok
        self.o.review(1, "reject", "again")
        await self.o._execute(self.board.ready())
        self.assertEqual(state["starts"], 1)
        self.assertEqual(self.board.get(1).status, "review")

    async def test_existing_files_get_initial_commit_and_checkpoints(self):
        """文件夹里本来就有文件、还没 git：先存初始检查点，之后每轮都自动提交。"""
        (self.ws / "existing.csv").write_text("data\n")
        await self.git.ensure_repo()
        async def write(task, prompt):
            (self.ws / "out.txt").write_text(f"attempt {task.attempts}\n")
            return ExecResult(True, "ok")
        self.o.executors["Codex"].run = write
        self.dispatch()
        await self.o._execute(self.board.ready())
        self.o.review(1, "reject", "again")
        await self.o._execute(self.board.ready())
        log = (await self.git._run("log", "--format=%s")).splitlines()
        self.assertEqual(len(log), 3, log)
        self.assertIn("初始检查点", log[-1])
        self.assertIn("existing.csv", await self.git._run("show", "--stat", "--format=", "HEAD~2"))
        self.assertTrue(await self.git.is_clean())

    async def test_executor_question_round_trip(self):
        """执行者提问 → 任务进入等待回答，不计尝试次数 → 负责人回答 → 同一会话继续，问答写进下一次的提示词。"""
        await self.git.ensure_repo()
        prompts = []
        async def ask_then_work(task, prompt):
            prompts.append(prompt)
            if not task.questions:
                return ExecResult(True, "@Claude 【提问】用哪种日期格式？", thread_id="th")
            return ExecResult(True, "@Claude 做完了", thread_id="th")
        self.o.executors["Codex"].run = ask_then_work
        self.dispatch()
        reports = await self.o._execute(self.board.ready())
        t = self.board.get(1)
        self.assertEqual((t.status, t.attempts), ("asking", 0))
        self.assertIn("answer_question", reports[0])
        self.assertIn("错误", self.o.finish("x"))
        self.assertIn("错误", self.o.review(1, "accept", "x"))
        self.o.answer(1, "日/月/年")
        self.assertEqual([x.id for x in self.board.ready()], [1])
        await self.o._execute(self.board.ready())
        self.assertEqual((t.status, t.attempts, t.thread_id), ("review", 1, "th"))
        self.assertIn("日/月/年", prompts[-1])
        msgs = [m["text"] for m in self.bus.history()]
        self.assertIn("@Codex 日/月/年", msgs)

    async def test_question_limit(self):
        await self.git.ensure_repo()
        async def always_ask(task, prompt):
            return ExecResult(True, "【提问】还有问题", thread_id="th")
        self.o.executors["Codex"].run = always_ask
        self.dispatch()
        for _ in range(3):
            await self.o._execute(self.board.ready())
            self.o.answer(1, "自己判断")
        await self.o._execute(self.board.ready())
        self.assertEqual(self.board.get(1).status, "review")   # 问满 3 次后不再当作提问

    async def test_original_demo(self):
        self.o.human_say("demo")
        job = asyncio.create_task(self.o.run())
        try:
            for _ in range(400):
                if self.o.finished or job.done():
                    break
                await asyncio.sleep(.05)
            if job.done():
                job.result()
            self.assertTrue(self.o.finished)
            self.assertEqual([(t.status,t.attempts) for t in self.board.tasks.values()],
                             [("done",2),("done",1)])
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
