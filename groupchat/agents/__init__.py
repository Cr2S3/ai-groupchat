"""成员注册表：config.json 里的 "type" 对应这里的类。

以后加 Gemini：新建 gemini_cli.py，写一个 Executor 子类，然后在下面加一行
    "gemini_cli": ("gemini_cli", "GeminiCLI"),
"""
from __future__ import annotations

import importlib

EXECUTOR_TYPES = {
    "codex_appserver": ("codex_appserver", "CodexAppServer"),
    "mock": ("mock", "MockExecutor"),
}
LEAD_TYPES = {
    "claude": ("claude_lead", "ClaudeLead"),
    "mock": ("mock", "MockLead"),
}


def load(kind: str, type_name: str):
    table = EXECUTOR_TYPES if kind == "executor" else LEAD_TYPES
    if type_name not in table:
        raise SystemExit(f"未知的{kind}类型：{type_name}（可选：{', '.join(table)}）")
    module, cls = table[type_name]
    return getattr(importlib.import_module(f"{__name__}.{module}"), cls)
