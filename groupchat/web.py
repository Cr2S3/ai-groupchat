"""群聊网页：asyncio HTTP 服务和 SSE 实时推送。

GET  /               群聊页面
GET  /api/events     实时事件流（先补发历史消息）
POST /api/say        JSON 发言或带附件的 multipart/form-data
POST /api/pause | /api/resume | /api/stop
"""
from __future__ import annotations

import asyncio
import errno
import json
import sqlite3
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from typing import TYPE_CHECKING
from .chats import ChatError, selected_workspace
from .desktop import launch_project
from .model_settings import ModelSettings
from .uploads import MAX_FILES, MULTIPART_OVERHEAD, UploadError, stage_upload

if TYPE_CHECKING:
    from .orchestrator import Orchestrator

STATIC = Path(__file__).parent / "static"


class WebServer:
    def __init__(self, orch: "Orchestrator", host: str, port: int, chats=None):
        self._orch = orch
        self.chats = chats
        self.host = host
        self.port = port
        self.instance_id = uuid.uuid4().hex
        self._models = None if chats else ModelSettings(orch)
        self.max_upload_bytes = int(float(orch.cfg.get("web", {}).get("max_upload_mb", 256)) * 1024 * 1024)
        if self.max_upload_bytes <= 0:
            raise ValueError("web.max_upload_mb 必须大于零。")
        self.mutation_lock = chats.lock if chats else asyncio.Lock()
        self.closing = False
        self.clients: set[asyncio.StreamWriter] = set()

    @property
    def orch(self):
        return self.chats.orch if self.chats else self._orch

    @property
    def models(self):
        return self.chats.models if self.chats else self._models

    @property
    def active_id(self):
        return self.chats.active_id if self.chats else "default"

    def _check_chat(self, expected: str) -> None:
        if self.closing:
            raise ChatError(503, "群聊正在关闭，请重新打开后再操作。")
        if expected != self.active_id:
            raise ChatError(409, "当前对话已切换，请先切回原对话再发送。")

    async def start(self) -> asyncio.base_events.Server:
        return await asyncio.start_server(self._handle, self.host, self.port)

    def close_clients(self):
        self.closing = True
        for writer in self.clients:
            writer.close()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.clients.add(writer)
        try:
            if self.closing:
                return
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
            lines = head.decode("latin-1").split("\r\n")
            method, path, _ = lines[0].split(" ", 2)
            headers = {k.lower(): v.strip() for k, v in (l.split(":", 1) for l in lines[1:] if ":" in l)}
            url = urlsplit(path)
            path = url.path
            expected = headers.get("x-groupchat-chat", "default")
            length = int(headers.get("content-length", "0"))
            if length < 0 or "transfer-encoding" in headers:
                await self._json(writer, {"error": "请求需要明确的内容长度。"}, 400)
                return
            if method == "POST":
                origin = headers.get("origin")
                if (origin and origin != "http://" + headers.get("host", "")) or headers.get("sec-fetch-site") == "cross-site":
                    await self._json(writer, {"error": "请在当前群聊网页中发送消息。"}, 403)
                    return
            if method == "POST" and path == "/api/say":
                self._check_chat(expected)
                content_type = headers.get("content-type", "")
                media_type = content_type.partition(";")[0].strip().lower()
                if media_type == "multipart/form-data":
                    if "content-length" not in headers:
                        await self._json(writer, {"error": "上传需要提供内容长度。"}, 411)
                    elif length > self.max_upload_bytes + MULTIPART_OVERHEAD:
                        await self._json(writer, {"error": "附件超过本群聊的大小上限。"}, 413)
                    else:
                        try:
                            await self._say_with_files(reader, writer, content_type, length, expected)
                        except ConnectionError:
                            raise
                        except OSError as exc:
                            if exc.errno == errno.ENOSPC:
                                await self._json(writer, {"error": "项目所在磁盘空间不足，请腾出空间后重试。"}, 507)
                            else:
                                await self._json(writer, {"error": "附件写入失败，请检查项目文件夹的写入权限后重试。"}, 500)
                    return
                if media_type not in ("", "application/json"):
                    await self._json(writer, {"error": "消息需要 JSON 或表单附件。"}, 415)
                    return
            if length > 1024 * 1024:
                await self._json(writer, {"error": "消息过大，请以附件发送。"}, 413)
                return
            body = await reader.readexactly(length) if length else b""

            if method == "GET" and path in ("/", "/index.html"):
                await self._send(writer, 200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
            elif method == "GET" and path == "/favicon.ico":
                icon = STATIC.parents[1] / "assets" / "groupchat-bubbles.ico"
                await self._send(writer, 200, icon.read_bytes(), "image/x-icon")
            elif method == "GET" and path == "/api/instance":
                await self._json(writer, {"id": self.instance_id})
            elif method == "GET" and path == "/api/upload-limits":
                await self._json(writer, {"max_bytes": self.max_upload_bytes, "max_files": MAX_FILES})
            elif method == "GET" and path == "/api/chats":
                async with self.mutation_lock:
                    if self.closing:
                        return
                    listing = self.chats.listing() if self.chats else {
                        "active": "default", "chats": [{"id": "default", "title": "当前对话", "workspace": str(self.orch.ws)}]}
                await self._json(writer, listing)
            elif method == "GET" and path == "/api/models":
                async with self.mutation_lock:
                    if self.closing:
                        return
                    settings = await self.models.describe()
                await self._json(writer, settings)
            elif method == "GET" and path == "/api/events":
                chat_id = parse_qs(url.query, keep_blank_values=True).get("chat", ["default"])[0]
                await self._sse(writer, chat_id)
            elif method == "POST" and path in ("/api/say", "/api/pause", "/api/resume", "/api/stop",
                                               "/api/chats", "/api/chats/select", "/api/models", "/api/project/open"):
                if path in ("/api/chats", "/api/chats/select", "/api/models", "/api/project/open") and (
                    headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json"
                ):
                    raise ChatError(415, "请在群聊网页中操作。")
                payload = json.loads(body or b"{}")
                if not isinstance(payload, dict):
                    raise ValueError("消息格式无效")
                async with self.mutation_lock:
                    if self.closing:
                        return
                    result = await self._mutate(path, payload, expected)
                await self._json(writer, result)
            else:
                await self._send(writer, 404, b"not found", "text/plain")
        except ChatError as exc:
            if not writer.is_closing():
                await self._json(writer, {"error": str(exc), "active": self.active_id}, exc.status)
        except UploadError as exc:
            if not writer.is_closing():
                await self._json(writer, {"error": str(exc)}, exc.status)
        except sqlite3.Error:
            if not writer.is_closing():
                await self._json(writer, {"error": "无法更新群聊记录，请检查项目磁盘后重试。"}, 500)
        except ValueError:
            await self._json(writer, {"error": "请求格式无效。"}, 400)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            self.clients.discard(writer)
            try:
                writer.close()
            except Exception:
                pass

    async def _mutate(self, path: str, payload: dict, expected: str) -> dict:
        if (path == "/api/chats" and self.chats and self.active_id != "default"
                and payload.get("request_id") == self.active_id):
            return self.chats.listing()
        self._check_chat(expected)
        if path == "/api/project/open":
            target = payload.get("target")
            if set(payload) != {"target"} or target not in ("folder", "claude", "codex"):
                raise ChatError(400, "请选择当前项目的文件夹、Claude 或 Codex。")
            try:
                workspace = selected_workspace(self.chats.ws) if self.chats else self.orch.ws
                if workspace != self.orch.ws:
                    raise ChatError(409, "项目位置已变化，请重新打开该对话。")
                await asyncio.to_thread(launch_project, target, workspace)
            except (OSError, ImportError) as exc:
                raise ChatError(500, f"无法打开当前项目：{exc}") from exc
            return {"ok": True}
        if path in ("/api/chats", "/api/chats/select"):
            if not self.chats:
                raise ChatError(503, "请通过项目启动器打开群聊。")
            prior_id, prior_bus = self.active_id, self.orch.bus
            if path == "/api/chats":
                result = await self.chats.create(payload.get("request_id"))
            else:
                result = await self.chats.select(payload.get("id"))
            if self.active_id != prior_id:
                prior_bus.emit({"op": "chat_changed", "active": self.active_id})
            return result
        if path == "/api/models":
            if "efforts" in payload and not isinstance(payload["efforts"], dict):
                raise ChatError(400, "思考强度的格式无效。")
            try:
                await self.models.save(payload.get("models"), payload.get("efforts"))
            except ValueError as exc:
                raise ChatError(400, str(exc)) from exc
            except OSError as exc:
                raise ChatError(500, "项目设置写入失败，请检查文件夹写入权限。") from exc
        elif path == "/api/say":
            if not isinstance(payload.get("text", ""), str):
                raise ValueError("消息格式无效")
            text = payload.get("text", "").strip()
            if text:
                if self.chats:
                    await self.chats.name_first_task(text)
                self.orch.human_say(text)
        elif path == "/api/pause":
            self.orch.pause()
        elif path == "/api/resume":
            self.orch.resume()
        elif path == "/api/stop":
            await self.orch.stop()
        return {"ok": True}

    async def _say_with_files(self, reader, writer, content_type: str, length: int, expected: str) -> None:
        # A simultaneous first message may rename the child while bytes arrive.
        staging_workspace = self.chats.ws if self.chats else self.orch.ws
        staged = await stage_upload(reader, content_type, length, staging_workspace, self.max_upload_bytes)
        try:
            async with self.mutation_lock:
                self._check_chat(expected)
                prior = self.orch.bus.attachment_message(staged.request_id)
                if prior is None:
                    await asyncio.to_thread(staged.commit, self.orch.ws)
                    if self.chats:
                        await self.chats.name_first_task(staged.text, staged.files)
                    self.orch.human_say(staged.text, attachments=staged.files, upload_id=staged.request_id)
                elif prior != (staged.text, staged.files):
                    raise UploadError("同一发送编号已经用于另一条消息。", 409)
        except sqlite3.Error as exc:
            if getattr(exc, "sqlite_errorcode", None) == getattr(sqlite3, "SQLITE_FULL", 13):
                raise UploadError("项目所在磁盘空间不足，请腾出空间后重试。", 507) from exc
            raise UploadError("聊天记录写入失败，附件消息尚未确认，请重试。", 500) from exc
        finally:
            staged.close()
        await self._json(writer, {"ok": True})

    async def _sse(self, writer: asyncio.StreamWriter, expected: str) -> None:
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream; charset=utf-8\r\n"
                     b"Cache-Control: no-cache\r\nConnection: keep-alive\r\n\r\n")
        async with self.mutation_lock:
            if self.closing or writer.is_closing():
                return
            if expected != self.active_id:
                writer.write(_event({"op": "chat_changed", "active": self.active_id}))
                await writer.drain()
                return
            orch = self.orch
            bus = orch.bus
            q = bus.subscribe()
            writer.write(_event({"op": "board", "board": orch.board.to_public(), "state": orch.state()}))
        try:
            cursor = 0
            while True:
                async with self.mutation_lock:
                    if self.closing or writer.is_closing():
                        return
                    if self.orch is not orch:
                        writer.write(_event({"op": "chat_changed", "active": self.active_id}))
                        await writer.drain()
                        return
                    page = bus.history(cursor, 500)
                if not page:
                    break
                for msg in page:
                    writer.write(_event(msg))
                cursor = page[-1]["id"]
                await writer.drain()
            writer.write(_event({"op": "history_done"}))
            await writer.drain()
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), 15)
                    if ev["op"] == "reconnect":
                        break
                    writer.write(_event(ev))
                    if ev["op"] == "chat_changed":
                        await writer.drain()
                        break
                except asyncio.TimeoutError:
                    writer.write(b": ping\n\n")
                await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            bus.unsubscribe(q)
            try:
                writer.close()
            except Exception:
                pass

    @staticmethod
    async def _send(writer, code: int, data: bytes, ctype: str) -> None:
        reason = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found",
                  408: "Request Timeout", 409: "Conflict", 411: "Length Required", 413: "Content Too Large",
                  415: "Unsupported Media Type", 500: "Internal Server Error", 503: "Service Unavailable",
                  507: "Insufficient Storage"}.get(code, "Error")
        writer.write(f"HTTP/1.1 {code} {reason}\r\nContent-Type: {ctype}\r\n"
                     f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data)
        await writer.drain()

    async def _json(self, writer, obj, code=200) -> None:
        await self._send(writer, code, json.dumps(obj).encode(), "application/json")


def _event(ev: dict) -> bytes:
    return b"data: " + json.dumps(ev, ensure_ascii=False).encode("utf-8") + b"\n\n"
