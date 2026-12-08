"""Project-local chat catalogue. Only the selected chat owns running model clients."""
from __future__ import annotations

import asyncio
import copy
import json
import sqlite3
import time
import uuid
from pathlib import Path

from .board import Board
from .bus import Bus
from .gitops import Git
from .model_settings import ModelSettings
from .orchestrator import Orchestrator
from .projects import (PROJECTS, ChatError, _DRAFT, _check_identity, ensure_project_dir, project_path,
                       reserve_task_name, selected_workspace, stored_workspace, task_label)


def _recent_context(bus: Bus) -> str:
    rows = bus.db.execute(
        """SELECT sender, substr(text,1,1500), meta FROM messages
           WHERE kind IN ('message','task','review') ORDER BY id DESC LIMIT 32"""
    )
    recent = []
    remaining = 12000
    for sender, text, meta in rows:
        files = json.loads(meta or "{}").get("attachments", [])
        paths = [f["path"] for f in files if isinstance(f.get("path"), str)]
        line = f"{sender}：{text}"
        if paths:
            line += "\n附件：" + "、".join(paths)
        recent.append(line[:remaining])
        remaining -= len(recent[-1]) + 1
        if remaining <= 0:
            break
    if not recent:
        return ""
    return "本对话最近的聊天记录（供续接时参考）：\n" + "\n".join(reversed(recent))


class ChatManager:
    def __init__(self, cfg: dict, workspace: Path, git):
        self.cfg = copy.deepcopy(cfg)
        self.ws = workspace.resolve()
        self.git = git
        self.root = workspace / ".groupchat"
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = asyncio.Lock()
        self.closing = False
        self.worker_exited = asyncio.Event()
        self.serving = False
        self.catalog = sqlite3.connect(self.root / "chats.sqlite3")
        self.worker: asyncio.Task | None = None
        try:
            with self.catalog:
                self.catalog.execute("""CREATE TABLE IF NOT EXISTS chats(
                    seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, title TEXT NOT NULL DEFAULT '',
                    created REAL NOT NULL, round_count INTEGER NOT NULL DEFAULT 0,
                    cost REAL NOT NULL DEFAULT 0, paused INTEGER NOT NULL DEFAULT 0)""")
                self.catalog.execute("""CREATE TABLE IF NOT EXISTS selection(
                    singleton INTEGER PRIMARY KEY CHECK (singleton=1), chat_id TEXT NOT NULL)""")
                self.catalog.execute("""CREATE TABLE IF NOT EXISTS project_dirs(
                    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, ready INTEGER NOT NULL)""")
                self.catalog.execute("""CREATE TABLE IF NOT EXISTS project_renames(
                    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE)""")
                pending = self.catalog.execute("""SELECT p.id,p.name,r.name FROM project_dirs p
                    JOIN project_renames r ON p.id=r.id""").fetchall()
                for chat_id, old, new in pending:
                    try:
                        actual = stored_workspace(self.ws, self.catalog, chat_id, old)
                    except ChatError:
                        continue  # Report a missing project when that chat is opened.
                    if actual.name == new:
                        self.catalog.execute("UPDATE project_dirs SET name=? WHERE id=?", (new, chat_id))
                    self.catalog.execute("DELETE FROM project_renames WHERE id=?", (chat_id,))
                self.catalog.execute("INSERT OR IGNORE INTO chats(id,created) VALUES ('default',?)", (time.time(),))
                self.catalog.execute("INSERT OR IGNORE INTO selection VALUES (1,'default')")
            self.active_id, = self.catalog.execute("SELECT chat_id FROM selection WHERE singleton=1").fetchone()
            self.orch, self.models = self._open(self.active_id)
        except BaseException:
            self.catalog.close()
            raise

    def _open(self, chat_id):
        folder = self.catalog.execute("SELECT name FROM project_dirs WHERE id=?", (chat_id,)).fetchone()
        workspace = stored_workspace(self.ws, self.catalog, chat_id, folder[0] if folder else None)
        git = self.git
        data = self.root
        if folder:
            data = workspace / ".groupchat"
            git = Git(workspace, enabled=self.git.enabled, managed_parent=self.ws)
        elif chat_id != "default":
            self._validate_id(chat_id)
            data = self.root / "chats" / chat_id
            if data.resolve() != self.root.resolve() / "chats" / chat_id:
                raise ChatError(409, "对话目录包含重定向，无法打开。")
        board = Board(data / "board.json")
        bus = Bus(data / "chat.db")
        try:
            orch = Orchestrator(copy.deepcopy(self.cfg), workspace, bus, board, git,
                                chat_id=chat_id, recent_context=_recent_context(bus))
            runtime = self.catalog.execute("SELECT round_count,cost,paused FROM chats WHERE id=?", (chat_id,)).fetchone()
            if runtime:
                orch.round, orch.lead.cost_usd, paused = runtime
                if paused:
                    orch._resume.clear()
            return orch, ModelSettings(orch, settings_dir=self.root)
        except BaseException:
            bus.db.close()
            raise

    @staticmethod
    def _validate_id(chat_id):
        try:
            parsed = uuid.UUID(chat_id)
        except (ValueError, AttributeError, TypeError):
            raise ChatError(400, "对话编号无效，请刷新后重试。") from None
        if parsed.version != 4 or str(parsed) != chat_id:
            raise ChatError(400, "对话编号无效，请刷新后重试。")

    def _title(self):
        return next(iter(self.orch.board.goal.strip().splitlines()), "")[:60]

    def _save_active_state(self):
        self.catalog.execute("UPDATE chats SET title=?,round_count=?,cost=?,paused=? WHERE id=?",
                             (self._title(), self.orch.round, self.orch.lead.cost_usd,
                              self.orch.state()["paused"], self.active_id))

    def listing(self):
        items = []
        for seq, chat_id, title, created, folder, pending in self.catalog.execute(
                """SELECT c.seq,c.id,c.title,c.created,p.name,r.name FROM chats c
                   LEFT JOIN project_dirs p ON p.id=c.id
                   LEFT JOIN project_renames r ON r.id=c.id ORDER BY c.seq DESC"""):
            if chat_id == self.active_id:
                title = self._title()
                if folder:
                    folder = self.orch.ws.name
            elif pending and not project_path(self.ws, folder).exists():
                folder = pending
            items.append({"id": chat_id, "title": title or f"对话 {seq}", "created": created,
                          "awaiting_task_name": bool(folder and not title and _DRAFT.fullmatch(folder)),
                          "workspace": str(project_path(self.ws, folder))})
        return {"active": self.active_id, "chats": items}

    async def start(self):
        if self.worker is None:
            self.worker = await self._launch(self.orch)
        self.serving = True

    async def _reconnect(self):
        try:
            await self.start()
        except Exception as exc:
            raise ChatError(503, f"群成员重新连接失败：{exc}。可以再次发送。") from exc

    async def name_first_task(self, text, files=()):
        """Run under the mutation lock, before the first message is published."""
        if self.serving and self.worker is None:
            await self._reconnect()
        old = self.orch.ws
        if (old.parent != self.ws / PROJECTS or not _DRAFT.fullmatch(old.name)
                or self.orch.board.goal or self.orch.inbox or self.orch.busy):
            return
        chat_id = self.active_id
        try:
            tracked = await self.git.tracked_children(PROJECTS)
            new = reserve_task_name(self.ws, self.catalog, chat_id, old, task_label(text, files), tracked)
            await self.git.exclude_managed_project(new.relative_to(self.ws))
        except (OSError, sqlite3.Error, RuntimeError) as exc:
            raise ChatError(500, f"无法保存项目文件夹名：{exc}") from exc
        with self.catalog:
            self._save_active_state()
        running = self.worker is not None
        if running:
            self.orch.closing = True
            self.orch.new_input.set()
            await self.worker
            self.worker = None
        self.orch.bus.emit({"op": "reconnect"})
        self.orch.bus.db.close()
        try:
            _check_identity(old, chat_id)
            if (old.parent != new.parent or new.parent.resolve() != self.ws / PROJECTS
                    or new.exists() or new.is_symlink()):
                raise ChatError(409, "目标文件夹已被占用，请重新发送。")
            old.rename(new)
            with self.catalog:
                self.catalog.execute("UPDATE project_dirs SET name=? WHERE id=?", (new.name, chat_id))
                self.catalog.execute("DELETE FROM project_renames WHERE id=?", (chat_id,))
        except OSError as exc:
            raise ChatError(409, "项目文件夹无法改名。请检查写入权限，关闭占用该目录的程序，再点发送。") from exc
        except sqlite3.Error as exc:
            raise ChatError(500, f"项目目录记录更新失败，请重试：{exc}") from exc
        finally:
            self.orch, self.models = self._open(chat_id)
            if running:
                await self._reconnect()

    async def _launch(self, orch):
        orch.closing = False
        orch.ready.clear()
        worker = asyncio.create_task(orch.run())
        ready = asyncio.create_task(orch.ready.wait())
        try:
            await asyncio.wait({ready, worker}, return_when=asyncio.FIRST_COMPLETED)
            if worker.done():
                worker.result()
                raise RuntimeError("群聊成员启动后意外退出。")
            def monitor(_):
                if not orch.closing:
                    self.worker_exited.set()
            worker.add_done_callback(monitor)
            return worker
        except BaseException:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            raise
        finally:
            ready.cancel()
            await asyncio.gather(ready, return_exceptions=True)

    async def create(self, request_id):
        self._validate_id(request_id)
        if self.catalog.execute("SELECT 1 FROM chats WHERE id=?", (request_id,)).fetchone():
            return self.listing()
        return await self._switch(request_id, create=True)

    async def select(self, chat_id):
        if chat_id != "default":
            self._validate_id(chat_id)
        if not self.catalog.execute("SELECT 1 FROM chats WHERE id=?", (chat_id,)).fetchone():
            raise ChatError(404, "这段对话不存在，请刷新对话列表。")
        if chat_id == self.active_id:
            return self.listing()
        return await self._switch(chat_id, create=False)

    async def _switch(self, chat_id: str, *, create: bool):
        if self.orch.busy or self.orch.thinking or self.orch.waiting_question or self.orch.inbox:
            raise ChatError(409, "当前对话正在处理消息。等本轮结束，或点击「停止」后再切换。")
        try:
            if create:
                tracked = await self.git.tracked_children(PROJECTS)
                workspace = ensure_project_dir(self.ws, self.catalog, chat_id, tracked)
                await self.git.exclude_managed_project(workspace.relative_to(self.ws))
            next_orch, next_models = self._open(chat_id)
        except (OSError, sqlite3.Error, json.JSONDecodeError, RuntimeError) as exc:
            raise ChatError(500, f"对话记录无法打开：{exc}") from exc
        next_worker = None
        running = self.serving
        try:
            if self.worker is not None:
                self.orch.closing = True
                self.orch.new_input.set()
                await self.worker
                self.worker = None
            if running:
                next_worker = await self._launch(next_orch)
            with self.catalog:
                self._save_active_state()
                if create:
                    self.catalog.execute("INSERT INTO chats(id, created) VALUES (?,?)", (chat_id, time.time()))
                self.catalog.execute("UPDATE selection SET chat_id=? WHERE singleton=1", (chat_id,))
        except BaseException as exc:
            if next_worker is not None:
                next_orch.closing = True
                next_orch.new_input.set()
                await asyncio.gather(next_worker, return_exceptions=True)
            next_orch.bus.db.close()
            if isinstance(exc, asyncio.CancelledError):
                raise
            if running and (self.worker is None or self.worker.done()):
                # Keep the original chat usable if the new clients failed to start.
                self.orch.recent_context = _recent_context(self.orch.bus)
                self.worker = await self._launch(self.orch)
            raise ChatError(500, f"切换对话失败：{exc}") from exc
        old_bus = self.orch.bus
        self.active_id, self.orch, self.models, self.worker = chat_id, next_orch, next_models, next_worker
        old_bus.db.close()
        return self.listing()

    async def close(self):
        self.closing = True
        async with self.lock:
            try:
                if self.worker is not None:
                    self.orch.closing = True
                    self.worker.cancel()
                    await asyncio.gather(self.worker, return_exceptions=True)
                    self.worker = None
                with self.catalog:
                    self._save_active_state()
            finally:
                self.orch.bus.db.close()
                self.catalog.close()
