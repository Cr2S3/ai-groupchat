"""调度器：整个框架的"传话循环"，也是原来那把协作锁的替代品。

一轮 = 负责人（Claude）发言并派活/审核 → 调度器把就绪任务交给执行者 → 收集结果与 diff → 交回负责人。
同一时刻只有一方在动；并行只发生在 files 互不重叠的任务之间。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import asdict
from pathlib import Path

from .agents import load
from .agents.base import ExecResult, Executor, Lead
from .board import STATUS_LABEL, Board, Task
from .bus import Bus
from .gitops import Git

SYSTEM = "系统"
HUMAN = "你"
QUESTION_MARK = "【提问】"      # 执行者用这个标记表示"停下来问负责人"
MAX_QUESTIONS = 3              # 每个任务最多反问几次，防止来回问个没完


class Orchestrator:
    def __init__(self, cfg: dict, workspace: Path, bus: Bus, board: Board, git: Git, *,
                 chat_id: str = "default", recent_context: str = ""):
        self.cfg = cfg
        self.ws = workspace
        self.bus = bus
        self.board = board
        self.git = git
        self.chat_id = chat_id
        self.recent_context = recent_context
        self.ready = asyncio.Event()
        self.closing = False
        lim = cfg.get("limits", {})
        self.max_rounds = int(lim.get("max_rounds", 40))
        self.max_attempts = int(lim.get("max_attempts_per_task", 3))
        self.max_parallel = max(1, int(lim.get("max_parallel", 1)))
        self.task_timeout = float(lim.get("task_timeout_sec", 1800))
        self.max_cost = float(lim.get("max_lead_cost_usd", 0) or 0)

        self.round = 0
        self._stop_event = asyncio.Event()
        self._question_offset = 0
        self._unsafe_executors = set()
        self.inbox: list[str] = []
        self.new_input = asyncio.Event()
        self._resume = asyncio.Event()
        self._resume.set()
        self.stop_requested = False
        self.finished = False
        self.waiting_question: str | None = None
        self.busy = False
        self.thinking = False          # 负责人正在思考（网页显示"正在输入"）
        self._dirty_notice = False

        # 成员
        self.executors: dict[str, Executor] = {}
        for ecfg in cfg["executors"]:
            cls = load("executor", ecfg["type"])
            self.executors[ecfg["name"]] = cls(ecfg["name"], ecfg.get("description", ""), ecfg, workspace, bus)
        lcfg = cfg["lead"]
        roster = "\n".join(f"- {e.name}：{e.description}" for e in self.executors.values())
        self.lead: Lead = load("lead", lcfg["type"])(lcfg.get("name", "Claude"), lcfg, workspace, bus, self, roster)

    # ================================================================ 负责人的工具（LeadHandlers）
    def dispatch(self, assignee, title, instructions, acceptance, files, depends_on, request_id=None) -> str:
        if assignee not in self.executors:
            return f"错误：没有成员「{assignee}」。可选：{', '.join(self.executors)}"
        unknown = [d for d in depends_on if d not in self.board.tasks]
        if unknown:
            return f"错误：依赖的任务不存在：{unknown}"
        fields = dict(title=title, assignee=assignee, instructions=instructions,
                      acceptance=acceptance, files=files, depends_on=depends_on)
        if request_id is not None and (not isinstance(request_id, str) or not request_id.strip()):
            return "错误：派单标识不能为空"
        for existing in self.board.tasks.values():
            same = all(getattr(existing, key) == value for key, value in fields.items())
            if request_id is not None and request_id == existing.request_id:
                if not same:
                    return f"错误：派单标识与已有任务 #{existing.id} 内容冲突"
                return f"已有任务 #{existing.id}，状态「{STATUS_LABEL[existing.status]}」。"
            if request_id is None and same and existing.status in ("todo", "running", "review", "interrupted", "asking"):
                return f"已有任务 #{existing.id}。"
        for path in files:
            if not path.strip() or Path(path).is_absolute() or Path(path).drive or ".." in Path(path.replace("\\", "/")).parts:
                return "错误：请用工作区内的相对路径声明负责的文件"
        t = self.board.add(**fields, request_id=request_id)
        self.bus.post(self.lead.name, f"@{assignee} {instructions}", kind="task", task=asdict(t))
        self._emit_board()
        return f"已创建任务 #{t.id}（负责人 {assignee}）。本轮结束后调度器会自动派发就绪任务。"

    def review(self, task_id, verdict, feedback, checks=None) -> str:
        t = self.board.get(task_id)
        if not t:
            return f"错误：任务 #{task_id} 不存在"
        if t.status not in ("review", "interrupted"):
            return f"错误：任务 #{task_id} 当前状态是「{STATUS_LABEL[t.status]}」，不是待审核"
        if verdict == "accept":
            if checks is not None and (
                    len(checks) != max(1, len(t.acceptance)) or
                    any(c.get("met") is not True or not c.get("evidence", "").strip() for c in checks)):
                return "错误：通过需要按原顺序核对每条验收标准并给出观察证据。未达标请打回，停止尝试请标记 failed。"
            t.status = "done"
            self.bus.post(self.lead.name, f"@{t.assignee} {feedback or '通过'}", kind="review", task_id=t.id,
                          verdict="accept", title=t.title, checks=checks or [])
            result = f"#{t.id} 已通过。"
        elif verdict == "failed":
            t.status = "failed"
            t.feedback.append(feedback)
            self.bus.post(self.lead.name, f"@{t.assignee} {feedback}", kind="review", task_id=t.id,
                          verdict="failed", title=t.title)
            result = f"#{t.id} 未达标，已结束尝试。"
        elif verdict == "reject":
            t.feedback.append(feedback)
            if t.attempts >= self.max_attempts:
                t.status = "failed"
                self.bus.post(self.lead.name, f"@{t.assignee} {feedback}", kind="review", task_id=t.id,
                              verdict="reject", title=t.title)
                self.bus.post(SYSTEM, f"#{t.id} 已尝试 {t.attempts} 次仍未通过，标记为失败。", kind="system")
                result = f"#{t.id} 已达到最大尝试次数，标记为失败。请重新规划（例如换个思路派新任务）。"
            else:
                t.status = "todo"
                self.bus.post(self.lead.name, f"@{t.assignee} {feedback}", kind="review", task_id=t.id,
                              verdict="reject", title=t.title)
                result = f"#{t.id} 已打回，将在本轮结束后返工。"
        else:
            return f"错误：未知的审核决定 {verdict}"
        self.board.save()
        self._emit_board()
        return result

    def answer(self, task_id, answer) -> str:
        t = self.board.get(task_id)
        if not t or t.status != "asking" or not t.questions:
            return f"错误：任务 #{task_id} 没有在等回答"
        if not answer.strip():
            return "错误：答复不能为空"
        t.questions[-1]["a"] = answer
        t.status = "todo"
        self.board.save()
        self.bus.post(self.lead.name, f"@{t.assignee} {answer}", kind="message", task_id=t.id)
        self._emit_board()
        return f"已回复 #{t.id}，{t.assignee} 会在同一会话里接着做。"

    def cancel(self, task_id, reason) -> str:
        t = self.board.get(task_id)
        if not t or t.status in ("done", "cancelled"):
            return f"错误：任务 #{task_id} 不存在或已结束"
        if t.status == "running":
            return "错误：任务正在执行，无法取消"
        t.status = "cancelled"
        self.board.save()
        self.bus.post(SYSTEM, f"#{t.id} 已取消：{reason}", kind="system")
        self._emit_board()
        return f"#{t.id} 已取消。"

    def finish(self, summary) -> str:
        open_ = self.board.in_status("todo", "running", "review", "interrupted", "asking")
        if open_:
            ids = "、".join(f"#{t.id}" for t in open_)
            return f"错误：还有未结束的任务 {ids}，请先审核或取消。"
        self.finished = True
        self.bus.post(self.lead.name, f"@{HUMAN} {summary}", kind="message", final=True)
        incomplete = self.board.in_status("failed", "cancelled")
        notice = "本阶段完成。" if not incomplete else "本阶段已结束，任务板中有失败或已取消的任务。"
        self.bus.post(SYSTEM, notice + "可以在下方继续提新需求。", kind="system")
        return "已结束。"

    def ask_human(self, question) -> str:
        self._question_offset = len(self.inbox)
        self.waiting_question = question
        self.bus.post(self.lead.name, f"@{HUMAN} {question}", kind="message", question=True)
        return "问题已发到群里。人类回复后会在下一轮发给你；本轮请不要再派新任务。"

    def board_text(self) -> str:
        return self.board.summary_text()

    # ================================================================ 网页控制
    def human_say(self, text: str, *, attachments: list[dict] | None = None, upload_id: str | None = None) -> None:
        meta = {"human": True}
        prompt = text
        if attachments:
            meta.update(attachments=attachments, upload_id=upload_id)
            listing = [{"name": item["name"], "path": item["path"]} for item in attachments]
            prompt = (text or "我发来了附件，请问我想用这些文件做什么。") + "\n\n附件（路径相对于共享项目）：\n" + json.dumps(listing, ensure_ascii=False)
        self.bus.post(HUMAN, text, kind="message", **meta)
        self.inbox.append(prompt)
        self.new_input.set()
        if self.stop_requested and not self.busy:
            self.stop_requested = False

    def pause(self) -> None:
        if self._resume.is_set():
            self._resume.clear()
            self.bus.post(SYSTEM, "已暂停：当前这一步做完后停下。", kind="system")
            self._emit_board()

    def resume(self) -> None:
        if not self._resume.is_set():
            self._resume.set()
            self.bus.post(SYSTEM, "继续。", kind="system")
            self._emit_board()

    async def stop(self) -> None:
        self.stop_requested = True
        self.waiting_question = None
        self._stop_event.set()
        self.new_input.set()
        self._resume.set()
        self.bus.post(SYSTEM, "已请求停止：正在中断执行者…", kind="system")
        self._emit_board()

    def state(self) -> dict:
        return {"paused": not self._resume.is_set(), "round": self.round, "max_rounds": self.max_rounds,
                "cost": round(self.lead.cost_usd, 4), "waiting": self.waiting_question,
                "busy": self.busy, "thinking": self.thinking, "lead": self.lead.name,
                "members": [{"name": self.lead.name, "role": "决策层", "description": "拆任务、派活、审核"}] +
                           [{"name": e.name, "role": "执行层", "description": e.description}
                            for e in self.executors.values()]}

    def _emit_board(self) -> None:
        self.bus.emit({"op": "board", "board": self.board.to_public(), "state": self.state()})

    # ================================================================ 主循环
    async def run(self) -> None:
        for task in self.board.recover():
            self.bus.post(SYSTEM, f"#{task.id} 上次执行中断。请发消息让负责人核对已有改动。", kind="system")
        await self.git.ensure_repo()
        try:
            await self._serve()
        finally:
            try:
                await asyncio.gather(*(ex.stop() for ex in self.executors.values()))
            finally:
                await self.lead.stop()

    async def _serve(self):
        try:
            for ex in self.executors.values():
                await ex.start()
            await self.lead.start()
        except Exception as e:
            self.bus.post(SYSTEM, f"成员启动失败：{e}", kind="system", error=True)
            raise
        names = "、".join([self.lead.name, *self.executors])
        self.bus.post(SYSTEM, f"群成员已上线：{names}", kind="system")
        if not self.board.goal and not self.inbox:
            self.bus.post(SYSTEM, "在下方输入项目目标，负责人就会开始拆任务。", kind="system")
        self._emit_board()
        self.ready.set()

        while not self.closing:
            if not self.inbox:
                self.new_input.clear()
                await self.new_input.wait()
                if self.closing:
                    break
                if not self.inbox:
                    continue
            msgs, self.inbox = self.inbox, []
            self.new_input.clear()
            self.stop_requested = False
            self._stop_event.clear()
            self.finished = False
            if not self.board.goal:
                self.board.goal = msgs[0]
                self.board.save()
                prompt = self._kickoff_prompt(extra=msgs[1:])
            else:
                prompt = self._human_prompt(msgs)
            if self.recent_context:
                prompt = self.recent_context + "\n\n本轮消息：\n" + prompt
                self.recent_context = ""
            self.busy = True
            self._emit_board()
            try:
                for name in list(self._unsafe_executors):
                    await self.executors[name].stop()
                    self._unsafe_executors.remove(name)
                await self._work_loop(prompt)
            except Exception as e:   # 任何意外都不让整个程序崩掉：报到群里，等人类发话
                self.bus.post(SYSTEM, f"调度出错，已停下：{type(e).__name__}: {e}。发消息可以继续。",
                              kind="system", error=True)
            finally:
                self.busy = False
                self._emit_board()

    async def _work_loop(self, prompt: str) -> None:
        nudges = 0
        while not self.stop_requested:
            if not self._resume.is_set():
                await self._resume.wait()
                if self.stop_requested:
                    break
                prompt += self._take_inbox()
            if self.round >= self.max_rounds:
                self.bus.post(SYSTEM, f"已达到最大轮数 {self.max_rounds}，自动停下。发消息可继续（会重置计数）。", kind="system")
                self.round = 0
                return
            if self.max_cost and self.lead.cost_usd >= self.max_cost:
                self.bus.post(SYSTEM, f"负责人花费已达上限 ${self.max_cost}，自动停下。", kind="system")
                return

            self.round += 1
            self.thinking = True
            self._emit_board()
            try:
                await self.lead.step(prompt)
            except Exception as e:
                self.bus.post(SYSTEM, f"负责人出错：{e}", kind="system", error=True)
                return
            finally:
                self.thinking = False
                self._emit_board()
            if self.finished or self.stop_requested:
                return

            if self.waiting_question:
                self.bus.post(SYSTEM, "等待你的回复…", kind="system")
                self.new_input.clear()
                while len(self.inbox) <= self._question_offset and not self.stop_requested:
                    await self.new_input.wait()
                    self.new_input.clear()
                if self.stop_requested:
                    return
                earlier = self.inbox[:self._question_offset]
                del self.inbox[:self._question_offset]
                q, self.waiting_question = self.waiting_question, None
                prompt = f"你问人类：{q}\n人类回复：{self._take_inbox(raw=True)}\n\n当前任务板：\n{self.board.summary_text()}"
                if earlier:
                    prompt += "\n提问前人类另有补充：\n" + "\n".join(earlier)
                continue

            await self._resume.wait()
            if self.stop_requested:
                return
            if self.inbox:
                prompt = self._human_prompt(self.inbox)
                self._take_inbox()
                continue
            ready = [] if self.board.in_status("interrupted") else self.board.ready()
            if not ready:
                nudges += 1
                if nudges > 3:
                    self.bus.post(SYSTEM, "负责人连续几轮没有推进，已停下。你可以在群里插话给方向。", kind="system")
                    return
                prompt = self._nudge_prompt() + self._take_inbox()
                continue
            nudges = 0
            reports = await self._execute(ready)
            if self.stop_requested:
                return
            prompt = self._report_prompt(reports) + self._take_inbox()

    # ================================================================ 执行
    def _pick_batch(self, ready: list[Task]) -> list[Task]:
        batch: list[Task] = [ready[0]]
        if self.max_parallel == 1 or not ready[0].files:
            return batch
        used_agents = {ready[0].assignee}
        used_files = set(ready[0].files)
        for t in ready[1:]:
            if len(batch) >= self.max_parallel:
                break
            if not t.files or t.assignee in used_agents or not self._disjoint(used_files, t.files):
                continue
            batch.append(t)
            used_agents.add(t.assignee)
            used_files.update(t.files)
        return batch

    @staticmethod
    def _disjoint(used: set[str], files: list[str]) -> bool:
        def norm(p):
            return os.path.normcase(os.path.normpath(p.replace("\\", "/"))).replace("\\", "/")
        for f in files:
            for u in used:
                a, b = norm(f), norm(u)
                if a == "." or b == "." or a == b or a.startswith(b + "/") or b.startswith(a + "/"):
                    return False
        return True

    async def _execute(self, ready: list[Task]) -> list[str]:
        batch = self._pick_batch(ready)
        first = batch[0]
        if self._unsafe_executors:
            raise RuntimeError("尚未确认旧执行者停止，暂缓派单")
        for task in batch:
            task.execution_seq = max(task.execution_seq, task.attempts + len(task.questions)) + 1
        namespace = "refs/groupchat" if self.chat_id == "default" else f"refs/groupchat/chats/{self.chat_id}"
        ref = f"{namespace}/task-{first.id}-s{first.execution_seq}"
        base = await self.git.snapshot(ref + "/before")
        clean_start = await self.git.is_clean(base)
        for task in batch:
            task.baseline = base or None
        if self.stop_requested or not self._resume.is_set() or self.inbox:
            return []
        try:
            return await self._execute_batch(batch, base, ref, clean_start)
        except Exception as exc:
            for task in batch:
                if task.status == "running":
                    task.status = "interrupted"
                    task.last_error = f"本次执行或证据收集异常：{exc}"
                    task.last_diff = None
            self.board.save()
            self._emit_board()
            raise

    async def _execute_batch(self, batch, base, ref, clean_start):
        first = batch[0]
        results = await asyncio.gather(*(self._run_one(t) for t in batch), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                self.bus.post(SYSTEM, str(result), kind="system", error=True)
                raise result
        ids = ", ".join(f"#{t.id}" for t in batch)
        end = await self.git.snapshot(ref + "/after")
        if clean_start and base != end:
            await self.git.checkpoint(f"[groupchat] 第{self.round}轮 {ids}")
        elif self.git.enabled and not clean_start and not self._dirty_notice:
            self._dirty_notice = True
            self.bus.post(SYSTEM, "工作区里有没提交的改动（可能是你自己的草稿）。为了不碰它们，这几轮不自动提交，"
                                  "只保存快照；工作区与暂存区干净后会恢复自动提交。回滚方法见 README。", kind="system")

        reports = []
        diff_dir = self.board.path.parent / "diffs"
        diff_dir.mkdir(parents=True, exist_ok=True)
        relative_dir = diff_dir.relative_to(self.ws).as_posix()
        batch_path = None
        if len(batch) > 1 and self.git.enabled:
            batch_path = f"{relative_dir}/batch-{first.id}-s{first.execution_seq}.diff"
            (self.ws / batch_path).write_text(await self.git.diff(base, end), encoding="utf-8")
        for t, res in zip(batch, results):
            paths = t.files if batch_path else None
            diff = await self.git.diff(base, end, paths)
            stat = await self.git.diffstat(base, end) if not batch_path else ""
            if batch_path:
                stat = f"本任务 diff 按声明路径筛选。批次 {ids} 全部变化见 {batch_path}，请一并核对超出范围的修改。"
            if not self.git.enabled:
                stat = "Git 检查点已关闭，未采集差异。"
            rel = None
            if diff:
                rel = f"{relative_dir}/task-{t.id}-s{t.execution_seq}.diff"
                (self.ws / rel).write_text(diff, encoding="utf-8")
                self.bus.post(t.assignee, stat or f"#{t.id} 的改动", kind="diff", task_id=t.id,
                              title=f"#{t.id} 改动", detail=diff[:30000], truncated=len(diff) > 30000)
            if t.last_diff and t.last_diff not in t.evidence:
                t.evidence.append(t.last_diff)
            if rel:
                t.evidence.append(rel)
            t.last_diff = rel
            question = self._extract_question(t, res)
            if question and len(t.questions) >= MAX_QUESTIONS:
                res = self._finish_run(t, ExecResult(False, res.summary, res.thread_id, "提问次数已达上限，任务未完成"))
                question = None
            if question:
                t.status = "asking"
                t.attempts -= 1          # 提问不算一次尝试
                t.questions.append({"q": question, "a": None})
                reports.append(self._question_report(t, question, stat, rel))
            else:
                t.status = "review"
                reports.append(self._task_report(t, res, stat, diff, rel))
        self.board.save()
        self._emit_board()
        return reports

    async def _run_one(self, t: Task) -> ExecResult:
        ex = self.executors[t.assignee]
        t.status = "running"
        t.attempts += 1
        self.board.save()
        self._emit_board()
        async def execute():
            if not ex.alive():
                await ex.start()
                self.bus.post(SYSTEM, f"{ex.name} 已重新上线。", kind="system")
            if self.stop_requested:
                return ExecResult(False, "", t.thread_id, "已停止")
            return await ex.run(t, self._task_prompt(t))

        worker = asyncio.create_task(execute())
        stopped = asyncio.create_task(self._stop_event.wait())
        try:
            done, _ = await asyncio.wait({worker, stopped}, timeout=self.task_timeout,
                                         return_when=asyncio.FIRST_COMPLETED)
            if worker in done:
                try:
                    return self._finish_run(t, worker.result())
                except Exception as exc:
                    await self._force_stop(ex)
                    return self._finish_run(t, ExecResult(False, "", t.thread_id, f"执行异常：{exc}；执行者已关闭"))
            reason = "用户请求停止" if stopped in done else f"超过 {self.task_timeout:g} 秒"
            try:
                await asyncio.wait_for(ex.interrupt(), 10)
            except Exception:
                pass  # 仍需等待终止事件或强制结束
            done, _ = await asyncio.wait({worker}, timeout=10)
            if done and not worker.cancelled() and worker.exception() is None:
                result = worker.result()
                return self._finish_run(t, ExecResult(False, result.summary, result.thread_id, reason + "，执行已结束"))
            await self._force_stop(ex)
            return self._finish_run(t, ExecResult(False, "", t.thread_id, reason + "，已强制结束执行者，下次派活会自动重启"))
        finally:
            stopped.cancel()
            if not worker.done():
                worker.cancel()
            await asyncio.gather(stopped, worker, return_exceptions=True)

    async def _force_stop(self, ex: Executor) -> None:
        try:
            await ex.stop()
        except Exception as exc:
            self._unsafe_executors.add(ex.name)
            raise RuntimeError(f"无法确认 {ex.name} 已关闭，已阻止后续派单：{exc}") from exc

    def _finish_run(self, t: Task, res: ExecResult) -> ExecResult:
        if not res.ok:
            self.bus.post(SYSTEM, f"#{t.id} 没有顺利完成：{res.error}", kind="system", error=True)
        t.thread_id = res.thread_id or t.thread_id
        t.last_error = res.error if not res.ok else ""
        t.result_summary = res.summary
        return res

    def _extract_question(self, t: Task, res: ExecResult) -> str | None:
        if not res.ok:
            return None
        match = re.match(rf"^(?:@{re.escape(self.lead.name)}\s+)?{QUESTION_MARK}\s*(.+)$",
                         res.summary.strip(), re.DOTALL)
        return match.group(1).strip() if match else None

    # ================================================================ 提示词
    def _kickoff_prompt(self, extra: list[str]) -> str:
        more = ("\n人类补充：\n" + "\n".join(extra)) if extra else ""
        return (f"项目目标：{self.board.goal}{more}\n\n工作目录：{self.ws}\n"
                f"当前任务板：\n{self.board.summary_text()}\n\n"
                "请开始：必要时先查看项目，然后拆分并派发任务。")

    def _human_prompt(self, msgs: list[str]) -> str:
        return ("人类在群里说：\n" + "\n".join(msgs) +
                f"\n\n原始目标：{self.board.goal}\n当前任务板：\n{self.board.summary_text()}\n\n请据此决定下一步。")

    def _nudge_prompt(self) -> str:
        review = self.board.in_status("review", "interrupted")
        asking = self.board.in_status("asking")
        blocked = self.board.blocked()
        if asking:
            ids = "、".join(f"#{t.id}" for t in asking)
            msg = f"执行者在等你回答问题，请调用 answer_question：{ids}"
        elif review:
            ids = "、".join(f"#{t.id}" for t in review)
            msg = f"以下任务仍在待审核，请调用 review_task：{ids}"
        elif blocked:
            ids = "、".join(f"#{t.id}" for t in blocked)
            msg = f"以下任务的前置任务已失败或取消，永远无法开工：{ids}。请取消或重新规划。"
        else:
            msg = "现在没有可执行的任务。如果目标已经达成，请调用 finish_project；否则继续派发任务。"
        return f"{msg}\n\n当前任务板：\n{self.board.summary_text()}"

    def _task_report(self, t: Task, res: ExecResult, stat: str, diff: str, rel: str | None) -> str:
        state = "成功" if res.ok else f"失败（{res.error}）"
        summary = res.summary if len(res.summary) <= 3000 else res.summary[:3000] + "…（已截断）"
        parts = [f"### 任务 #{t.id}「{t.title}」— {t.assignee}，第 {t.attempts} 次",
                 f"执行状态：{state}", f"执行者汇报：\n{summary}",
                 f"改动统计：\n{stat}" if stat else ("改动统计：无文件改动" if not diff else "")]
        if t.evidence:
            parts.append("该任务历次执行的差异文件：" + "、".join(t.evidence))
        if rel:
            parts.append(f"完整 diff：{rel}（可用 Read 查看）")
            if len(diff) <= 6000:
                parts.append(f"```diff\n{diff}\n```")
        return "\n".join(p for p in parts if p)

    def _question_report(self, t: Task, question: str, stat: str, rel: str | None) -> str:
        parts = [f"### 任务 #{t.id}「{t.title}」— {t.assignee} 停下来问你",
                 f"问题：{question}",
                 "请用 answer_question 回答（只答问题，不用重复任务说明），它会在同一会话里接着做。"]
        if rel:
            parts.append(f"提问前已有的改动：{rel}")
        return "\n".join(parts)

    def _report_prompt(self, reports: list[str]) -> str:
        return ("执行结果如下。待审核的任务请逐个 review_task（必要时用 git diff / Read 核实）；"
                "执行者提的问题请用 answer_question 回答。然后决定下一步。\n\n"
                + "\n\n".join(reports) + f"\n\n当前任务板：\n{self.board.summary_text()}")

    def _task_prompt(self, t: Task) -> str:
        lead = self.lead.name
        acc = "\n".join(f"- {a}" for a in t.acceptance) or "- （未写明）"
        files = "、".join(t.files) if t.files else "（未限定）"
        extra = ""
        answered = [q for q in t.questions if q.get("a")]
        if answered:
            extra += "\n\n## 你之前问过的问题和 " + lead + " 的回答\n" + "\n".join(
                f"- 问：{q['q']}\n  答：{q['a']}" for q in answered)
        if t.feedback:
            extra += "\n\n## " + lead + " 的返工意见（请逐条处理）\n" + "\n".join(
                f"{i}. {f}" for i, f in enumerate(t.feedback, 1))
        if len(t.questions) >= MAX_QUESTIONS:
            ask_rule = "- 这个任务已经问过很多次了，不要再提问：自己做合理假设，并在汇报里说明。\n"
        else:
            ask_rule = (f"- 如果缺少关键信息、不问就很可能做错，就停下来提问：最后一条消息写「@{lead} {QUESTION_MARK}你的问题」，"
                        "然后结束本轮，不要继续改文件。能自己合理判断的小事不要问。\n")
        status = "继续" if (answered or t.feedback) else "开始"
        return (f"你是一个 AI 工作群里的执行者 {t.assignee}。群里有发布任务的人类，还有负责人 {lead}（拆任务、审核）。"
                f"{lead} 在群里 @ 了你，请{status}下面的任务。\n\n"
                f"## 任务 #{t.id}：{t.title}\n{t.instructions}\n\n## 完成标准\n{acc}\n\n"
                f"## 你负责的文件/目录\n{files}\n只修改这些；如果必须改别的文件，请在汇报里说明原因。"
                f"{extra}\n\n## 群聊规矩\n"
                f"- 你说的每句话都会显示在群聊里，像同事之间说话一样简短自然，用中文。\n"
                f"- 开工时先发一句「@{lead} 收到，……」，简单说你打算怎么做。\n"
                + ask_rule +
                f"- 写文件、读文件时一律用完整路径（工作区是 {self.ws}）。Windows 沙箱里相对路径可能被算到 C 盘根目录。\n"
                "- 不要修改 .groupchat 目录。\n"
                "- 尽量自己验证（运行代码/测试），不要只说“应该可以”。\n"
                f"- 完成后最后一条消息以「@{lead}」开头汇报：做了什么、怎么验证的（命令和结果）、还有什么遗留问题。")

    def _take_inbox(self, raw: bool = False) -> str:
        if not self.inbox:
            return ""
        msgs, self.inbox = self.inbox, []
        self.new_input.clear()
        text = "\n".join(msgs)
        return text if raw else f"\n\n【人类插话】\n{text}"
