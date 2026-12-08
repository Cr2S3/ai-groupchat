"""演示用的假成员：不花 token，用来看界面、测流程。python run.py --demo

剧本：Claude 派两个有依赖的任务 → Codex 做第一个之前先反问一次 → Claude 回答 → Codex 做完 →
Claude 打回一次 → Codex 返工 → 通过 → 第二个任务 → 通过 → Claude 向人类交付。
"""
from __future__ import annotations

import asyncio
import re

from .base import ExecResult, Executor, Lead


class MockExecutor(Executor):
    async def run(self, task, prompt):
        lead = "Claude"
        await asyncio.sleep(0.6)
        if task.id == 1 and not task.questions:
            self.bus.post(self.name, f"@{lead} 收到。开工前确认一下：数据里的日期有两种写法，按 日/月/年 解析可以吗？")
            return ExecResult(True, f"@{lead} 【提问】日期统一按 日/月/年 解析可以吗？", thread_id=f"mock-{task.id}")
        if task.feedback:
            self.bus.post(self.name, f"@{lead} 好的，按你说的改。")
        else:
            self.bus.post(self.name, f"@{lead} 收到，开始做「{task.title}」。")
        await asyncio.sleep(0.6)
        target = task.files[0] if task.files else f"demo_output/task-{task.id}.txt"
        path = self.workspace / target
        if path.suffix == "" or target.endswith("/"):
            path = path / f"task-{task.id}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(f"# 任务 #{task.id}：{task.title}（第 {task.attempts} 次尝试）\n")
        rel = path.relative_to(self.workspace).as_posix()
        self.bus.post(self.name, f"写入 {rel}", kind="tool", title="文件写入", detail=f"append → {rel}")
        self.bus.post(self.name, f"python -c \"print(open('{rel}').read())\"", kind="tool",
                      title="命令（退出码 0）", detail=path.read_text(encoding="utf-8"))
        await asyncio.sleep(0.6)
        summary = f"@{lead} 「{task.title}」做好了，改动在 {rel}。我读回文件确认内容正确。"
        self.bus.post(self.name, summary)
        return ExecResult(ok=True, summary=summary, thread_id=f"mock-{task.id}")


class MockLead(Lead):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._planned = False
        self._rejected_once = False

    async def step(self, prompt):
        await asyncio.sleep(0.8)
        executor = self.cfg.get("demo_executor", "Codex")
        board = self.h.board  # type: ignore[attr-defined]
        if not self._planned:
            self._planned = True
            self.bus.post(self.name, "收到。我分两步：先让 Codex 写数据处理脚本，脚本没问题了再写说明文档。")
            r1 = self.h.dispatch(executor, "生成数据处理脚本",
                                 "请写 src/process.py：读取 data/temp.csv，清洗缺失值后按月求平均。",
                                 ["脚本能直接运行", "包含任务标题"], ["src/process.py"], [])
            tid = int(re.search(r"#(\d+)", r1).group(1))
            self.h.dispatch(executor, "编写说明文档", "脚本通过审核后，请根据脚本写 docs/README.md。",
                            ["文档说明了用法"], ["docs/README.md"], [tid])
            return
        for t in board.in_status("asking"):
            self.h.answer(t.id, "按 日/月/年 解析。解析失败的行单独存起来，不要直接删掉。")
        for t in board.in_status("review"):
            if not self._rejected_once:
                self._rejected_once = True
                self.bus.post(self.name, f"我看了 #{t.id} 的 diff，少了一行用法说明。")
                self.h.review(t.id, "reject", "补一行用法说明，并确认文件是 UTF-8 编码。")
            else:
                self.h.review(t.id, "accept", "核对过了，没问题。")
        if not board.in_status("todo", "running", "review", "asking", "interrupted"):
            self.h.finish("两个任务都完成并核对过了：脚本在 src/process.py，说明在 docs/README.md。")
