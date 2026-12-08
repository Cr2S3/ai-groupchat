"""Per-project model preferences supplied to the next provider call."""
from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path


class ModelSettings:
    def __init__(self, orch, *, settings_dir: Path | None = None):
        self.path = (settings_dir if settings_dir is not None else orch.ws / ".groupchat") / "models.json"
        self.demo = orch.lead.cfg.get("type") == "mock"
        self.members = {}
        if orch.lead.cfg.get("type") == "claude":
            self.members["lead"] = (orch.lead, "派单和审核")
        for name, worker in orch.executors.items():
            if worker.cfg.get("type") == "codex_appserver":
                self.members[f"executor:{name}"] = (worker, "执行任务")
        self.defaults = {k: agent.cfg.get("model") for k, (agent, _) in self.members.items()}
        self.startup_efforts = {k: agent.cfg.get("effort") for k, (agent, _) in self.members.items()}
        self.selected = {}
        self.efforts = {}
        self.lock = asyncio.Lock()
        if self.path.exists() and not self.demo:
            try:
                saved = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(saved, dict):
                    raise ValueError
                saved_efforts = saved.get("_efforts", {})
                if not isinstance(saved_efforts, dict):
                    raise ValueError
                self.selected = self._read_member_ids(saved)
                self.efforts = self._read_member_ids(saved_efforts)
                if "_efforts" not in saved:
                    # v3.3.0 applied config.json's effort even to a project-specific model.
                    self.efforts = {k: self.startup_efforts[k] for k, model in self.selected.items()
                                    if self.startup_efforts[k] and model != self.defaults[k]}
                self._apply()
            except (OSError, ValueError):
                orch.bus.post("系统", "项目模型设置无法读取。本次使用启动配置，可在“模型”中重新保存。", kind="system")

    def _read_member_ids(self, saved):
        return {k: v for k, v in saved.items()
                if k in self.members and isinstance(v, str) and 0 < len(v) <= 256}

    def _apply(self):
        for key, (agent, _) in self.members.items():
            model = self.selected.get(key, self.defaults[key])
            agent.cfg["model"] = model
            inherited = self.startup_efforts[key] if model == self.defaults[key] else None
            agent.cfg["effort"] = self.efforts.get(key, inherited)

    def _levels(self, key, model, choices):
        effective_model = model or self.defaults[key]
        if effective_model is None:
            return getattr(self.members[key][0], "default_efforts", [])
        return next((item.get("efforts", []) for item in choices
                     if effective_model in (item["value"], item.get("resolved_model"))), [])

    async def _choices(self, agent):
        try:
            return await asyncio.wait_for(agent.model_options(), timeout=10)
        except (TimeoutError, RuntimeError, OSError, AttributeError):
            return [], "暂时无法获取模型列表，请稍后重新打开。"

    async def describe(self):
        options = await asyncio.gather(*(self._choices(agent) for agent, _ in self.members.values()))
        members = []
        for (key, (agent, role)), (choices, warning) in zip(self.members.items(), options):
            members.append({"key": key, "name": agent.name, "role": role, "selected": self.selected.get(key),
                            "default_model": self.defaults[key], "options": choices, "warning": warning,
                            "selected_effort": self.efforts.get(key), "default_effort": self.startup_efforts[key],
                            "default_efforts": self._levels(key, None, choices)})
        return {"demo": self.demo, "members": members}

    async def save(self, models, efforts=None):
        if self.demo or not self.members:
            raise ValueError("请在真实群聊中切换模型。")
        if not isinstance(models, dict) or set(models) != set(self.members):
            raise ValueError("模型选择与当前群成员不匹配，请重新打开模型设置。")
        if efforts is not None and (not isinstance(efforts, dict) or set(efforts) != set(self.members)):
            raise ValueError("思考强度与当前群成员不匹配，请重新打开模型设置。")
        async with self.lock:
            new = {}
            next_efforts = {}
            for key, value in models.items():
                agent = self.members[key][0]
                if value is not None and (not isinstance(value, str) or not 0 < len(value) <= 256):
                    raise ValueError(f"{agent.name} 的模型选择无效。")
                model_changed = self.selected.get(key) != value
                effort = self.efforts.get(key) if efforts is None else efforts[key]
                if effort is not None and (not isinstance(effort, str) or not 0 < len(effort) <= 256):
                    raise ValueError(f"{agent.name} 的思考强度无效。")
                check_effort = effort is not None and (model_changed or effort != self.efforts.get(key))
                if (value is not None and model_changed) or check_effort:
                    choices, warning = await self._choices(agent)
                    if value is not None and model_changed and not any(opt["value"] == value for opt in choices):
                        raise ValueError(f"{agent.name} 无法选择这个模型。{warning or '请重新打开模型列表。'}")
                    if check_effort and effort not in self._levels(key, value, choices):
                        if efforts is not None:
                            raise ValueError(f"{agent.name} 当前模型未提供这个思考强度，请重新选择。")
                        effort = None   # Older clients can change models but cannot choose a new effort.
                if value is not None:
                    new[key] = value
                if effort is not None:
                    next_efforts[key] = effort
            self.path.parent.mkdir(parents=True, exist_ok=True)
            f = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False)
            tmp = Path(f.name)
            try:
                with f:
                    json.dump({**new, "_efforts": next_efforts}, f, ensure_ascii=False)
                tmp.replace(self.path)
            finally:
                tmp.unlink(missing_ok=True)
            self.selected = new
            self.efforts = next_efforts
            self._apply()
