"""任务板：所有任务的唯一事实来源，保存在 .groupchat/board.json。

状态流转：todo → running → review → done
                         ↘ (打回) todo ↗
          超过最大尝试次数 → failed；负责人取消 → cancelled
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

STATUS_LABEL = {
    "todo": "待办", "running": "执行中", "review": "待审核",
    "interrupted": "中断待核对", "asking": "等待回答",
    "done": "已完成", "failed": "失败", "cancelled": "已取消",
}


@dataclass
class Task:
    id: int
    title: str
    assignee: str
    instructions: str
    acceptance: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    depends_on: list[int] = field(default_factory=list)
    status: str = "todo"
    attempts: int = 0
    feedback: list[str] = field(default_factory=list)
    result_summary: str = ""
    thread_id: str | None = None
    last_diff: str | None = None
    request_id: str | None = None
    baseline: str | None = None
    execution_seq: int = 0
    evidence: list[str] = field(default_factory=list)
    last_error: str = ""
    questions: list[dict] = field(default_factory=list)   # [{"q": 执行者的问题, "a": 负责人的回答}]


class Board:
    def __init__(self, path: Path):
        self.path = path
        self.tasks: dict[int, Task] = {}
        self.goal: str = ""
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            self.goal = data.get("goal", "")
            for t in data.get("tasks", []):
                self.tasks[t["id"]] = Task(**t)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {"goal": self.goal, "tasks": [asdict(t) for t in self.tasks.values()]}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def recover(self) -> list[Task]:
        interrupted = self.in_status("running")
        for task in interrupted:
            task.status = "interrupted"
            task.last_diff = None
            task.result_summary = "上次执行中断，请检查工作区及验收标准后审核或取消。"
        if interrupted:
            self.save()
        return interrupted

    def add(self, **kw) -> Task:
        tid = max(self.tasks, default=0) + 1
        task = Task(id=tid, **kw)
        self.tasks[tid] = task
        self.save()
        return task

    def get(self, tid: int) -> Task | None:
        return self.tasks.get(tid)

    def ready(self) -> list[Task]:
        """依赖全部完成、可以开工的任务。"""
        out = []
        for t in self.tasks.values():
            if t.status != "todo":
                continue
            if all(self.tasks.get(d) and self.tasks[d].status == "done" for d in t.depends_on):
                out.append(t)
        return out

    def blocked(self) -> list[Task]:
        """依赖里有失败/取消任务，永远不会就绪。"""
        dead = {"failed", "cancelled"}
        return [t for t in self.tasks.values() if t.status == "todo"
                and any(self.tasks.get(d) is None or self.tasks[d].status in dead for d in t.depends_on)]

    def in_status(self, *statuses: str) -> list[Task]:
        return [t for t in self.tasks.values() if t.status in statuses]

    def summary_text(self) -> str:
        if not self.tasks:
            return "（任务板为空）"
        lines = []
        for t in self.tasks.values():
            dep = f" 依赖#{','.join(map(str, t.depends_on))}" if t.depends_on else ""
            lines.append(f"#{t.id} [{STATUS_LABEL.get(t.status, t.status)}] {t.title} "
                         f"→ {t.assignee}（第{t.attempts}次尝试）{dep}")
            if t.request_id:
                lines[-1] += f" 派单标识={t.request_id}"
            if t.status == "asking" and t.questions:
                lines.append(f"  执行者提问：{t.questions[-1]['q']}")
            if t.status in ("review", "interrupted"):
                lines.append(f"  汇报：{t.result_summary[:1000]}；执行错误：{t.last_error or '无记录'}；审核证据：{t.evidence or t.last_diff or '无'}")
            if t.status == "interrupted":
                lines.append(f"  {t.result_summary} 开工快照：{t.baseline or '无记录'}。验收标准：{t.acceptance}")
        return "\n".join(lines)

    def to_public(self) -> dict:
        return {"goal": self.goal, "tasks": [asdict(t) for t in self.tasks.values()]}
