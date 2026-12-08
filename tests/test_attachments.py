import asyncio
import base64
import copy
import errno
import hashlib
import http.client
import json
import socket
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from groupchat.web import WebServer
from run import Board, Bus, DEMO_CONFIG, Git, Orchestrator


def multipart(files, text="", request_id=None):
    boundary = "groupchat-" + uuid.uuid4().hex
    body = bytearray()

    def part(disposition, payload, mime=""):
        body.extend(f'--{boundary}\r\nContent-Disposition: form-data; {disposition}\r\n'.encode("utf-8"))
        if mime:
            body.extend(f"Content-Type: {mime}\r\n".encode("ascii"))
        body.extend(b"\r\n" + payload + b"\r\n")

    part('name="request_id"', (request_id or str(uuid.uuid4())).encode("ascii"))
    part('name="text"', text.encode("utf-8"))
    for name, payload in files:
        part(f'name="files"; filename="{name}"', payload, "application/octet-stream")
    body.extend(f"--{boundary}--\r\n".encode("ascii"))
    return bytes(body), f"multipart/form-data; boundary={boundary}"


class AttachmentHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ws = Path(self.temp.name).resolve() / "共享项目"
        self.data = self.ws / ".groupchat"
        self.cfg = copy.deepcopy(DEMO_CONFIG)
        self.cfg["web"]["max_upload_mb"] = 1
        await self.start_server()

    async def start_server(self):
        self.bus = Bus(self.data / "chat.db")
        self.orch = Orchestrator(self.cfg, self.ws, self.bus, Board(self.data / "board.json"), Git(self.ws))
        self.web = WebServer(self.orch, "127.0.0.1", 0)
        self.server = await self.web.start()
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop_server(self):
        self.server.close()
        await self.server.wait_closed()
        self.bus.db.close()

    async def asyncTearDown(self):
        await self.stop_server()

    async def test_workspace_shutdown_with_open_chat_and_partial_upload(self):
        events, client = await asyncio.open_connection("127.0.0.1", self.port)
        upload, sender = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            client.write(b"GET /api/events HTTP/1.1\r\nHost: localhost\r\n\r\n")
            await client.drain()
            await asyncio.wait_for(events.readuntil(b'history_done'), 2)
            data, mime = multipart([("partial.bin", b"x" * 4096)])
            sender.write(f"POST /api/say HTTP/1.1\r\nHost: localhost\r\nContent-Type: {mime}\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data[:-2000])
            await sender.drain()
            for _ in range(100):
                if list((self.data / "attachments").glob(".incoming-*")):
                    break
                await asyncio.sleep(.01)
            self.assertTrue(list((self.data / "attachments").glob(".incoming-*")))
            self.server.close()
            self.web.close_clients()
            await asyncio.wait_for(self.server.wait_closed(), 2)
            await asyncio.wait_for(asyncio.gather(events.read(), upload.read()), 2)
            self.assertEqual(self.bus.history(), [])
            self.assertFalse(list((self.data / "attachments").glob(".incoming-*")))
        finally:
            client.close()
            sender.close()

    async def request(self, method, path, body=b"", mime=None, origin=None, *, interrupt_after=None):
        def perform_request():
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=8)
            headers = {"Origin": origin or f"http://127.0.0.1:{self.port}"}
            if mime:
                headers["Content-Type"] = mime
            try:
                if interrupt_after is None:
                    connection.request(method, path, body=body, headers=headers)
                else:
                    headers["Content-Length"] = str(len(body))
                    connection.request(method, path, body=body[:interrupt_after], headers=headers)
                    connection.sock.shutdown(socket.SHUT_WR)
                response = connection.getresponse()
                return response.status, response.read()
            finally:
                connection.close()

        return await asyncio.to_thread(perform_request)

    async def upload(self, files, *, text="", request_id=None, origin=None):
        body, mime = multipart(files, text, request_id)
        return await self.request("POST", "/api/say", body, mime, origin)

    async def test_mixed_content_names_hashes_and_prompts(self):
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jPkAAAAAASUVORK5CYII=")
        files = [("说明.txt", "一行文字\n".encode()), ("图片.png", png),
                 ("数据包.custom", bytes(range(256))), ("说明.txt", b"second copy"),
                 ("no-extension", b"")]
        status, result = await self.upload(files, text="核对附件")
        self.assertEqual(status, 200, result)
        self.assertTrue(json.loads(result)["ok"])
        message, = self.bus.history()
        self.assertTrue(message["meta"]["human"])
        self.assertIn("核对附件", message["text"])
        attachments = message["meta"]["attachments"]
        self.assertEqual([item["name"] for item in attachments], [name for name, _ in files])
        self.assertEqual(len({item["path"] for item in attachments}), len(files))
        prompt, = self.orch.inbox
        for item, (_, contents) in zip(attachments, files):
            with self.subTest(file=item["name"], size=len(contents)):
                self.assertEqual(item["size"], len(contents))
                self.assertEqual(item["sha256"], hashlib.sha256(contents).hexdigest())
                self.assertFalse(Path(item["path"]).is_absolute())
                saved = (self.ws / item["path"]).resolve()
                self.assertTrue(saved.is_relative_to(self.data / "attachments"))
                self.assertEqual(saved.read_bytes(), contents)
                self.assertIn(item["path"], prompt)

    async def test_file_only_and_idempotent_concurrent_retry_then_restart(self):
        request_id = str(uuid.uuid4())
        files = [("data.bin", b"abc")]
        both = await asyncio.gather(*(self.upload(files, request_id=request_id) for _ in range(2)))
        self.assertEqual([status for status, _ in both], [200, 200], both)
        self.assertEqual(len(self.orch.inbox), 1)
        original, = self.bus.history()
        path = original["meta"]["attachments"][0]["path"]
        self.assertIn(path, self.orch.inbox[0])
        await self.stop_server()
        await self.start_server()
        status, result = await self.upload(files, request_id=request_id)
        self.assertEqual(status, 200, result)
        self.assertEqual(self.bus.history(), [original])
        self.assertEqual(self.orch.inbox, [])
        for other_files, text in [([("data.bin", b"xyz")], ""), (files, "new instruction")]:
            status, result = await self.upload(other_files, text=text, request_id=request_id)
            self.assertTrue(400 <= status < 500, (status, result))
        self.assertEqual((self.ws / path).read_bytes(), b"abc")
        self.assertEqual(self.bus.history(), [original])

    async def test_rejects_wrong_origin_unsupported_type_and_incomplete_form(self):
        files = [("test.txt", b"should not be published")]
        status, result = await self.upload(files, origin="https://other.invalid")
        self.assertEqual(status, 403, result)
        status, result = await self.request("POST", "/api/say", b"data", "text/plain")
        self.assertTrue(400 <= status < 500, (status, result))
        body, mime = multipart(files)
        incomplete = body[:body.rfind(b"\r\n--")]
        status, result = await self.request("POST", "/api/say", incomplete, mime)
        self.assertTrue(400 <= status < 500, (status, result))
        status, result = await self.request("POST", "/api/say", body, mime, interrupt_after=len(incomplete))
        self.assertTrue(400 <= status < 500, (status, result))
        self.assertEqual(self.bus.history(), [])
        self.assertEqual(self.orch.inbox, [])
        self.assertEqual(list((self.data / "attachments").glob("*")), [])

    async def test_limits_apply_to_total_file_bytes_and_exact_boundary(self):
        status, result = await self.request("GET", "/api/upload-limits")
        self.assertEqual(status, 200)
        limits = json.loads(result)
        cap = limits["max_bytes"]
        self.assertEqual(cap, 1024 * 1024)
        self.assertEqual(limits["max_files"], 64)
        status, result = await self.upload([("empty", b"")] * (limits["max_files"] + 1))
        self.assertEqual(status, 413, result)
        status, result = await self.upload([("one.bin", b"A" * cap), ("two.bin", b"B")])
        self.assertEqual(status, 413, result)
        self.assertEqual(self.bus.history(), [])
        self.assertEqual(list((self.data / "attachments").glob("*")), [])
        status, result = await self.upload([("fits.bin", b"B" * cap)])
        self.assertEqual(status, 200, result)

    async def test_windows_reserved_name_is_rejected_or_safely_renamed(self):
        status, result = await self.upload([("CON.txt", b"content")])
        if status == 200:
            message, = self.bus.history()
            item, = message["meta"]["attachments"]
            path = (self.ws / item["path"]).resolve()
            self.assertTrue(path.is_relative_to(self.data / "attachments"))
            self.assertNotEqual(path.name.split(".")[0].upper(), "CON")
            self.assertEqual(path.read_bytes(), b"content")
        else:
            self.assertTrue(400 <= status < 500, (status, result))
            self.assertEqual(self.bus.history(), [])

    async def test_storage_errors_have_a_response_and_leave_no_message(self):
        request_id = str(uuid.uuid4())
        files = [("retry.txt", b"same file, same request")]
        for error, expected in [(errno.ENOSPC, 507), (errno.EACCES, 500)]:
            with self.subTest(errno=error):
                with patch("groupchat.uploads.StagedUpload.commit", side_effect=OSError(error, "simulated")):
                    status, result = await self.upload(files, request_id=request_id)
                self.assertEqual(status, expected, result)
                self.assertTrue(json.loads(result)["error"])
                self.assertEqual(self.bus.history(), [])
                self.assertEqual(self.orch.inbox, [])
                self.assertEqual(list((self.data / "attachments").glob("*")), [])
        status, result = await self.upload(files, request_id=request_id)
        self.assertEqual(status, 200, result)
        self.assertEqual(len(self.bus.history()), 1)

    async def test_plain_json_still_sends_a_normal_message(self):
        status, result = await self.request("POST", "/api/say", json.dumps({"text": "hi"}).encode(), "application/json")
        self.assertEqual(status, 200, result)
        self.assertEqual(self.orch.inbox, ["hi"])
        message, = self.bus.history()
        self.assertEqual(message["text"], "hi")
