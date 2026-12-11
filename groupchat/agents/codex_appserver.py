"""执行层：Codex App Server 适配器。

通信方式：启动 `codex app-server`，通过 stdin/stdout 收发一行一个的 JSON（JSON-RPC，省略 "jsonrpc" 字段）。
  1. initialize → initialized          握手
  2. thread/start                       每个任务开一个新会话（上下文干净）
  3. turn/start                         把任务说明发过去
  4. 接收通知：item/started、item/agentMessage/delta、item/completed、turn/completed ...
返工时复用同一个 thread，Codex 记得自己上次做了什么。
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from .base import ExecResult, Executor
from ..windows_packages import install_locations

_OUTPUT_TAIL = 3000  # 命令输出在群聊里只显示末尾这么多字符


class RpcReplyError(RuntimeError):
    """The server replied to the request with an application error."""


def windows_executor_env() -> dict[str, str] | None:
    """Use a native Python in the worker when PATH resolves to a Store alias."""
    store_dirs = [Path(os.environ[key]) / subdir for key, subdir in
                  (("LOCALAPPDATA", "Microsoft/WindowsApps"), ("ProgramFiles", "WindowsApps"))
                  if os.environ.get(key)]
    selected = shutil.which("python.exe")
    if selected and not any(Path(selected).is_relative_to(root) for root in store_dirs):
        return None

    # A user's native interpreter later in PATH takes priority over the Codex runtime.
    entries = os.get_exec_path()
    candidates = [Path(entry) / "python.exe" for entry in entries if os.path.isabs(entry)]
    candidates.append(Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe")
    for python in candidates:
        if not any(python.is_relative_to(root) for root in store_dirs) and python.is_file():
            env = os.environ.copy()
            env["PATH"] = os.pathsep.join([str(python.parent), *entries])
            return env
    return None


def find_codex(command: str = "codex") -> str:
    """优先使用显式路径或 PATH 上的 CLI，桌面版优先查当前注册的应用包。"""
    if os.path.isabs(command) and os.path.isfile(command):
        return command
    found = shutil.which(command)
    local = os.environ.get("LOCALAPPDATA")
    legacy = Path(local, "OpenAI", "Codex", "bin") if local else None
    standard = command.lower() in ("codex", "codex.exe")
    if found and not (standard and legacy and Path(found).is_relative_to(legacy)):
        return found
    if standard and os.name == "nt":
        # A desktop update can leave an older CLI in AppData with a stale model list.
        try:
            roots = install_locations("OpenAI.Codex")
        except (OSError, subprocess.TimeoutExpired):
            roots = []
        for root in roots:
            exe = root / "app/resources/codex.exe"
            if exe.is_file():
                return str(exe)
    if found:
        return found
    if standard and legacy:
        candidates = [path for path in legacy.glob("*/codex.exe") if path.is_file()]
        if candidates:
            return str(max(candidates, key=lambda p: p.stat().st_mtime))
    raise FileNotFoundError(
        f"找不到 Codex（{command}）。请安装 Codex CLI（npm install -g @openai/codex），"
        f"或在 config.json 的 command 里写 codex.exe 的完整路径。")


class CodexAppServer(Executor):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.proc: asyncio.subprocess.Process | None = None
        self._ready = False
        self._stop_lock = asyncio.Lock()
        self._exit_task = None
        self._job = None
        self._next_id = 1
        self._pending: dict[int, asyncio.Future] = {}
        self._queues: dict[str, asyncio.Queue] = {}   # threadId → 通知队列
        self._reader: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._interrupt_requested = False
        self._active: tuple[str, str] | None = None   # (threadId, turnId)
        self._overridden_threads: set[str] = set()
        self._effort_overrides: set[str] = set()
        self._default_model: str | None = None
        self._catalog_default: str | None = None
        self._catalog: dict[str, dict] = {}
        self._native_settings: dict | None = None

    # ------------------------------------------------------------------ 进程与握手
    def alive(self) -> bool:
        return self._ready and self.proc is not None and self.proc.returncode is None and not self._reader.done()

    async def start(self) -> None:
        # 释放旧连接，清理进程内队列。持久化的 thread 可通过 thread/resume 恢复。
        if self.proc is not None or self._job is not None:
            await self.stop()
        self._queues.clear()
        self._pending.clear()
        self._overridden_threads.clear()
        self._effort_overrides.clear()
        self._default_model = self._catalog_default = None
        self._catalog.clear()
        self._native_settings = None
        self._active = None
        exe = await asyncio.to_thread(find_codex, self.cfg.get("command", "codex"))
        args = [exe, "app-server", *self.cfg.get("extra_args", [])]
        if sys.platform == "win32" and self.cfg.get("prefer_mxc", False):
            args.extend(["-c", "features.prefer_mxc=true"])
        if sys.platform == "win32" and exe.lower().endswith((".cmd", ".bat")):
            args = ["cmd.exe", "/c", *args]   # npm 在 Windows 上装的是 codex.cmd
        kwargs = {}
        if sys.platform == "win32":
            kwargs["env"] = windows_executor_env()
            mode = self.cfg.get("windows_job", "allow_breakaway")
            if mode not in ("strict", "allow_breakaway", "off"):
                raise ValueError(f"无效的 windows_job 设置：{mode}")
            if mode != "off":
                from .windows_job import WindowsJob
                self._job = WindowsJob(allow_breakaway=(mode != "strict"))
                kwargs["creationflags"] = 0x00000004  # attach() resumes the initial thread.
        else:
            kwargs["start_new_session"] = True
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *args, cwd=str(self.workspace), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=64 * 1024 * 1024, **kwargs)
            if self._job:
                self._job.attach(self.proc.pid)
            self._reader = asyncio.create_task(self._read_loop())
            self._stderr_task = asyncio.create_task(self._drain_stderr())
            self._exit_task = asyncio.create_task(self._watch_exit(self.proc))
            await self._request("initialize", {
                "clientInfo": {"name": "ai_groupchat", "title": "AI Groupchat", "version": "0.1.0"},
            }, timeout=60)
            await self._send({"method": "initialized", "params": {}})
            self._ready = True
            self.bus.post("系统", f"{self.name} 已连接：{exe}", kind="system")
        except BaseException:
            await self.stop()
            raise

    async def _watch_exit(self, process):
        # A descendant can keep stdout open after the CLI exits.
        while process.returncode is None:
            await asyncio.sleep(.1)
        try:
            await self.stop()
        except Exception as exc:
            self.bus.post("系统", f"执行者退出后的清理失败：{exc}", kind="system", error=True)
            self._wake_waiters()

    async def stop(self) -> None:
        async with self._stop_lock:
            await self._close_process()

    async def _close_process(self):
        self._ready = False
        if self._job:
            await self._job.stop()
            self._job = None
        if self.proc:
            if sys.platform != "win32":
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            elif self.proc.returncode is None:
                # Also covers failure before the suspended process joined the job.
                try:
                    self.proc.kill()
                except ProcessLookupError:
                    pass
            await asyncio.wait_for(self.proc.wait(), 5)
        readers = [t for t in (self._reader, self._stderr_task, self._exit_task)
                   if t and t is not asyncio.current_task()]
        for t in readers:
            t.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
        self.proc = None
        self._wake_waiters()

    def _wake_waiters(self):
        for q in self._queues.values():
            q.put_nowait(("__process_exit__", {}))
        for fut in self._pending.values():
            if not fut.done():
                fut.set_result({"error": "Codex 连接已关闭"})

    async def interrupt(self) -> None:
        self._interrupt_requested = True
        if self._active:
            thread_id, turn_id = self._active
            try:
                await self._request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=10)
            except Exception:
                pass

    @property
    def default_efforts(self) -> list[str]:
        item = self._catalog.get(self._default_model or "", {})
        return item.get("efforts", [])

    async def model_options(self) -> tuple[list[dict], str]:
        if not self.alive():
            return [], "Codex 尚未连接，请稍后刷新。"
        try:
            choices = await asyncio.wait_for(self._list_models(), timeout=8)
        except (asyncio.TimeoutError, OSError, RuntimeError) as exc:
            return [], f"无法读取 Codex 模型列表，请稍后刷新。{exc}"
        try:
            await self._restore_default_model()
        except (asyncio.TimeoutError, OSError, RuntimeError):
            return choices, "无法确认 Codex 默认模型。可选择具体模型以设置思考强度。"
        return choices, "" if choices else "Codex 当前没有返回可选模型。"

    async def _list_models(self) -> list[dict]:
        params = {"limit": 100}
        seen_cursors = set()
        models = {}
        catalog_default = None
        while True:
            page = await self._request("model/list", params, timeout=8)
            for item in page.get("data") or []:
                value = item.get("model") or item.get("id")
                if not isinstance(value, str) or not value or item.get("hidden"):
                    continue
                levels = [entry["reasoningEffort"] for entry in item.get("supportedReasoningEfforts") or []
                          if isinstance(entry, dict) and isinstance(entry.get("reasoningEffort"), str)]
                models[value] = {"value": value, "label": item.get("displayName") or value,
                                 "efforts": list(dict.fromkeys(levels)), "default_effort": item.get("defaultReasoningEffort")}
                if item.get("isDefault"):
                    catalog_default = value
            cursor = page.get("nextCursor")
            if not cursor:
                self._catalog = models
                self._catalog_default = catalog_default
                return list(models.values())
            if cursor in seen_cursors:
                raise RuntimeError("Codex 返回了重复的模型分页标记。")
            seen_cursors.add(cursor)
            params = {"limit": 100, "cursor": cursor}

    async def _read_native_settings(self) -> dict:
        if self._native_settings is None:
            reply = await self._request("config/read", {"cwd": str(self.workspace), "includeLayers": False}, timeout=8)
            config = reply.get("config") or {}
            self._native_settings = {"model": config.get("model"), "effort": config.get("model_reasoning_effort")}
        return self._native_settings

    async def _restore_default_model(self) -> str:
        if not self._default_model:
            self._default_model = (await self._read_native_settings())["model"]
            if not self._default_model:
                if not self._catalog_default:
                    await asyncio.wait_for(self._list_models(), timeout=8)
                self._default_model = self._catalog_default
            if not self._default_model:
                raise RuntimeError("Codex 未提供默认模型，无法将这个会话切回默认设置。")
        return self._default_model

    async def _default_effort_for(self, model: str) -> str | None:
        configured = (await self._read_native_settings())["effort"]
        if not self._catalog:
            await asyncio.wait_for(self._list_models(), timeout=8)
        item = self._catalog.get(model)
        if item is None or configured in item["efforts"]:
            return configured
        return item["default_effort"]

    # ------------------------------------------------------------------ 执行任务
    async def run(self, task, prompt):
        self._interrupt_requested = False
        model = self.cfg.get("model")
        effort = self.cfg.get("effort")
        thread_id = task.thread_id if self.cfg.get("reuse_thread_on_rework", True) else None
        if thread_id and thread_id not in self._queues:
            try:
                resumed = await self._request("thread/resume", self._thread_params(model, threadId=thread_id), timeout=120)
            except RpcReplyError:
                # 恢复失败的原因可能五花八门（会话被清理、协议版本不同……）。任务说明和历史问答本来就会完整重发，
                # 所以一律退回新开会话，而不是让这个任务每次都失败。
                self.bus.post("系统", f"#{task.id} 旧会话接不上了，带着任务说明和之前的问答新开一个会话。", kind="system")
                thread_id = None
            else:
                thread_id = resumed["thread"]["id"]
                self._queues[thread_id] = asyncio.Queue()
                # A loaded conversation can carry a model override from a previous process.
                if resumed.get("model"):
                    self._overridden_threads.add(thread_id)
                if resumed.get("reasoningEffort"):
                    self._effort_overrides.add(thread_id)
        if not thread_id:
            res = await self._request("thread/start", self._thread_params(model), timeout=120)
            thread_id = res["thread"]["id"]
            self._queues[thread_id] = asyncio.Queue()
            if not model and res.get("model"):
                self._default_model = res["model"]
        task.thread_id = thread_id
        q = self._queues[thread_id]
        while not q.empty():
            q.get_nowait()

        if self._interrupt_requested:
            return ExecResult(False, "", thread_id, "已在开工前停止")
        turn_params: dict[str, Any] = {"threadId": thread_id, "input": [{"type": "text", "text": prompt}]}
        # App Server persists turn model overrides in the thread. An omitted model
        # after a switch would keep using the previous model.
        if model:
            turn_params["model"] = model
            self._overridden_threads.add(thread_id)
        elif thread_id in self._overridden_threads:
            turn_params["model"] = await self._restore_default_model()
        if effort:
            turn_params["effort"] = effort
            self._effort_overrides.add(thread_id)
        elif model or thread_id in self._effort_overrides or thread_id in self._overridden_threads:
            target_model = turn_params.get("model") or await self._restore_default_model()
            default = await self._default_effort_for(target_model)
            if default:
                turn_params["effort"] = default
            elif thread_id in self._effort_overrides:
                raise RuntimeError("Codex 未提供此模型的默认思考强度，无法可靠还原当前会话。")
        res = await self._request("turn/start", turn_params, timeout=120)
        if not effort:
            self._effort_overrides.discard(thread_id)
        if not model:
            self._overridden_threads.discard(thread_id)
        turn_id = (res.get("turn") or {}).get("id", "")
        if not turn_id:
            raise asyncio.TimeoutError("无法确认已启动的 turn 编号")
        self._active = (thread_id, turn_id)

        bubbles: dict[str, tuple[int, str]] = {}   # itemId → (消息id, 已有文本)
        last_text = ""
        try:
            if self._interrupt_requested:
                await self.interrupt()
            while True:
                method, p = await q.get()
                event_turn = p.get("turnId") or (p.get("turn") or {}).get("id")
                if event_turn and event_turn != turn_id:
                    continue
                if method == "item/started":
                    item = p.get("item") or {}
                    if item.get("type") == "agentMessage":
                        msg = self.bus.post(self.name, "…")
                        bubbles[item.get("id", "")] = (msg["id"], "")
                elif method == "item/agentMessage/delta":
                    iid = p.get("itemId", "")
                    if iid in bubbles:
                        mid, txt = bubbles[iid]
                        txt += p.get("delta", "") or p.get("text", "")
                        bubbles[iid] = (mid, txt)
                        self.bus.update(mid, txt)
                elif method == "item/completed":
                    last_text = self._on_item_completed(p.get("item") or {}, bubbles, last_text)
                elif method == "turn/completed":
                    turn = p.get("turn") or {}
                    if turn.get("id") != turn_id:
                        continue
                    status = turn.get("status", "unknown")
                    err = (turn.get("error") or {}).get("message", "")
                    return ExecResult(ok=(status == "completed"), summary=last_text or "（没有文字汇报）",
                                      thread_id=thread_id, error=err or ("" if status == "completed" else status))
                elif method == "__process_exit__":
                    raise ConnectionError("Codex 执行连接意外关闭")
        finally:
            self._active = None

    def _thread_params(self, model=None, **extra):
        params = {"cwd": str(self.workspace), "approvalPolicy": self.cfg.get("approval_policy", "never"),
                  "sandbox": self.cfg.get("sandbox", "workspace-write"), **extra}
        if model:
            params["model"] = model
        return params

    def _on_item_completed(self, item: dict, bubbles: dict, last_text: str) -> str:
        typ = item.get("type", "")
        iid = item.get("id", "")
        if typ == "agentMessage":
            text = item.get("text", "")
            if iid in bubbles:
                self.bus.update(bubbles[iid][0], text)
            elif text:
                self.bus.post(self.name, text)
            return text or last_text
        if typ == "commandExecution":
            cmd = item.get("command", "")
            if isinstance(cmd, list):
                cmd = " ".join(cmd)
            out = item.get("aggregatedOutput") or item.get("output") or ""
            code = item.get("exitCode", item.get("exit_code", ""))
            status = item.get("status", "")
            detail = (out[-_OUTPUT_TAIL:] if len(out) > _OUTPUT_TAIL else out)
            self.bus.post(self.name, f"$ {cmd}", kind="tool", title=f"命令（退出码 {code} {status}）".strip(),
                          detail=detail)
        elif typ == "fileChange":
            changes = item.get("changes") or []
            paths = [c.get("path", "?") + (f" ({c.get('kind')})" if isinstance(c.get("kind"), str) else "")
                     for c in changes if isinstance(c, dict)]
            status = item.get("status") or "unknown"
            label = {"completed": "文件操作已完成", "failed": "文件操作失败",
                     "declined": "文件操作已拒绝"}.get(status, f"文件操作（{status}）")
            self.bus.post(self.name, label + "：" + ("、".join(paths) or "（未列出）"), kind="tool",
                          title=label, detail="\n".join(paths))
        elif typ in ("mcpToolCall", "webSearch", "dynamicToolCall"):
            self.bus.post(self.name, f"调用 {typ}", kind="tool", title=typ,
                          detail=json.dumps(item, ensure_ascii=False)[:_OUTPUT_TAIL])
        # reasoning / plan 等内部过程不刷到群里
        return last_text

    # ------------------------------------------------------------------ JSON-RPC 底层
    async def _send(self, obj: dict) -> None:
        assert self.proc and self.proc.stdin
        self.proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

    async def _request(self, method: str, params: dict, timeout: float = 60) -> dict:
        rid = self._next_id
        self._next_id += 1
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._send({"method": method, "id": rid, "params": params})
            msg = await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(rid, None)
        if "error" in msg:
            error = msg["error"]
            if isinstance(error, dict):
                raise RpcReplyError(f"Codex {method} 出错：{error}")
            raise ConnectionError(f"Codex {method} 连接中断：{error}")
        return msg.get("result") or {}

    async def _read_loop(self) -> None:
        try:
            await self._read_messages()
        finally:
            self._ready = False
            self._wake_waiters()

    async def _read_messages(self):
        assert self.proc and self.proc.stdout
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "id" in msg and ("result" in msg or "error" in msg) and "method" not in msg:
                fut = self._pending.get(msg["id"])
                if fut and not fut.done():
                    fut.set_result(msg)
            elif "id" in msg and "method" in msg:
                await self._on_server_request(msg)
            elif "method" in msg:
                self._route(msg["method"], msg.get("params") or {})

    def _route(self, method: str, params: dict) -> None:
        tid = params.get("threadId") or (params.get("turn") or {}).get("threadId")
        if not tid and self._active:
            tid = self._active[0]
        q = self._queues.get(tid or "")
        if q:
            q.put_nowait((method, params))

    async def _on_server_request(self, msg: dict) -> None:
        """Codex 反过来问我们的请求（主要是审批）。没有人类在场，一律拒绝并在群里提示。"""
        method = msg["method"]
        if method.endswith("requestApproval"):
            p = msg.get("params") or {}
            what = p.get("command") or p.get("reason") or method
            self.bus.post("系统", f"{self.name} 请求越权操作，已自动拒绝：{what}", kind="system")
            await self._send({"id": msg["id"], "result": {"decision": "decline"}})
        else:
            await self._send({"id": msg["id"], "error": {"code": -32601, "message": f"客户端不支持 {method}"}})

    async def _drain_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        while await self.proc.stderr.readline():
            pass
