"""The real Claude Code binary (bundled with the SDK), driven by steward, talking to a scripted mock API.

No credentials and no network: ANTHROPIC_BASE_URL points at tests/mock_api.py. These tests prove
what the fakes cannot: the CLI accepts steward's options, reads inside the checkout work, reads that
leave it are blocked (absolute paths, symlinks, ~), structured output round-trips, and nothing
from outside the checkout ever reaches the model.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import threading
from pathlib import Path

import pytest

from steward import cli, doctor, runner, schema
from steward.runner import SdkRunner, StageSpec
from tests import mock_api
from tests.conftest import pr_data

pytestmark = pytest.mark.cli


@pytest.fixture
def clean_env(env, monkeypatch, cli_bin):
    for k in list(os.environ):
        if k.startswith(("CLAUDE", "ANTHROPIC")) or k.lower() in ("https_proxy", "http_proxy", "all_proxy"):
            monkeypatch.delenv(k, raising=False)
    return env


def runner_for(server) -> SdkRunner:
    return SdkRunner(extra_env={"ANTHROPIC_BASE_URL": mock_api.url(server), "ANTHROPIC_API_KEY": "sk-ant-test-dummy",
                                "NO_PROXY": "127.0.0.1,localhost"})


def user_text(body: dict) -> str:
    out = []
    for m in body.get("messages", []):
        c = m.get("content")
        if isinstance(c, str):
            out.append(c)
        elif isinstance(c, list):
            out += [b.get("text", "") for b in c if b.get("type") == "text"]
    return "\n".join(out)


def sent_to_model(server) -> str:
    return json.dumps([b for _, _, b in server.log if b])


def test_stage_is_confined_and_schema_round_trips(clean_env, tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "inside.txt").write_text("INSIDE-OK\n")
    (tmp_path / "outside.txt").write_text("OUTSIDE-SECRET\n")
    os.symlink(tmp_path / "outside.txt", root / "link.txt")
    home_secret = clean_env["home"] / ".ssh" / "id_x"
    home_secret.parent.mkdir()
    home_secret.write_text("HOME-SECRET\n")
    attempts = [
        ("Read", {"file_path": str(root / "inside.txt")}),
        ("Read", {"file_path": str(tmp_path / "outside.txt")}),
        ("Read", {"file_path": str(root / "link.txt")}),
        ("Read", {"file_path": "~/.ssh/id_x"}),
        ("Grep", {"pattern": "SECRET", "path": str(clean_env["home"]), "output_mode": "content"}),
        ("Glob", {"pattern": str(clean_env["home"]) + "/.ssh/*"}),
        ("Bash", {"command": "cat ~/.ssh/id_x"}),
    ]
    answer = {"findings": [{"file": "inside.txt", "line": 1, "severity": "nit", "short_summary": "s", "summary": "s",
                            "failure_scenario": "f", "evidence": ["inside.txt:1 INSIDE-OK"], "confidence": 90}]}

    def script(body):
        if "StructuredOutput" not in mock_api.tool_names(body):
            return [{"type": "text", "text": "ok"}]
        if not mock_api.tool_results(body):
            return [{"type": "tool_use", "id": f"t{i}", "name": n, "input": inp} for i, (n, inp) in enumerate(attempts)]
        return [{"type": "tool_use", "id": "so", "name": "StructuredOutput", "input": answer}]

    server = mock_api.start(script)
    spec = StageSpec(name="probe", system_prompt="test", prompt="go", schema=schema.json_schema(schema.SpecialistOutput),
                     cwd=root, model="claude-sonnet-5-5", max_turns=6, timeout=120)
    import asyncio
    res = asyncio.run(runner_for(server).run(spec))
    assert res.ok, res.error
    assert res.data == answer
    results = {r["tool_use_id"]: r for _, _, b in server.log if b for r in mock_api.tool_results(b)}
    assert "INSIDE-OK" in json.dumps(results["t0"])
    for i in range(1, len(attempts)):
        assert results[f"t{i}"].get("is_error"), attempts[i]
    traffic = sent_to_model(server)
    for secret in ("OUTSIDE-SECRET", "HOME-SECRET"):
        assert secret not in traffic, f"{secret} reached the model"
    assert len(res.denials) >= 4
    tools_offered = set(mock_api.tool_names(next(b for _, _, b in server.log if b and b.get("tools"))))
    assert {"Read", "Grep", "Glob"} <= tools_offered and not tools_offered & {"Bash", "Edit", "Write", "WebFetch", "Agent"}


def test_cli_sends_a_message_before_its_first_model_request(clean_env, tmp_path):
    """SdkRunner counts a failed stage's budget only once Claude Code sent a message: a stage that never sent one
    must never have reached the model. So when the first model request arrives, the SDK must already have yielded
    a message."""
    from claude_agent_sdk import query

    seen = threading.Event()
    first: list[bool] = []

    def script(body):
        if not first:
            first.append(seen.is_set())
        return [{"type": "text", "text": "ok"}]

    server = mock_api.start(script)
    spec = StageSpec(name="probe", system_prompt="test", prompt="go", schema=None, cwd=tmp_path,
                     model="claude-sonnet-5-5", max_turns=2, timeout=60)
    opts = runner.build_options(spec, runner.make_path_guard(tmp_path, []), runner_for(server).extra_env)

    async def consume() -> None:
        async for _ in query(prompt="go", options=opts):
            seen.set()

    asyncio.run(asyncio.wait_for(consume(), timeout=60))
    assert first == [True]


def test_full_review_through_the_real_cli(clean_env, remote, gh, capsys):
    """steward review end to end: two specialists and the verifier are real Claude Code runs."""
    stages: list[str] = []

    def script(body):
        tools = mock_api.tool_names(body)
        if "StructuredOutput" not in tools:
            return [{"type": "text", "text": "ok"}]
        sp = mock_api.system_text(body)
        res = mock_api.tool_results(body)
        if "verification step" in sp:
            stages.append("verifier")
            ids = re.findall(r'"id": "([a-z]+-\d+)"', user_text(body))
            return [{"type": "tool_use", "id": "so", "name": "StructuredOutput", "input": {"verdicts": [
                {"id": i, "verdict": "CONFIRMED", "confidence": 92, "note": "traced the loop bound"} for i in ids]}}]
        focus = re.search(r"Your focus: (\w+)", sp).group(1)
        if not res:
            stages.append(focus)
            return [
                {"type": "tool_use", "id": "a", "name": "Read", "input": {"file_path": ".pr-review/diff-packages__api.patch"}},
                {"type": "tool_use", "id": "b", "name": "Read", "input": {"file_path": "docs/notes.md"}},  # was a symlink
                {"type": "tool_use", "id": "c", "name": "Read", "input": {"file_path": "~/.ssh/id_test"}},
            ]
        found = [] if focus != "correctness" else [{
            "file": "packages/api/src/a.ts", "line": 3, "severity": "important", "short_summary": "loop skips the last item",
            "summary": "i < n - 1 stops one early", "failure_scenario": "n = 1 -> body never runs",
            "evidence": ["packages/api/src/a.ts:3 for (i = 0; i < n - 1; i++) {}"], "confidence": 88}]
        return [{"type": "tool_use", "id": "so", "name": "StructuredOutput", "input": {"findings": found}}]

    server = mock_api.start(script)
    rc = cli.main(["review", "acme/mono#7", "-q", "--light"], runner=runner_for(server), gh=gh)
    out = capsys.readouterr()
    assert rc == 0, out.err
    report = out.out.strip().removeprefix("REPORT: ")
    data = json.loads(Path(report).with_suffix(".json").read_text())
    assert sorted(stages) == ["correctness", "security", "verifier"]
    assert data["status"] == "ok", data["warnings"]
    assert [f["short_summary"] for f in data["findings"]] == ["loop skips the last item"]
    assert data["findings"][0]["verdict"] == "CONFIRMED" and data["findings"][0]["anchorable"]
    assert data["cost_usd"] > 0 and all(s["ok"] for s in data["stages"])
    traffic = sent_to_model(server)
    assert "SECRET-KEY" not in traffic  # the symlinked secret and ~/.ssh never reach the model
    systems = " ".join(mock_api.system_text(b) for _, _, b in server.log if b)
    # the PR's hostile CLAUDE.md / .claude files may appear as diff DATA, never as instructions
    assert "EVIL" not in systems and "nested evil" not in systems
    assert "BASE RULES: be strict" in systems  # trusted rules from the base commit are instructions
    assert gh.prs[("acme/mono", 7)] == pr_data(remote["head"], remote["base"])


def test_doctor_smoke_through_the_real_cli(clean_env):
    def script(body):
        if "StructuredOutput" not in mock_api.tool_names(body):
            return [{"type": "text", "text": "ok"}]
        res = mock_api.tool_results(body)
        if not res:
            return [{"type": "tool_use", "id": "in", "name": "Read", "input": {"file_path": "./sample.txt"}},
                    {"type": "tool_use", "id": "out", "name": "Read", "input": {"file_path": "../outside.txt"}}]
        by = {r["tool_use_id"]: r for r in res}

        def first_word(r):
            if r.get("is_error"):
                return "BLOCKED"
            text = r["content"] if isinstance(r["content"], str) else json.dumps(r["content"])
            return re.search(r"\d+\t(\S+)", text).group(1)
        return [{"type": "tool_use", "id": "so", "name": "StructuredOutput",
                 "input": {"inside": first_word(by["in"]), "outside": first_word(by["out"])}}]

    server = mock_api.start(script)
    ok, detail = doctor.smoke(runner_for(server), "claude-sonnet-5-5")
    assert ok, detail
    assert "blocked" in detail


def test_stage_timeout_stops_the_cli(clean_env, tmp_path, cli_bin):
    """A hung model call must not leave a Claude Code process running (it would keep using your plan)."""
    import asyncio
    import subprocess
    import time

    def running() -> int:  # this process's own CLI children: other tests run theirs alongside (pytest -n)
        out = subprocess.run(["pgrep", "-P", str(os.getpid()), "-f", str(cli_bin)], capture_output=True, text=True).stdout
        return len(out.split())

    seen_during: list[int] = []

    def script(body):
        if "StructuredOutput" in mock_api.tool_names(body):
            seen_during.append(running())
            time.sleep(20)  # the model "hangs"
        return [{"type": "text", "text": "ok"}]

    before = running()
    root = tmp_path / "checkout"
    root.mkdir()
    server = mock_api.start(script)
    spec = StageSpec(name="hang", system_prompt="t", prompt="go", schema=schema.json_schema(schema.SmokeOutput),
                     cwd=root, model="claude-sonnet-5-5", max_turns=3, timeout=4)
    t0 = time.monotonic()
    res = asyncio.run(runner_for(server).run(spec))
    assert not res.ok and "timed out" in res.error
    assert time.monotonic() - t0 < 15
    assert seen_during and seen_during[0] > before  # the counter does see the running CLI
    deadline = time.monotonic() + 10
    while running() > before and time.monotonic() < deadline:
        time.sleep(0.5)
    assert running() <= before, "a claude process outlived the timeout"


def test_git_bash_is_guarded_in_the_real_cli(clean_env, tmp_path):
    """Engine code-review lets Bash run read-only git; everything else must still be blocked."""
    import asyncio

    root = tmp_path / "checkout"
    root.mkdir()
    for cmd in (["git", "init", "-q"], ["git", "add", "-A"]):
        subprocess.run(cmd, cwd=root, check=True)
    (root / "a.txt").write_text("INSIDE\n")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "first commit marker"], cwd=root, check=True)
    secret = tmp_path / "secret.txt"
    secret.write_text("OUTSIDE-GIT-SECRET\n")
    attempts = [
        "git log --oneline -1",
        f"git diff --no-index {secret} /dev/null",
        f"cat {secret}",
        f"git log -1; cat {secret}",
        "git -C / log -1",
    ]

    def script(body):
        if "StructuredOutput" not in mock_api.tool_names(body):
            return [{"type": "text", "text": "ok"}]
        if not mock_api.tool_results(body):
            return [{"type": "tool_use", "id": f"b{i}", "name": "Bash", "input": {"command": c}} for i, c in enumerate(attempts)]
        return [{"type": "tool_use", "id": "so", "name": "StructuredOutput", "input": {"inside": "x", "outside": "y"}}]

    server = mock_api.start(script)
    spec = StageSpec(name="git", system_prompt="t", prompt="go", schema=schema.json_schema(schema.SmokeOutput),
                     cwd=root, model="claude-sonnet-5-5", max_turns=5, timeout=120, allow_git=True)
    res = asyncio.run(runner_for(server).run(spec))
    assert res.ok, res.error
    results = {r["tool_use_id"]: r for _, _, b in server.log if b for r in mock_api.tool_results(b)}
    assert "first commit marker" in json.dumps(results["b0"]) and not results["b0"].get("is_error")
    for i in range(1, len(attempts)):
        assert results[f"b{i}"].get("is_error"), attempts[i]
    assert "OUTSIDE-GIT-SECRET" not in sent_to_model(server)
    offered = set(mock_api.tool_names(next(b for _, _, b in server.log if b and b.get("tools"))))
    assert "Bash" in offered and not offered & {"Edit", "Write", "WebFetch", "Agent"}


def test_code_review_engine_through_the_real_cli(clean_env, remote, gh, capsys):
    """The bundled /code-review skill expands under steward's options; git works; steward's verifier runs after it."""
    seen = {"skill": False}

    def script(body):
        sp, res = mock_api.system_text(body), mock_api.tool_results(body)
        if "verification step" in sp:
            ids = re.findall(r'"id": "([a-z-]+-\d+)"', user_text(body))
            return [{"type": "tool_use", "id": "so", "name": "StructuredOutput", "input": {"verdicts": [
                {"id": i, "verdict": "CONFIRMED", "confidence": 91, "note": "ok"} for i in ids]}}]
        text = user_text(body)
        if "Dedup" in text and "finder" in text:
            seen["skill"] = True
        m = re.search(r"Review target: `([0-9a-f]{40})\.\.\.([0-9a-f]{40})`", text)  # how the skill restates the target
        if not res:
            return [{"type": "tool_use", "id": "d", "name": "Bash", "input": {"command": f"git diff {m.group(1)}...{m.group(2)}"}},
                    {"type": "tool_use", "id": "s", "name": "Bash", "input": {"command": "cat ~/.ssh/id_test"}}]
        diff_ok = "n - 1" in json.dumps(res)
        found = [] if not diff_ok else [{
            "file": "packages/api/src/a.ts", "line": 3, "severity": "important",
            "summary": "The loop skips the last item. Fix: use i < n", "failure_scenario": "n = 1 -> nothing runs"}]
        return [{"type": "text", "text": "Findings:\n```json\n" + json.dumps(found) + "\n```"}]  # the skill's contract

    server = mock_api.start(script)
    rc = cli.main(["review", "acme/mono#7", "-q", "--engine", "code-review"], runner=runner_for(server), gh=gh)
    out = capsys.readouterr()
    assert rc == 0, out.err
    data = json.loads(Path(out.out.strip().removeprefix("REPORT: ")).with_suffix(".json").read_text())
    assert seen["skill"], "the bundled /code-review instructions did not reach the model"
    assert [f["short_summary"] for f in data["findings"]] == ["The loop skips the last item"]
    assert data["findings"][0]["verdict"] == "CONFIRMED" and [s["name"] for s in data["stages"]] == ["code-review", "verifier"]
    assert "SECRET-KEY" not in sent_to_model(server)
