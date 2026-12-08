"""Stable project directories for chats created after the workspace split."""
from __future__ import annotations

import os
import re
import sqlite3
import unicodedata
from contextlib import closing
from datetime import date
from pathlib import Path


PROJECTS = "对话项目"
_NUMBER = r"[0-9]{4}-[0-9]{2}-[0-9]{2}_对话-[0-9]+-[0-9a-f]{8}(?:-[0-9]+)?"
_DRAFT = re.compile(_NUMBER + r"\Z")
_NAME = re.compile(r"(?:[\w ().（）+，、-]{1,36} · )?" + _NUMBER + r"\Z")


def task_label(text: str, files=()) -> str:
    line = next((s.strip() for s in text.splitlines() if s.strip()), "")
    line = unicodedata.normalize("NFKC", line)
    title = re.match(r"^[#\s]*(?:任务名(?:称)?|项目名(?:称)?|任务标题|标题|任务|项目)\s*:\s*(.+)", line)
    if title:
        line = title[1]
    else:
        line = re.sub(r"^(?:请|麻烦)?\s*(?:让\s*)?(?:Claude\s*(?:给\s*Codex\s*派单|派单给\s*Codex|派\s*Codex)|Codex)"
                      r"\s*[,，:：]?\s*(?=帮我|协助我|整理|编写|创建|分析|制作|生成|修改|检查|完成|处理|写)",
                      "", line, flags=re.I)
        line = re.sub(r"^(?:(?:请你?|麻烦你?)?(?:帮我|协助我)|请你|麻烦你?)\s*", "", line)
        line = re.split(r"[。！？!?\n]", line, maxsplit=1)[0]
    label = _clean_title(line)
    if not label and files:
        label = _clean_title(Path(files[0]["name"]).stem)
    if re.match(r"^(CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])\s*\.", label, re.I):
        label = ("任务-" + label)[:36].rstrip(" .")
    return label or "任务"


def _clean_title(value):
    value = re.sub(r"[^\w ().（）+，、-]+", " ", value)
    return " ".join(value.split())[:36].strip(" ._-")


class ChatError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def project_path(root: Path, name: str | None) -> Path:
    if name is None:
        return root
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ChatError(409, "对话目录记录无效。")
    return root / PROJECTS / name


def _check_identity(path: Path, chat_id: str) -> None:
    marker = path / ".groupchat" / "project-id"
    try:
        valid = marker.resolve() == marker and marker.is_file() and marker.read_text(encoding="ascii") == chat_id
    except (OSError, RuntimeError, UnicodeError):
        valid = False
    if not valid:
        raise ChatError(409, f"找不到原项目文件夹或其标识已改变，请恢复到原位置：{path}")


def _pending_name(db, chat_id):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_renames'").fetchone():
        row = db.execute("SELECT name FROM project_renames WHERE id=?", (chat_id,)).fetchone()
        if row:
            return row[0]
    return None


def stored_workspace(root: Path, db, chat_id: str, name: str | None) -> Path:
    path = project_path(root, name)
    if name is not None:
        try:
            _check_identity(path, chat_id)
        except ChatError:
            pending = _pending_name(db, chat_id)
            if not pending:
                raise
            path = project_path(root, pending)
            _check_identity(path, chat_id)
    return path


def reserve_task_name(root, db, chat_id, old, label, tracked):
    _check_identity(old, chat_id)
    base = f"{label} · {old.name}"
    name = base
    suffix = 1
    while True:
        target = project_path(root, name)
        reserved = db.execute("SELECT 1 FROM project_dirs WHERE name=? COLLATE NOCASE", (name,)).fetchone()
        if not os.path.lexists(target) and not reserved and os.path.normcase(name) not in tracked:
            with db:
                db.execute("INSERT OR REPLACE INTO project_renames(id,name) VALUES (?,?)", (chat_id, name))
            return target
        suffix += 1
        name = f"{base}-{suffix}"


def managed_project_owner(workspace: Path) -> tuple[Path, str] | None:
    """Resolve an explicitly opened child back to its catalogue, including while offline."""
    path = Path(os.path.abspath(workspace))
    if path.parent.name != PROJECTS or not _NAME.fullmatch(os.path.normcase(path.name)):
        path = workspace.resolve()
    if path.parent.name != PROJECTS or not _NAME.fullmatch(os.path.normcase(path.name)):
        return None
    hub = path.parent.parent.resolve()
    catalog = hub / ".groupchat" / "chats.sqlite3"
    if not catalog.exists():
        return None
    try:
        with closing(sqlite3.connect(catalog.as_uri() + "?mode=ro", uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_dirs'").fetchone():
                return None
            if os.name == "nt":
                row = db.execute("SELECT id,name FROM project_dirs WHERE name=? COLLATE NOCASE", (path.name,)).fetchone()
            else:
                row = db.execute("SELECT id,name FROM project_dirs WHERE name=?", (path.name,)).fetchone()
            if row is None and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_renames'").fetchone():
                collation = " COLLATE NOCASE" if os.name == "nt" else ""
                row = db.execute("SELECT id,name FROM project_renames WHERE name=?" + collation, (path.name,)).fetchone()
    except sqlite3.Error as exc:
        raise ChatError(500, f"无法读取所属群聊项目：{exc}") from exc
    if row is None:
        return None
    _check_identity(project_path(hub, row[1]), row[0])
    return hub, row[0]


def selected_workspace(workspace: Path) -> Path:
    """Find the desktop launch target without starting agents or creating a database."""
    root = workspace.resolve()
    catalog = root / ".groupchat" / "chats.sqlite3"
    if not catalog.exists():
        return root
    try:
        with closing(sqlite3.connect(catalog.as_uri() + "?mode=ro", uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_dirs'").fetchone():
                return root
            row = db.execute("""SELECT c.id,p.name FROM selection s JOIN chats c ON c.id=s.chat_id
                                LEFT JOIN project_dirs p ON p.id=c.id WHERE s.singleton=1""").fetchone()
            if row is None:
                raise ChatError(409, "对话列表缺少当前项目。")
            return stored_workspace(root, db, *row)
    except (sqlite3.Error, OSError, UnicodeError) as exc:
        raise ChatError(500, f"无法读取当前项目文件夹：{exc}") from exc


def ensure_project_dir(root: Path, db: sqlite3.Connection, chat_id: str, tracked: set[str]) -> Path:
    container = root / PROJECTS
    if container.resolve() != container or (container / ".git").exists():
        raise ChatError(409, f"项目存放目录包含重定向或已有独立 Git 仓库：{container}")
    container.mkdir(exist_ok=True)
    row = db.execute("SELECT name,ready FROM project_dirs WHERE id=?", (chat_id,)).fetchone()
    if row and row[1]:
        path = project_path(root, row[0])
        _check_identity(path, chat_id)
        return path

    seq, = db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM chats").fetchone()
    base = f"{date.today().isoformat()}_对话-{seq:03d}-{chat_id[:8]}"
    name = row[0] if row else base
    suffix = 1
    while True:
        path = project_path(root, name)
        if row and name == row[0] and path.exists():
            try:
                _check_identity(path, chat_id)
                break   # Process stopped after writing the marker, before recording ready.
            except (ChatError, OSError, UnicodeError):
                pass
        reserved = db.execute("SELECT 1 FROM project_dirs WHERE name=? AND id<>?", (name, chat_id)).fetchone()
        if os.path.normcase(name) not in tracked and not reserved and not path.exists() and not path.is_symlink():
            with db:
                db.execute("""INSERT INTO project_dirs(id,name,ready) VALUES (?,?,0)
                              ON CONFLICT(id) DO UPDATE SET name=excluded.name,ready=0""", (chat_id, name))
            try:
                path.mkdir()
            except FileExistsError:
                pass
            else:
                meta = path / ".groupchat"
                meta.mkdir()
                with (meta / "project-id").open("x", encoding="ascii") as out:
                    out.write(chat_id)
                break
        suffix += 1
        name = f"{base}-{suffix}"
    with db:
        db.execute("UPDATE project_dirs SET ready=1 WHERE id=?", (chat_id,))
    return path
