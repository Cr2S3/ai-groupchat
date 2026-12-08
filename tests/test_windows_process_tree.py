"""Windows integration regression. Compile a disposable Win32 fake Codex using .NET Framework."""
import asyncio
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from groupchat.agents.codex_appserver import CodexAppServer
from run import Board, Bus, DEMO_CONFIG, Git, Orchestrator


FAKE_CODE = r"""
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Threading;
using System.Web.Script.Serialization;

class Fake {
    static void Main(string[] args) {
        Console.InputEncoding = new System.Text.UTF8Encoding(false);
        Console.OutputEncoding = new System.Text.UTF8Encoding(false);
        if (args.Length > 0 && args[0] == "leaf") {
            for (int i = 0; i < 800; ++i) {
                File.AppendAllText("heartbeat.txt", "*");
                Thread.Sleep(50);
            }
            return;
        }
        var child = new ProcessStartInfo(Process.GetCurrentProcess().MainModule.FileName, "leaf");
        child.UseShellExecute = false;
        child.CreateNoWindow = true;
        child.RedirectStandardOutput = child.RedirectStandardError = child.RedirectStandardInput = true;
        File.WriteAllText("leaf.pid", Process.Start(child).Id.ToString());
        var json = new JavaScriptSerializer();
        string line;
        while ((line = Console.ReadLine()) != null) {
            var obj = json.Deserialize<Dictionary<string, object>>(line);
            if (!obj.ContainsKey("id")) continue;
            var method = (string)obj["method"];
            File.AppendAllText("rpc-trace.txt", method + "\n");
            object result = new {};
            if (method == "thread/start" || method == "thread/resume")
                result = new { thread = new { id = "thread" } };
            if (method == "turn/start") result = new { turn = new { id = "turn" } };
            Console.WriteLine(json.Serialize(new { id=obj["id"], result=result }));
            if (method == "turn/start" && File.Exists("early-exit")) return;
            if (method == "turn/start" && File.Exists("allow-completion"))
                Console.WriteLine(json.Serialize(new {
                    method = "turn/completed", @params = new {
                        threadId = "thread", turn = new { id="turn", status="completed" } } }));
        }
    }
}
"""


@unittest.skipUnless(os.name == "nt", "Windows Job Object integration")
class WindowsProcessTreeTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(os.environ["WINDIR"]) / "Microsoft.NET"
        compiler = next((p for p in root.glob("Framework*/v4.0.30319/csc.exe") if p.is_file()), None)
        if compiler is None:
            raise unittest.SkipTest(".NET Framework csc.exe unavailable")
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        root = Path(temp.name)
        cls.exe = root / "fake cli.exe"
        source = root / "fake.cs"
        source.write_text(FAKE_CODE, encoding="utf-8")
        subprocess.run([str(compiler), "/nologo", "/r:System.Web.Extensions.dll",
                        "/out:" + str(cls.exe), str(source)], check=True, capture_output=True)

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws = self.ws = Path(tmp.name) / "test project"
        ws.mkdir()
        cmd = ws / "fake codex.cmd"
        cmd.write_text('@echo off\n"%FAKE_CODEX_IMAGE%" %*\n', encoding="ascii")
        var = "FAKE_CODEX_IMAGE"
        previous = os.environ.get(var)
        os.environ[var] = str(self.exe)
        if previous is None:
            self.addCleanup(os.environ.pop, var, None)
        else:
            self.addCleanup(os.environ.__setitem__, var, previous)
        bus = Bus(ws / ".groupchat/chat.db")
        self.addCleanup(bus.db.close)
        self.o = Orchestrator(DEMO_CONFIG, ws, bus, Board(ws/".groupchat/board.json"), Git(ws, enabled=False))
        self.ex = CodexAppServer("Codex", "", {"command":str(cmd)}, ws, bus)
        self.addAsyncCleanup(self.ex.stop)
        self.o.executors["Codex"] = self.ex
        await self.ex.start()
        k = self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        pid = int((ws/"leaf.pid").read_text())
        self.leaf = k.OpenProcess(0x100001, False, pid)
        self.assertTrue(self.leaf)
        self.addCleanup(self.close_leaf)
        self.o.dispatch("Codex", "test", "test", [], [], [], "first")

    def close_leaf(self):
        k = self.kernel
        if k.WaitForSingleObject(self.leaf, 0) == 258:
            k.TerminateProcess(self.leaf, 1)
            k.WaitForSingleObject(self.leaf, 3000)
        k.CloseHandle(self.leaf)

    async def assert_leaf_stopped(self):
        self.assertEqual(self.kernel.WaitForSingleObject(self.leaf, 0), 0)
        path = self.ws / "heartbeat.txt"
        before = path.read_bytes() if path.exists() else b""
        await asyncio.sleep(.2)
        self.assertEqual(before, path.read_bytes() if path.exists() else b"")

    async def test_normal_shutdown(self):
        await self.ex.stop()
        await self.assert_leaf_stopped()

    async def test_cli_exit_disposes_remaining_job_before_review(self):
        (self.ws/"early-exit").touch()
        await asyncio.wait_for(self.o._execute(self.o.board.ready()), 15)
        self.assertEqual(self.o.board.get(1).status, "review")
        await self.assert_leaf_stopped()

    async def test_stuck_interrupt_disposes_job_and_restarts(self):
        self.o.task_timeout = .4
        await asyncio.wait_for(self.o._execute(self.o.board.ready()), 20)
        self.assertEqual(self.o.board.get(1).status, "review")
        await self.assert_leaf_stopped()
        (self.ws/"allow-completion").touch()
        self.o.task_timeout = 5
        self.o.review(1,"reject","retry")
        await self.o._execute(self.o.board.ready())
        task = self.o.board.get(1)
        self.assertEqual((task.status, task.attempts, task.thread_id), ("review",2,"thread"))
        self.assertFalse(task.last_error)
        trace = (self.ws / "rpc-trace.txt").read_text().splitlines()
        self.assertIn("turn/interrupt", trace)
        self.assertIn("thread/resume", trace)
