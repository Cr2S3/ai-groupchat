"""Open a project directory with its local file manager or desktop coding app."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def launch_project(target: str, workspace: Path) -> None:
    if not workspace.is_dir():
        raise FileNotFoundError(f"找不到项目文件夹：{workspace}")
    if target == "folder":
        if sys.platform == "win32":
            os.startfile(str(workspace), "explore")
            return
        command = ["open" if sys.platform == "darwin" else "xdg-open", str(workspace)]
    elif target == "codex":
        from .agents.codex_appserver import find_codex
        cli = find_codex()
        # A batch launcher would parse the path as command-shell input. Its
        # documented default (the working directory) selects the same project.
        command = [cli, "app"]
        if os.name != "nt" or Path(cli).suffix.lower() not in (".cmd", ".bat"):
            command.append(str(workspace))
    elif target == "claude":
        import claude_agent_sdk
        cli = Path(claude_agent_sdk.__file__).parent / "_bundled" / ("claude.exe" if os.name == "nt" else "claude")
        command = [str(cli), "--desktop"]
    else:
        raise ValueError("请选择文件夹、Claude 或 Codex。")

    process = subprocess.Popen(command, cwd=workspace, stdin=subprocess.DEVNULL,
                               creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    try:
        code = process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        return  # The desktop app or its launcher is still running.
    if code:
        raise OSError(f"打开失败（退出码 {code}），请检查对应的桌面应用是否已安装。")
