"""统一接口。加一个新成员（比如 Gemini）= 新写一个 Executor 子类 + 在 registry 里登记。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from ..board import Task
    from ..bus import Bus


@dataclass
class ExecResult:
    ok: bool
    summary: str               # 执行者最后的汇报
    thread_id: str | None = None   # 返工时复用同一会话，执行者能记得上次做了什么
    error: str = ""


class Executor(ABC):
    """执行层成员。"""

    def __init__(self, name: str, description: str, cfg: dict, workspace: Path, bus: "Bus"):
        self.name = name
        self.description = description
        self.cfg = cfg
        self.workspace = workspace
        self.bus = bus

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    async def interrupt(self) -> None:
        """尽力中断正在进行的任务（用于停止/超时）。"""

    def alive(self) -> bool:
        """执行者是否可用。被强制结束后返回 False，调度器会在下次派活前重新 start()。"""
        return True

    @abstractmethod
    async def run(self, task: "Task", prompt: str) -> ExecResult:
        """执行一个任务。执行过程中自己往 bus 里发消息（群聊里看到的就是这些）。"""


class LeadHandlers(Protocol):
    """决策层的工具最终调用的是调度器的这些方法。"""

    def dispatch(self, assignee: str, title: str, instructions: str, acceptance: list[str],
                 files: list[str], depends_on: list[int], request_id: str | None = None) -> str: ...
    def review(self, task_id: int, verdict: str, feedback: str, checks: list[dict] | None = None) -> str: ...
    def answer(self, task_id: int, answer: str) -> str: ...
    def cancel(self, task_id: int, reason: str) -> str: ...
    def finish(self, summary: str) -> str: ...
    def ask_human(self, question: str) -> str: ...
    def board_text(self) -> str: ...


class Lead(ABC):
    """决策层。"""

    def __init__(self, name: str, cfg: dict, workspace: Path, bus: "Bus",
                 handlers: LeadHandlers, roster_text: str):
        self.name = name
        self.cfg = cfg
        self.workspace = workspace
        self.bus = bus
        self.h = handlers
        self.roster_text = roster_text
        self.cost_usd = 0.0

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    @abstractmethod
    async def step(self, prompt: str) -> None:
        """跑一轮：读 prompt → 思考 → 通过工具派活/审核/结束。"""
