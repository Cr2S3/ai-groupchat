"""Receive browser-selected files as opaque bytes in the shared project."""
from __future__ import annotations

import asyncio
import hashlib
import ntpath
import os
import re
import shutil
import stat
import tempfile
import uuid
from email.message import Message
from pathlib import Path, PureWindowsPath


MULTIPART_OVERHEAD = 1024 * 1024
MAX_FILES = 64
CHUNK = 128 * 1024
STORAGE = Path(".groupchat", "attachments")


class UploadError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _mode(path: Path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise UploadError("附件目录或文件包含链接，无法使用。", 409)
    return info.st_mode


def _directory(path: Path, create: bool = False):
    if create:
        try:
            path.mkdir()
        except FileExistsError:
            pass
    if not stat.S_ISDIR(_mode(path)):
        raise UploadError("附件存储位置已被其他文件占用。", 409)


def _filename(value: str) -> str:
    # Preserve valid names exactly. Paths, Windows device names and control
    # characters cannot be represented faithfully in this shared directory.
    if not isinstance(value, str) or not value:
        raise UploadError("附件缺少有效文件名。")
    length = len(value.encode("utf-16-le")) // 2 if os.name == "nt" else len(os.fsencode(value))
    reserved = ntpath.isreserved(value) if hasattr(ntpath, "isreserved") else PureWindowsPath(value).is_reserved()
    if (value.endswith((" ", ".")) or length > 255
            or re.search(r'[<>:"/\\|?*\x00-\x1f\x7f]', value)
            or reserved):
        raise UploadError("附件文件名不适合此工作区，请重命名后重试。")
    return value


class StagedUpload:
    def __init__(self, workspace: Path):
        self.workspace = workspace.resolve(strict=True)
        self.root = self.workspace / STORAGE
        for directory in (self.root.parent, self.root):
            _directory(directory, create=True)
        self.temp = Path(tempfile.mkdtemp(prefix=".incoming-", dir=self.root))
        self.files: list[dict] = []
        self.text = ""
        self.request_id = ""

    def _check_root(self):
        _directory(self.root.parent)
        _directory(self.root)

    def close(self):
        self._check_root()
        if self.temp.exists():
            _directory(self.temp)
            shutil.rmtree(self.temp)

    def _verify_files(self, root: Path, verify_digest: bool):
        conflict = UploadError("同一发送编号的附件已变化，请重新选择文件再发送。", 409)
        if {p.name for p in root.iterdir()} != {str(i) for i in range(1, len(self.files) + 1)}:
            raise conflict
        for index, item in enumerate(self.files, 1):
            directory = root / str(index)
            _directory(directory)
            if {p.name for p in directory.iterdir()} != {item["name"]}:
                raise conflict
            path = directory / item["name"]
            if not stat.S_ISREG(_mode(path)) or path.stat().st_size != item["size"]:
                raise conflict
            if verify_digest:
                digest = hashlib.sha256()
                with path.open("rb") as f:
                    for chunk in iter(lambda: f.read(CHUNK), b""):
                        digest.update(chunk)
                if digest.hexdigest() != item["sha256"]:
                    raise conflict

    def commit(self, workspace: Path | None = None):
        self._check_root()
        destination = self.root
        if workspace is not None and workspace != self.workspace:
            if workspace.resolve(strict=True) != workspace:
                raise UploadError("当前项目目录已被重定向。", 409)
            destination = workspace / STORAGE
            for directory in (destination.parent, destination):
                _directory(directory, create=True)
        target = destination / self.request_id
        try:
            _directory(target)
        except FileNotFoundError:
            _directory(self.temp)
            self._verify_files(self.temp, verify_digest=False)
            try:
                self.temp.rename(target)
                return
            except OSError:
                # A concurrent delivery of this same request may have won.
                if not target.exists():
                    raise
            _directory(target)
        self._verify_files(target, verify_digest=True)


class _Parts:
    def __init__(self, upload: StagedUpload, limit: int):
        self.upload = upload
        self.limit = limit
        self.total = 0
        self.fields: set[str] = set()
        self.file = None
        self.finished = False

    def on_part_begin(self):
        self.headers = {}
        self.key = bytearray()
        self.value = bytearray()
        self.data = bytearray()

    def on_header_field(self, buf, start, end):
        self.key.extend(buf[start:end])

    def on_header_value(self, buf, start, end):
        self.value.extend(buf[start:end])

    def on_header_end(self):
        key = bytes(self.key).lower()
        if key in self.headers:
            raise UploadError("附件表单头部重复。")
        self.headers[key] = bytes(self.value)
        self.key.clear()
        self.value.clear()

    def on_headers_finished(self):
        disposition = Message()
        disposition["Content-Disposition"] = self.headers.get(b"content-disposition", b"").decode("utf-8")
        if disposition.get_content_disposition() != "form-data":
            raise UploadError("附件表单缺少字段描述。")
        self.field = disposition.get_param("name", header="content-disposition")
        if self.field == "files":
            if len(self.upload.files) >= MAX_FILES:
                raise UploadError(f"一次最多发送 {MAX_FILES} 个文件。", 413)
            name = _filename(disposition.get_param("filename", header="content-disposition"))
            directory = self.upload.temp / str(len(self.upload.files) + 1)
            self.upload._check_root()
            _directory(self.upload.temp)
            directory.mkdir()
            self.file = (directory / name).open("xb")
            self.digest = hashlib.sha256()
            self.upload.files.append({"name": name, "size": 0})
        elif self.field in ("text", "request_id") and self.field not in self.fields and disposition.get_filename() is None:
            self.fields.add(self.field)
        else:
            raise UploadError("附件表单包含未知或重复的字段。")

    def on_part_data(self, buf, start, end):
        size = end - start
        if self.file is None:
            limit = 65536 if self.field == "text" else 36
            if len(self.data) + size > limit:
                raise UploadError("附件消息的文字或发送编号过长。", 413)
            self.data.extend(buf[start:end])
            return
        self.total += size
        if self.total > self.limit:
            raise UploadError("附件总大小超过当前项目的上传上限。", 413)
        chunk = memoryview(buf)[start:end]
        self.file.write(chunk)
        self.digest.update(chunk)
        self.upload.files[-1]["size"] += size

    def on_part_end(self):
        if self.file is not None:
            self.file.close()
            self.file = None
            self.upload.files[-1]["sha256"] = self.digest.hexdigest()
        elif self.field == "request_id":
            candidate = self.data.decode("ascii")
            self.upload.request_id = str(uuid.UUID(candidate))
            if candidate.lower() != self.upload.request_id:
                raise UploadError("发送编号格式不正确。")
        else:
            self.upload.text = self.data.decode("utf-8").strip()

    def on_end(self):
        self.finished = True


async def stage_upload(reader, content_type: str, length: int, workspace: Path, max_bytes: int) -> StagedUpload:
    try:
        from python_multipart import MultipartParser
        from python_multipart.exceptions import MultipartParseError
        from python_multipart.multipart import parse_options_header
    except ImportError as exc:
        raise UploadError("文件上传依赖未安装。请通过 Start.cmd 启动或安装 requirements.txt。", 503) from exc
    if length <= 0:
        raise UploadError("上传请求缺少有效长度。")
    if length > max_bytes + MULTIPART_OVERHEAD:
        raise UploadError("附件总大小超过当前项目的上传上限。", 413)
    media, options = parse_options_header(content_type)
    boundary = options.get(b"boundary", b"")
    if media != b"multipart/form-data" or not re.fullmatch(rb"[ -~]{1,70}", boundary):
        raise UploadError("文件上传需要有效的 multipart/form-data 表单。")

    staged = StagedUpload(workspace)
    parts = _Parts(staged, max_bytes)
    try:
        callbacks = {name: getattr(parts, name) for name in (
            "on_part_begin", "on_header_field", "on_header_value", "on_header_end", "on_headers_finished",
            "on_part_data", "on_part_end", "on_end")}
        parser = MultipartParser(boundary, callbacks)
        remaining = length
        while remaining:
            buf = await asyncio.wait_for(reader.read(min(CHUNK, remaining)), timeout=30)
            if not buf:
                raise UploadError("附件上传中断，请重试。")
            parser.write(buf)
            remaining -= len(buf)
            if length - remaining - parts.total > MULTIPART_OVERHEAD:
                raise UploadError("上传表单的附加数据过大。", 413)
        parser.finalize()
        if not parts.finished or not staged.request_id or not staged.files:
            raise UploadError("附件表单不完整，请重新发送。")
        for i, item in enumerate(staged.files, 1):
            item["path"] = (STORAGE / staged.request_id / str(i) / item["name"]).as_posix()
        return staged
    except BaseException as exc:
        if parts.file is not None:
            parts.file.close()
        staged.close()
        if isinstance(exc, TimeoutError):
            raise UploadError("附件上传超时，请重试。", 408) from exc
        if isinstance(exc, (MultipartParseError, ValueError)) and not isinstance(exc, UploadError):
            raise UploadError("附件表单无法解析，请重新选择文件。") from exc
        raise
