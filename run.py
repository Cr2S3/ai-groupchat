"""启动 AI 工作群。

  python run.py --workspace "D:/projects/my-task"          真实模式（Claude 决策 + Codex 执行）
  python run.py --workspace "D:/projects/my-task" "目标…"  带初始目标启动
  python run.py --demo                                     演示模式（假成员，不花 token）
"""
from __future__ import annotations

from contextlib import contextmanager
import http.client
import os
import argparse
import asyncio
import json
import sys
import tempfile
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from groupchat.board import Board          # noqa: E402
from groupchat.desktop import launch_project as open_in_app
from groupchat.bus import Bus              # noqa: E402
from groupchat.chats import ChatError, ChatManager, selected_workspace  # noqa: E402
from groupchat.gitops import Git, WorkspaceError, prepare_git  # noqa: E402
from groupchat.orchestrator import Orchestrator  # noqa: E402
from groupchat.projects import managed_project_owner
from groupchat.web import WebServer        # noqa: E402

DEMO_CONFIG = {
    "lead": {"type": "mock", "name": "Claude", "demo_executor": "Codex"},
    "executors": [{"type": "mock", "name": "Codex", "description": "（演示）写代码、跑命令"}],
    "limits": {"max_rounds": 20, "max_attempts_per_task": 3, "max_parallel": 1, "task_timeout_sec": 60},
    "web": {"host": "127.0.0.1", "port": 8765},
    "git_checkpoints": True,
}


def default_workspace() -> Path:
    """Keep the shortcut's shared project in Documents, independent of the install directory."""
    documents = Path.home() / "Documents"
    if sys.platform == "win32":
        import ctypes

        path = ctypes.create_unicode_buffer(260)
        # CSIDL_PERSONAL is the user's Documents folder, including redirected locations.
        if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, path) == 0 and path.value:
            documents = Path(path.value)
    return documents / "Codex" / "群聊项目"


def pick_workspace() -> Path | None:
    from tkinter import Tk, filedialog

    root = Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)
        choice = filedialog.askdirectory(parent=root, title="选择 Claude 和 Codex 的项目文件夹",
                                         initialdir=str(Path.home()), mustexist=True)
        return Path(choice) if choice else None
    finally:
        root.destroy()


def open_existing_chat(data: Path, demo: bool = False, chat_id: str | None = None) -> bool:
    """Reopen only a responding local instance belonging to this workspace."""
    try:
        saved = json.loads((data / "instance.json").read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            return False
        location = saved.get("workspace")
        if not isinstance(location, str) or Path(location) != data.parent.resolve():
            return False
        port, expected = saved.get("port"), saved.get("id")
        if type(port) is not int or not 1 <= port <= 65535 or not isinstance(expected, str) or not expected:
            return False
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.6)
        try:
            conn.request("GET", "/api/instance")
            response = conn.getresponse()
            if response.status != 200 or json.loads(response.read(1024)) != {"id": expected}:
                return False
        finally:
            conn.close()
    except (OSError, ValueError, http.client.HTTPException):
        return False
    if saved.get("demo") is not demo:
        raise WorkspaceBusy("此项目的演示模式和真实模式不能同时运行。请先关闭原来的服务窗口，再选择这个项目。")
    if chat_id is not None:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        try:
            conn.request("GET", "/api/chats")
            response = conn.getresponse()
            if response.status != 200:
                raise WorkspaceBusy("读取已有群聊的对话列表失败。")
            active = json.loads(response.read())["active"]
            if active != chat_id:
                conn.request("POST", "/api/chats/select", json.dumps({"id": chat_id}).encode(),
                             {"Content-Type": "application/json", "X-GroupChat-Chat": active})
                response = conn.getresponse()
                result = json.loads(response.read())
                if response.status != 200 or result.get("active") != chat_id:
                    raise WorkspaceBusy(result.get("error") or "无法切换到这个项目。")
        except (OSError, ValueError, KeyError, http.client.HTTPException) as exc:
            raise WorkspaceBusy(f"无法连接该项目的群聊：{exc}") from None
        finally:
            conn.close()
    webbrowser.open(f"http://127.0.0.1:{port}")
    return True


class WorkspaceBusy(SystemExit):
    pass


@contextmanager
def workspace_lock(data: Path):
    """持锁期间只有一个调度器可以恢复并更新这一块任务板。"""
    data.mkdir(parents=True, exist_ok=True)
    with (data / "scheduler.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise WorkspaceBusy("这个项目已有群聊在运行。请使用原来的群聊网页，或先关闭它的服务窗口。") from exc
        yield


async def main() -> None:
    ap = argparse.ArgumentParser(description="AI 工作群：Claude 决策，Codex 执行")
    ap.add_argument("goal", nargs="?", help="项目目标（也可以启动后在网页里输入）")
    selection = ap.add_mutually_exclusive_group()
    selection.add_argument("--workspace", "-w", help="指定项目文件夹。省略时自动使用文档里的 Codex/群聊项目")
    selection.add_argument("--pick-workspace", action="store_true", help="打开项目文件夹选择框")
    ap.add_argument("--open-in", choices=("codex", "claude"), help="在独立桌面应用中打开同一项目")
    ap.add_argument("--config", "-c", default=str(ROOT / "config.json"))
    ap.add_argument("--demo", action="store_true", help="演示模式：假成员，不调用任何模型")
    ap.add_argument("--port", type=int)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    args.auto_workspace = not (args.demo or args.workspace or args.pick_workspace)
    if args.pick_workspace:
        choice = pick_workspace()
        if choice is None:
            return
        args.workspace = str(choice)

    if args.open_in:
        if args.demo or args.goal:
            ap.error("--open-in 用于打开独立应用，请进入应用后再输入任务。")
        requested = Path(args.workspace or default_workspace())
        try:
            owner = managed_project_owner(requested)
            ws = requested.resolve()
            if not owner:
                ws.mkdir(parents=True, exist_ok=True)
            open_in_app(args.open_in, ws if owner else selected_workspace(ws))
        except (ChatError, OSError, ImportError) as exc:
            raise SystemExit(str(exc)) from None
        return

    if args.demo:
        cfg = DEMO_CONFIG
        requested = Path(args.workspace or ROOT / "demo_workspace")
    else:
        cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
        requested = default_workspace() if args.auto_workspace else Path(args.workspace)
    try:
        owner = managed_project_owner(requested)
    except ChatError as exc:
        raise SystemExit(str(exc)) from None
    ws, args.chat_id = owner if owner else (requested.resolve(), None)
    ws.mkdir(parents=True, exist_ok=True)

    data = ws / ".groupchat"
    git = Git(ws, enabled=cfg.get("git_checkpoints", True))
    try:
        if git.enabled:
            prepare_git()
        await git.validate_workspace()
        with workspace_lock(data):
            await serve(args, cfg, ws, data, git)
    except WorkspaceBusy:
        if (args.pick_workspace or args.auto_workspace or args.chat_id) and not args.goal and not args.no_browser:
            for _ in range(8):
                if open_existing_chat(data, args.demo, args.chat_id):
                    return
                await asyncio.sleep(0.25)
        raise
    except (WorkspaceError, ChatError) as exc:
        raise SystemExit(str(exc)) from None


async def serve(args, cfg: dict, ws: Path, data: Path, git: Git) -> None:
    chats = ChatManager(cfg, ws, git)
    try:
        await serve_chats(args, cfg, ws, data, chats)
    finally:
        await chats.close()


async def serve_chats(args, cfg, ws, data, chats):
    web_cfg = cfg.get("web", {})
    host, port = web_cfg.get("host", "127.0.0.1"), args.port or web_cfg.get("port", 8765)
    if (args.pick_workspace or args.auto_workspace) and args.port is None:
        port = 0   # Let the OS assign a free port to the desktop session.
    web = WebServer(chats.orch, host, port, chats=chats)
    try:
        server = await web.start()
    except OSError:
        raise SystemExit(f"端口 {port} 被占用（可能已经开着一个工作群）。换个端口：--port {port + 1}")
    port = server.sockets[0].getsockname()[1]
    url = f"http://{host}:{port}"
    async with server:
        state_file = data / "instance.json"
        with tempfile.NamedTemporaryFile(dir=data, delete=False, mode="w", encoding="utf-8") as staged:
            json.dump({"port": port, "id": web.instance_id, "workspace": str(ws), "demo": args.demo}, staged)
        os.replace(staged.name, state_file)
        try:
            async with chats.lock:
                if getattr(args, "chat_id", None):
                    await chats.select(args.chat_id)
                if args.goal:
                    await chats.name_first_task(args.goal)
                    chats.orch.human_say(args.goal)
                elif args.demo and chats.active_id == "default" and not chats.orch.board.goal:
                    chats.orch.human_say("（演示）写一个数据处理脚本，并配一份说明文档。")
                print(f"AI 工作群已启动：{url}\n项目文件夹：{chats.orch.ws}\n使用期间请保留此窗口，按 Ctrl+C 退出。")
                await chats.start()
            if not args.no_browser:
                webbrowser.open(url)
            await chats.worker_exited.wait()
            if chats.worker is not None:
                chats.worker.result()
        finally:
            server.close()
            web.close_clients()
            state_file.unlink(missing_ok=True)


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())  # 子进程需要 Proactor
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n已退出。聊天记录和任务板保存在项目的 .groupchat 文件夹里，下次启动会接着显示。")
