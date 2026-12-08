import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from groupchat.agents.claude_lead import ClaudeLead


class Reply:
    is_error = False
    session_id = "bd1cd7c4-daed-4acd-b0d9-82a56d08ca62"

    def __init__(self, cost):
        self.total_cost_usd = cost


class Client:
    def __init__(self, options, instances):
        self.options = options
        self.prompts = []
        self.disconnected = False
        self.cost = 0.0
        instances.append(self)

    async def connect(self):
        self.owner = asyncio.current_task()

    async def disconnect(self):
        assert self.owner is asyncio.current_task()
        self.disconnected = True

    async def set_model(self, model):
        self.options.model = model

    async def query(self, prompt):
        self.prompts.append(prompt)

    async def receive_response(self):
        yield Reply(self.cost)


class ClaudeEffortTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.instances = []
        sdk = SimpleNamespace(ClaudeAgentOptions=SimpleNamespace, ClaudeSDKClient=self.make_client,
                              tool=lambda *args: lambda fn: fn, create_sdk_mcp_server=lambda **kwargs: {},
                              ResultMessage=Reply, TextBlock=type("TextBlock", (), {}),
                              AssistantMessage=type("AssistantMessage", (), {}), ToolUseBlock=type("ToolUseBlock", (), {}))
        modules = patch.dict(sys.modules, {"claude_agent_sdk": sdk})
        modules.start()
        self.addCleanup(modules.stop)
        self.lead = ClaudeLead("Claude", {"model": "sonnet"}, Path.cwd(), Mock(), Mock(), "Codex")

    def make_client(self, options):
        return Client(options, self.instances)

    async def test_next_step_applies_effort_and_resumes_on_reset(self):
        self.lead.cfg["effort"] = "low"
        await self.lead.start()
        first = self.instances[0]
        first.cost = 1
        self.assertEqual(first.options.effort, "low")
        await self.lead.step("first")
        self.lead.cfg.update(effort="max", model="opus")
        await self.lead.step("second")
        second = self.instances[1]
        self.assertTrue(first.disconnected)
        self.assertEqual((second.options.effort, second.options.model, second.options.resume),
                         ("max", "opus", Reply.session_id))
        self.lead.cfg["effort"] = None
        await self.lead.step("third")
        third = self.instances[2]
        self.assertFalse(hasattr(third.options, "effort"))
        self.assertEqual(third.options.resume, Reply.session_id)
        self.assertEqual(self.lead.cost_usd, 1)
        self.assertEqual([c.prompts for c in self.instances], [["first"], ["second"], ["third"]])
        await self.lead.stop()

    async def test_changing_before_first_message_does_not_resume_missing_session(self):
        await self.lead.start()
        self.lead.cfg["effort"] = "high"
        await self.lead.step("first")
        self.assertFalse(hasattr(self.instances[1].options, "resume"))
        self.assertEqual(self.instances[1].options.effort, "high")
        self.lead.cfg["model"] = "opus"
        await self.lead.step("second")
        self.assertEqual(len(self.instances), 2)
        self.assertEqual(self.instances[1].options.model, "opus")
        await self.lead.stop()

    async def test_catalog_uses_per_model_capabilities_and_default_alias(self):
        await self.lead.start()
        async def catalog():
            return {"models": [
                {"value": "default", "resolvedModel": "full-opus-id", "supportedEffortLevels": ["low", "max"]},
                {"value": "opus", "resolvedModel": "full-opus-id", "supportedEffortLevels": ["low", "max"]},
                {"value": "haiku", "supportsEffort": False},
            ]}
        self.lead.client.get_server_info = catalog
        options, warning = await self.lead.model_options()
        self.assertFalse(warning)
        self.assertEqual(self.lead.default_efforts, ["low", "max"])
        self.assertEqual([opt["efforts"] for opt in options], [["low", "max"], []])
        self.assertEqual([opt["is_default"] for opt in options], [True, False])
        await self.lead.stop()
