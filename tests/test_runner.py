"""SDK options and the path-guard hook, without calling a model."""
from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from pathlib import Path

import pytest

from steward import runner
from steward.runner import StageSpec


def spec(tmp_path: Path, **over) -> StageSpec:
    d = {"name": "correctness", "system_prompt": "sys", "prompt": "go", "schema": {"type": "object"}, "cwd": tmp_path,
         "model": "claude-sonnet-5-5", "max_turns": 7, "timeout": 30, "budget_usd": 0.5}
    d.update(over)
    return StageSpec(**d)


def test_options_are_read_only_and_isolated(tmp_path):
    opts = runner.build_options(spec(tmp_path), guard=lambda *a: {}, extra_env={"X": "1"})
    assert opts.setting_sources == []  # no CLAUDE.md, settings, hooks, skills or agents from disk
    assert opts.tools == ["Read", "Grep", "Glob"]
    assert opts.allowed_tools == []  # a bare "Read" allow rule would open every file on the machine
    assert opts.permission_mode == "dontAsk"
    assert opts.effort is None  # unset: Claude Code's default for the model
    assert runner.build_options(replace(spec(tmp_path), effort="max"), guard=lambda *a: {}).effort == "max"
    for t in ("Bash", "Edit", "Write", "WebFetch", "WebSearch", "Agent", "Skill"):
        assert t in opts.disallowed_tools
    assert opts.strict_mcp_config is True and opts.mcp_servers == {}
    assert opts.env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false" and opts.env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert opts.env["X"] == "1"
    assert opts.output_format == {"type": "json_schema", "schema": {"type": "object"}}
    assert opts.max_turns == 7 and opts.max_budget_usd == 0.5 and opts.model == "claude-sonnet-5-5"
    assert opts.cwd == str(tmp_path)
    assert "PreToolUse" in opts.hooks


def decide(guard, tool, ti, cwd):
    out = asyncio.run(guard({"tool_name": tool, "tool_input": ti, "cwd": str(cwd)}, "id", None))
    return "deny" if out else "allow"


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "checkout"
    (root / "src").mkdir(parents=True)
    (root / "src/a.py").write_text("x")
    (tmp_path / "secret.txt").write_text("s")
    os.symlink(tmp_path / "secret.txt", root / "src/link.txt")
    os.symlink(root / "src/a.py", root / "src/inner_link.py")
    return root


def test_path_guard(tree):
    log: list[str] = []
    g = runner.make_path_guard(tree, log)
    cases = [
        ("Read", {"file_path": str(tree / "src/a.py")}, "allow"),
        ("Read", {"file_path": "src/a.py"}, "allow"),
        ("Read", {"file_path": str(tree / "src/inner_link.py")}, "allow"),
        ("Read", {"file_path": str(tree / "src/link.txt")}, "deny"),  # symlink leaving the checkout
        ("Read", {"file_path": str(tree.parent / "secret.txt")}, "deny"),
        ("Read", {"file_path": "../secret.txt"}, "deny"),
        ("Read", {"file_path": "~/.ssh/id_ed25519"}, "deny"),
        ("Read", {"file_path": "/etc/passwd"}, "deny"),
        ("Grep", {"pattern": "a..b"}, "allow"),  # a regex, not a path
        ("Grep", {"pattern": "x", "path": "/etc"}, "deny"),
        ("Grep", {"pattern": "x", "glob": "../*.txt"}, "deny"),
        ("Glob", {"pattern": "**/*.py"}, "allow"),
        ("Glob", {"pattern": "/etc/*"}, "deny"),
        ("Glob", {"pattern": "../*"}, "deny"),
        ("Glob", {"pattern": "*", "path": str(tree.parent)}, "deny"),
        ("StructuredOutput", {"findings": []}, "allow"),
        ("Bash", {"command": "cat ~/.ssh/id_ed25519"}, "deny"),
        ("WebFetch", {"url": "https://example.com"}, "deny"),
        ("mcp__slack__send_message", {"text": "hi"}, "deny"),
    ]
    for tool, ti, want in cases:
        assert decide(g, tool, ti, tree) == want, (tool, ti)
    assert len(log) == sum(1 for c in cases if c[2] == "deny")


def result(cost: float | None):
    from claude_agent_sdk import ResultMessage
    return ResultMessage(subtype="error_during_execution", duration_ms=1, duration_api_ms=1, is_error=True,
                         num_turns=1, session_id="s", total_cost_usd=cost)


INIT = "init"  # stands for the SystemMessage Claude Code sends before its first model request


@pytest.mark.parametrize(("messages", "cost"), [
    ([], 0.0),  # Claude Code never started: nothing spent
    ([INIT], 0.5),  # started, then crashed without a result: count the whole budget
    ([INIT, result(0.0)], 0.0),  # reported $0
    ([INIT, result(None)], 0.5),  # a result without a cost
])
def test_failed_local_stage_cost(tmp_path, monkeypatch, messages, cost):
    import claude_agent_sdk

    async def query(prompt, options):
        for m in messages:
            yield claude_agent_sdk.SystemMessage(subtype="init", data={}) if m == INIT else m
        if not messages or messages[-1] == INIT:
            raise RuntimeError("the process exited")

    monkeypatch.setattr(claude_agent_sdk, "query", query)
    res = asyncio.run(runner.SdkRunner().run(spec(tmp_path)))
    assert not res.ok and res.cost_usd == cost
