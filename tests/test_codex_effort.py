import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from groupchat.agents.codex_appserver import CodexAppServer


class CodexEffortTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.runner = CodexAppServer("Codex", "", {}, Path.cwd(), Mock())
        self.runner.alive = lambda: True
        self.task = SimpleNamespace(thread_id=None, id=1)
        self.commands = []
        self.turns = []
        self.native = {"model": "custom", "model_reasoning_effort": "high"}

        async def rpc(method, args, timeout):
            self.commands.append(method)
            if method == "model/list":
                return {"data": [
                    {"model": "catalog", "isDefault": True, "defaultReasoningEffort": "medium",
                     "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]},
                    {"model": "custom", "defaultReasoningEffort": "low",
                     "supportedReasoningEfforts": [{"reasoningEffort": value} for value in ("low", "high", "ultra")]},
                ]}
            if method == "config/read":
                return {"config": self.native}
            if method in ("thread/start", "thread/resume"):
                return {"thread": {"id": "thread"}, "model": args.get("model") or self.native["model"]}
            if method == "turn/start":
                self.turns.append(args.copy())
                turn = {"id": "turn", "status": "completed"}
                self.runner._route("turn/completed", {"threadId": "thread", "turn": turn})
                return {"turn": turn}
            self.fail(method)
        self.runner._request = rpc

    async def test_effort_catalog_uses_project_default_model(self):
        choices, warning = await self.runner.model_options()
        self.assertFalse(warning)
        self.assertEqual(choices[0]["efforts"], ["medium"])
        self.assertEqual(self.runner.default_efforts, ["low", "high", "ultra"])

    async def test_astra_63_from_server_reaches_thread_and_turn_with_new_effort(self):
        model = "gpt-6.3-astra"
        levels = ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"]
        rpc = self.runner._request
        threads = []

        async def updated_server(method, args, timeout):
            if method == "model/list":
                return {"data": [{"model": model, "displayName": "GPT-6.3-Astra",
                                  "supportedReasoningEfforts": [{"reasoningEffort": e} for e in levels]},
                                 {"model": "private", "hidden": True}]}
            if method == "thread/start":
                threads.append(args.copy())
            return await rpc(method, args, timeout)

        self.runner._request = updated_server
        choices, warning = await self.runner.model_options()
        self.assertFalse(warning)
        self.assertEqual([(c["value"], c["label"], c["efforts"]) for c in choices],
                         [(model, "GPT-6.3-Astra", levels)])
        self.runner.cfg.update(model=choices[0]["value"], effort="persistent")
        self.assertTrue((await self.runner.run(self.task, "test")).ok)
        self.assertEqual(threads[0]["model"], model)
        self.assertEqual((self.turns[0]["model"], self.turns[0]["effort"]), (model, "persistent"))

    async def test_explicit_effort_and_reset_on_live_thread(self):
        self.runner.cfg["effort"] = "ultra"
        self.assertTrue((await self.runner.run(self.task, "one")).ok)
        self.runner.cfg["effort"] = None
        self.assertTrue((await self.runner.run(self.task, "two")).ok)
        self.assertEqual([turn["effort"] for turn in self.turns], ["ultra", "high"])
        self.assertEqual(self.commands.count("thread/start"), 1)

    async def test_resumed_thread_uses_compatible_model_default(self):
        self.task.thread_id = "thread"
        self.runner.cfg["model"] = "catalog"
        self.assertTrue((await self.runner.run(self.task, "continue")).ok)
        self.assertIn("thread/resume", self.commands)
        self.assertEqual((self.turns[0]["model"], self.turns[0]["effort"]), ("catalog", "medium"))

    async def test_change_during_setup_takes_effect_on_next_dispatch(self):
        self.runner.cfg["effort"] = "low"
        provider_rpc = self.runner._request

        async def change_while_starting(method, args, timeout):
            if method == "thread/start":
                self.runner.cfg["effort"] = "ultra"
            return await provider_rpc(method, args, timeout)

        self.runner._request = change_while_starting
        self.assertTrue((await self.runner.run(self.task, "one")).ok)
        self.assertTrue((await self.runner.run(self.task, "two")).ok)
        self.assertEqual([turn["effort"] for turn in self.turns], ["low", "ultra"])
