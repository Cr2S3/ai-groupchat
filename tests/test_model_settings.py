import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from groupchat.model_settings import ModelSettings
from run import Board, Bus, DEMO_CONFIG, Git, Orchestrator, ROOT


class ModelSettingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.ws = Path(root.name) / "项目 A"
        self.file = self.ws / ".groupchat/models.json"
        self.models = {"lead": "claude-choice", "executor:Codex": "codex-choice"}

    def create_settings(self, workspace=None, demo=False):
        workspace = workspace or self.ws
        data = workspace / ".groupchat"
        bus = Bus(data / "chat.db")
        self.addCleanup(bus.db.close)
        if demo:
            config = copy.deepcopy(DEMO_CONFIG)
        else:
            config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
            config["lead"]["model"] = "original-claude"
            config["executors"][0]["model"] = "original-codex"
        orch = Orchestrator(config, workspace, bus, Board(data / "board.json"), Git(workspace))
        for member, key in [(orch.lead, "lead"), (orch.executors["Codex"], "executor:Codex")]:
            options = [{"value": self.models[key], "label": member.name + " 可选"}]
            member.model_options = AsyncMock(return_value=(options, ""))
        return orch, ModelSettings(orch)

    async def test_current_provider_options_are_shown_per_member(self):
        _, settings = self.create_settings()
        view = await settings.describe()
        self.assertIs(view["demo"], False)
        members = {member["key"]: member for member in view["members"]}
        self.assertEqual(set(members), set(self.models))
        for key, model in self.models.items():
            member = members[key]
            self.assertTrue({"role", "name", "selected", "options", "warning"} <= member.keys())
            self.assertIn(model, [option["value"] for option in member["options"]])
        self.assertEqual(members["lead"]["name"], "Claude")
        self.assertEqual(members["executor:Codex"]["name"], "Codex")

    async def test_efforts_without_model_change_persist_and_reset_independently(self):
        orch, settings = self.create_settings()
        models = dict.fromkeys(self.models)
        effort = {"lead": "high", "executor:Codex": "low"}
        for key, (agent, _) in settings.members.items():
            agent.model_options.return_value = ([{"value": settings.defaults[key], "label": agent.name,
                                                  "efforts": ["low", "high"]}], "")
        await settings.save(models, effort)
        view = {m["key"]: m for m in (await settings.describe())["members"]}
        self.assertEqual(view["lead"]["default_efforts"], ["low", "high"])
        self.assertEqual(view["executor:Codex"]["selected_effort"], "low")
        self.assertEqual(orch.lead.cfg["effort"], "high")
        reopened, saved = self.create_settings()
        self.assertEqual(reopened.lead.cfg["effort"], "high")
        self.assertEqual(reopened.executors["Codex"].cfg["effort"], "low")
        await saved.save(models, {**effort, "lead": None})
        self.assertIsNone(reopened.lead.cfg["effort"])
        self.assertEqual(reopened.executors["Codex"].cfg["effort"], "low")

    async def test_effort_revalidated_on_model_switch_before_writing(self):
        _, settings = self.create_settings()
        key = "executor:Codex"
        agent = settings.members[key][0]
        agent.model_options.return_value = ([{"value": "big", "efforts": ["high", "ultra"]},
                                             {"value": "small", "efforts": ["high"]}], "")
        models, efforts = {"lead": None, key: "big"}, {"lead": None, key: "ultra"}
        await settings.save(models, efforts)
        before = self.file.read_bytes()
        with self.assertRaisesRegex(ValueError, "思考强度"):
            await settings.save({**models, key: "small"}, efforts)
        self.assertEqual(before, self.file.read_bytes())
        self.assertEqual(agent.cfg["model"], "big")
        # A stale v3.3.0 tab has no effort controls. A compatible saved value survives;
        # when it changes to a model without that effort, resolve to its default.
        await settings.save(models)
        self.assertEqual(agent.cfg["effort"], "ultra")
        await settings.save({**models, key: "small"})
        self.assertIsNone(agent.cfg["effort"])

    async def test_reads_legacy_models_file_and_preserves_model_selection(self):
        self.file.parent.mkdir(parents=True)
        self.file.write_text(json.dumps(self.models), encoding="utf-8")
        orch, settings = self.create_settings()
        self.assertEqual(orch.lead.cfg["model"], self.models["lead"])
        self.assertEqual(settings.efforts, {})
        await settings.save(self.models, dict.fromkeys(self.models))
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8"))["_efforts"], {})

    async def test_saved_choices_apply_now_survive_restart_and_stay_in_workspace(self):
        orch, settings = self.create_settings()
        await settings.save(self.models)
        self.assertEqual(orch.lead.cfg["model"], "claude-choice")
        self.assertEqual(orch.executors["Codex"].cfg["model"], "codex-choice")
        self.assertTrue(self.file.is_file())

        restarted, reopened = self.create_settings()
        self.assertEqual(restarted.lead.cfg["model"], "claude-choice")
        self.assertEqual(restarted.executors["Codex"].cfg["model"], "codex-choice")
        members = (await reopened.describe())["members"]
        self.assertEqual({m["key"]: m["selected"] for m in members}, self.models)

        other, _ = self.create_settings(self.ws.with_name("项目 B"))
        self.assertEqual(other.lead.cfg["model"], "original-claude")
        self.assertEqual(other.executors["Codex"].cfg["model"], "original-codex")

    async def test_null_restores_configured_model_even_after_restart(self):
        _, settings = self.create_settings()
        await settings.save(self.models)
        restarted, reopened = self.create_settings()
        await reopened.save({"lead": None, "executor:Codex": "codex-choice"})
        self.assertEqual(restarted.lead.cfg["model"], "original-claude")
        self.assertEqual(restarted.executors["Codex"].cfg["model"], "codex-choice")
        again, _ = self.create_settings()
        self.assertEqual(again.lead.cfg["model"], "original-claude")
        self.assertEqual(again.executors["Codex"].cfg["model"], "codex-choice")

    async def test_invalid_model_cannot_partially_update_config_or_file(self):
        orch, settings = self.create_settings()
        await settings.save(self.models)
        before = self.file.read_bytes()
        with self.assertRaises(ValueError):
            await settings.save({"lead": None, "executor:Codex": "not-listed"})
        self.assertEqual(orch.lead.cfg["model"], "claude-choice")
        self.assertEqual(orch.executors["Codex"].cfg["model"], "codex-choice")
        self.assertEqual(self.file.read_bytes(), before)

    async def test_failed_atomic_replacement_keeps_committed_preferences(self):
        orch, settings = self.create_settings()
        await settings.save(self.models)
        before = self.file.read_bytes()
        with patch.object(os, "replace", side_effect=PermissionError("destination locked")):
            with self.assertRaises((OSError, ValueError, RuntimeError)):
                await settings.save({"lead": None, "executor:Codex": None})
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(orch.lead.cfg["model"], "claude-choice")
        self.assertEqual(orch.executors["Codex"].cfg["model"], "codex-choice")

    async def test_demo_cannot_write_model_preferences(self):
        _, demo = self.create_settings(demo=True)
        self.assertIs((await demo.describe())["demo"], True)
        with self.assertRaises((ValueError, RuntimeError)):
            await demo.save(self.models)
        self.assertFalse(self.file.exists())
