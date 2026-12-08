"""Git 检查点：每次执行后自动提交，出问题可以一键回滚；diff 也从这里取。"""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

class WorkspaceError(ValueError):
    """工作区选得不对（例如位于别的 Git 仓库内部）。启动时给一句提示后退出，不打印堆栈。"""


_IDENT = ["-c", "user.name=AI Groupchat", "-c", "user.email=groupchat@localhost"]


def prepare_git():
    """Find Git for a normal Windows terminal, updating only this process's PATH."""
    if os.name != "nt" or shutil.which("git"):
        return
    roots = [Path(os.environ[key]) / path for key, path in
             (("ProgramFiles", "Git"), ("LOCALAPPDATA", "Programs/Git")) if os.environ.get(key)]
    candidates = [root / "cmd/git.exe" for root in roots]
    if not any(path.is_file() for path in candidates):
        shell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        try:
            result = subprocess.run(
                [str(shell), "-NoProfile", "-NonInteractive", "-Command",
                 "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
                 "Get-AppxPackage -Name 'OpenAI.CodexPrimaryRuntime*' | "
                 "Sort-Object Version -Descending | Select-Object -ExpandProperty InstallLocation"],
                capture_output=True, encoding="utf-8", errors="replace", timeout=20)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WorkspaceError("找不到 Git，也无法查询 Codex 自带的 Git。请安装 Git for Windows 后重新打开 PowerShell。") from exc
        if result.returncode == 0:
            candidates.extend(Path(line.strip()) / "dependencies/native/git/cmd/git.exe"
                              for line in result.stdout.splitlines() if line.strip())
    git = next((path for path in candidates if path.is_file()), None)
    if git is None:
        raise WorkspaceError("当前 PowerShell 找不到 Git。请安装 Git for Windows 后重新打开 PowerShell。")
    os.environ["PATH"] = os.pathsep.join(filter(None, (os.environ.get("PATH"), str(git.parent))))


class Git:
    def __init__(self, workspace: Path, enabled: bool = True, *, managed_parent: Path | None = None):
        self.ws = workspace
        self.enabled = enabled
        self.managed_parent = managed_parent

    async def _run(self, *args: str, check: bool = True, env: dict | None = None) -> str:
        proc = await asyncio.create_subprocess_exec(
            "git", *args, cwd=str(self.ws), env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        if check and proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} 失败：{err.decode(errors='replace').strip()}")
        return out.decode("utf-8", errors="replace")

    async def validate_workspace(self) -> None:
        if self.enabled and not (self.ws / ".git").exists():
            parent_repo = (await self._run("rev-parse", "--show-toplevel", check=False)).strip()
            if parent_repo and Path(parent_repo).resolve() != self.managed_parent:
                raise WorkspaceError(f"这个文件夹在已有的 Git 仓库里面（仓库根目录：{parent_repo}）。"
                                     "请改用仓库根目录作为 --workspace，或者选择独立的项目文件夹。")

    async def tracked_children(self, container: str) -> set[str]:
        if not (self.ws / ".git").exists() or (not self.enabled and not shutil.which("git")):
            return set()
        files = await self._run("--literal-pathspecs", "ls-files", "-z", "--", container)
        return {os.path.normcase(path.split("/")[1]) for path in files.split("\0") if "/" in path}

    async def exclude_managed_project(self, relative: Path) -> None:
        if (self.ws / ".git").exists() and (self.enabled or shutil.which("git")):
            await self._add_exclude("/" + relative.as_posix() + "/")

    async def _add_exclude(self, pattern: str) -> None:
        exclude = Path((await self._run("rev-parse", "--path-format=absolute", "--git-path", "info/exclude")).strip())
        exclude.parent.mkdir(parents=True, exist_ok=True)
        data = exclude.read_bytes() if exclude.exists() else b""
        rule = pattern.encode("utf-8")
        if rule not in data.splitlines():
            with exclude.open("ab") as out:
                if data and not data.endswith(b"\n"):
                    out.write(b"\n")
                out.write(rule + b"\n")

    async def ensure_repo(self) -> None:
        if not self.enabled:
            return
        local_git = self.ws / ".git"
        if self.managed_parent and (local_git.resolve() != local_git or (local_git.exists() and not local_git.is_dir())):
            raise WorkspaceError(f"独立项目的 Git 目录已被重定向：{local_git}")
        created = not local_git.exists()
        if created:
            await self.validate_workspace()
            await self._run("init")
        # 不改动用户的 .gitignore，只在本地排除框架自己的数据目录
        await self._add_exclude(".groupchat/")
        if created:
            # 仅在框架新建的仓库里提交原始文件。
            # 这一步不会改动任何已有历史；之后工作区是干净的，每轮都能自动提交、随时回滚。
            await self._run("add", "-A")
            await self._run(*_IDENT, "commit", "--allow-empty", "-q", "-m", "[groupchat] 初始检查点（开工前的原始文件）")

    async def snapshot(self, ref: str) -> str:
        """用独立索引记录磁盘内容，包括未跟踪的项目文件；保留用户暂存区。"""
        if not self.enabled:
            return ""
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
            index = (await self._run("rev-parse", "--path-format=absolute", "--git-path", "index")).strip()
            if Path(index).is_file():
                shutil.copy2(index, env["GIT_INDEX_FILE"])
            await self._run("add", "-A", env=env)
            # Windows can retain identical size and timestamp across distinct edits.
            await self._run("add", "--renormalize", "--", ".", env=env)
            await self._run("rm", "-r", "--cached", "--ignore-unmatch", "--", ".groupchat", env=env)
            tree = (await self._run("write-tree", env=env)).strip()
        if ref:
            await self._run("update-ref", ref, tree)
        return tree

    async def is_clean(self, disk_tree: str | None = None) -> bool:
        if not self.enabled or (await self._run("status", "--porcelain", "--untracked-files=all")).strip():
            return False
        if not await self.head():
            return True
        if disk_tree is None:
            disk_tree = await self.snapshot("")
        return disk_tree == (await self._run("rev-parse", "HEAD^{tree}")).strip()

    async def head(self) -> str:
        if not self.enabled:
            return ""
        out = await self._run("rev-parse", "--verify", "HEAD", check=False)
        out = out.strip()
        return out if len(out) in (40, 64) else ""

    async def checkpoint(self, message: str) -> str | None:
        """把当前所有改动提交为一个检查点；没有改动则返回 None。"""
        if not self.enabled:
            return None
        await self._run("add", "-A")
        await self._run("add", "--renormalize", "--", ".")
        status = await self._run("status", "--porcelain")
        if not status.strip():
            return None
        await self._run(*_IDENT, "commit", "-q", "-m", message)
        return await self.head()

    async def diff(self, base: str, head: str = "HEAD", paths: list[str] | None = None) -> str:
        if not self.enabled or not base:
            return ""
        args = ["--literal-pathspecs", "diff", base, head]
        if paths:
            args += ["--", *paths]
        return await self._run(*args)

    async def diffstat(self, base: str, head: str = "HEAD") -> str:
        if not self.enabled or not base:
            return ""
        return (await self._run("diff", "--stat", base, head)).strip()
