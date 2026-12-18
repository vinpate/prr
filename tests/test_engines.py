"""Billing modes and the code-review and managed engines."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path

import pytest

from steward import app, billing, runner
from steward.config import Config, Paths
from steward.store import Store
from tests import mock_managed
from tests.conftest import FINDING_A, FakeRunner, run_cli


def report_json(out: str) -> dict:
    line = [x for x in out.splitlines() if x.startswith("REPORT: ")][-1]
    return json.loads(Path(line.removeprefix("REPORT: ")).with_suffix(".json").read_text())


@pytest.fixture
def store(env):
    p = Paths.from_env()
    p.ensure()
    s = Store(p.db)
    yield s
    s.close()


# --------------------------------------------------------------------------- billing
def test_plan_billing_has_no_key_and_strips_the_shell(env, store, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-shell-key")
    monkeypatch.setenv("CLAUDE_CODE_USE_VERTEX", "1")
    b = billing.resolve(Config(), store, "plan")
    billing.prepare_process(b)
    assert b.env == {} and b.name == "plan" and b.budget_usd is None
    assert "ANTHROPIC_API_KEY" not in os.environ and "CLAUDE_CODE_USE_VERTEX" not in os.environ


def test_api_billing_key_sources_caps_and_fallback(env, store, monkeypatch, tmp_path):
    cfg = Config()
    with pytest.raises(billing.BillingError, match="api_key_cmd"):
        billing.resolve(cfg, store, "api")
    assert billing.resolve(cfg, store, "api", auto=True).name == "plan"  # watcher falls back to the plan
    script = tmp_path / "keycmd"
    script.write_text("#!/bin/sh\necho sk-from-cmd\n")
    script.chmod(0o755)
    cfg.api_key_cmd = str(script)
    b = billing.resolve(cfg, store, "api")
    assert b.env == {"ANTHROPIC_API_KEY": "sk-from-cmd"} and b.budget_usd == 2.0
    monkeypatch.setenv("STEWARD_ANTHROPIC_API_KEY", "sk-from-env")
    assert billing.resolve(cfg, store, "api").api_key == "sk-from-env"
    cfg.api_key_cmd = "false"
    monkeypatch.delenv("STEWARD_ANTHROPIC_API_KEY")
    with pytest.raises(billing.BillingError, match="exited"):
        billing.resolve(cfg, store, "api")
    b = billing.resolve(cfg, store, "api", auto=True)  # a failing key command never fails an auto review
    assert b.name == "plan" and "exited" in b.note and "uses your plan" in b.note
    cfg.api_key_cmd = str(script)
    month = billing.month_to_date(store)
    assert month == 0
    store.db.execute("INSERT INTO runs (generated, billing, cost_usd) VALUES (strftime('%Y-%m-%dT%H:%M:%SZ','now'), 'api', 89.5)")
    assert billing.resolve(cfg, store, "api").budget_usd == 0.5  # never past the monthly cap
    store.db.execute("INSERT INTO runs (generated, billing, cost_usd) VALUES (strftime('%Y-%m-%dT%H:%M:%SZ','now'), 'api', 0.496)")
    with pytest.raises(billing.BillingError, match="api_monthly_cap_usd"):  # $0.004 left rounds to $0: refused, not uncapped
        billing.resolve(cfg, store, "api")
    store.db.execute("INSERT INTO runs (generated, billing, cost_usd) VALUES (strftime('%Y-%m-%dT%H:%M:%SZ','now'), 'plan', 500)")
    store.db.execute("INSERT INTO runs (generated, billing, cost_usd) VALUES (strftime('%Y-%m-%dT%H:%M:%SZ','now'), 'api', 0.6)")
    with pytest.raises(billing.BillingError, match="api_monthly_cap_usd"):
        billing.resolve(cfg, store, "api")


def test_choose_routes_engines_to_the_right_billing(env, store, monkeypatch):
    monkeypatch.setenv("STEWARD_ANTHROPIC_API_KEY", "sk-x")
    cfg = Config()
    assert app.choose(cfg, store, app.ReviewOptions())[1].name == "plan"  # manual reviews: Max plan
    assert app.choose(cfg, store, app.ReviewOptions(auto=True))[1].name == "api"  # watcher: API credits
    assert app.choose(cfg, store, app.ReviewOptions(engine="managed"))[1].name == "api"
    with pytest.raises(app.UserError, match="API credits only"):
        app.choose(cfg, store, app.ReviewOptions(engine="managed", billing="plan"))
    monkeypatch.delenv("STEWARD_ANTHROPIC_API_KEY")
    with pytest.raises(app.UserError, match="api_key_cmd"):
        app.choose(cfg, store, app.ReviewOptions(engine="managed", auto=True))  # no silent fallback for managed


def test_runner_gets_the_key_only_for_api(env, store, monkeypatch):
    monkeypatch.setenv("STEWARD_ANTHROPIC_API_KEY", "sk-x")
    cfg = Config()
    _, plan = app.choose(cfg, store, app.ReviewOptions(engine="steward", billing="plan"))
    assert isinstance(app.make_runner("steward", plan, cfg, store), runner.SdkRunner)
    assert "ANTHROPIC_API_KEY" not in app.make_runner("steward", plan, cfg, store).extra_env
    _, api = app.choose(cfg, store, app.ReviewOptions(engine="steward", billing="api"))
    assert app.make_runner("steward", api, cfg, store).extra_env["ANTHROPIC_API_KEY"] == "sk-x"
    from steward.managed import ManagedRunner
    assert isinstance(app.make_runner("managed", api, cfg, store), ManagedRunner)
    # a token helper that fails must stop the review, even if it printed something
    bad = Config(managed_source="github", github_token_cmd="sh -c 'echo ghp_x; exit 1'")
    with pytest.raises(app.UserError, match="exited 1"):
        app.make_runner("managed", api, bad, store)


def test_api_review_is_recorded_and_key_never_written(env, remote, gh, capsys, monkeypatch):
    monkeypatch.setenv("STEWARD_ANTHROPIC_API_KEY", "sk-secret-value")
    rc, out, err = run_cli(capsys, ["acme/mono#7", "-q", "--light", "--billing", "api"], FakeRunner(), gh)
    assert rc == 0, err
    data = report_json(out)
    assert data["billing"] == "api" and data["engine"] == "steward"
    paths = Paths.from_env()
    for f in list(paths.reviews.iterdir()) + [paths.db]:
        assert b"sk-secret-value" not in f.read_bytes()
    assert "API credits (Console)" in err and "cap $2.00" in err
    rc, out, _ = run_cli(capsys, ["stats"], None, gh)
    assert "steward / api" in out and "API credits spent by steward this month" in out
    monkeypatch.delenv("STEWARD_ANTHROPIC_API_KEY")
    rc, _, err = run_cli(capsys, ["acme/mono#7", "-q", "--billing", "api"], FakeRunner(), gh)
    assert rc == 1 and "api_key_cmd" in err


def test_old_database_gets_new_columns(env):
    p = Paths.from_env()
    p.ensure()
    db = sqlite3.connect(p.db)
    db.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, generated TEXT, label TEXT, repo TEXT, number INTEGER, head TEXT,"
               " mode TEXT, status TEXT, reviewers TEXT, lines INTEGER, important INTEGER, nits INTEGER,"
               " pre_existing INTEGER, dropped INTEGER, cost_usd REAL, duration_ms INTEGER, model TEXT, report TEXT)")
    db.commit()
    db.close()
    s = Store(p.db)
    cols = {r[1] for r in s.db.execute("PRAGMA table_info(runs)")}
    assert {"engine", "billing"} <= cols
    s.close()


# --------------------------------------------------------------------------- code-review engine
CR = {"file": "packages/api/src/a.ts", "line": 3, "severity": "important",
      "summary": "The loop skips the last item. It happens at line 3 when n is 1. Fix: use i < n",
      "failure_scenario": "n = 1 -> nothing processed"}


def test_code_review_engine(env, remote, gh, capsys):
    fr = FakeRunner(outputs={"code-review": [CR, dict(CR, file="/etc/passwd")]})
    rc, out, err = run_cli(capsys, ["acme/mono#7", "-q", "--engine", "code-review"], fr, gh)
    assert rc == 0, err
    spec = fr.specs[0]
    assert spec.name == "code-review" and spec.preset and spec.allow_git
    assert re.fullmatch(r"/code-review high [0-9a-f]{40}\.\.\.[0-9a-f]{40}", spec.prompt)
    assert spec.schema is None  # the skill returns a JSON array as text; steward validates it with CodeReviewOutput
    assert [s.name for s in fr.specs] == ["code-review", "verifier"]  # /code-review does not verify; steward does
    data = report_json(out)
    f = data["findings"][0]
    assert data["engine"] == "code-review" and f["source"] == "code-review" and f["verdict"] == "CONFIRMED"
    assert f["short_summary"] == "The loop skips the last item" and f["anchorable"]
    assert any("unsafe" in d["reason"] for d in data["dropped"])


def test_code_review_without_verify(env, remote, gh, capsys, monkeypatch):
    monkeypatch.setenv("STEWARD_VERIFY", "false")
    fr = FakeRunner(outputs={"code-review": [CR]})
    _, out, _ = run_cli(capsys, ["acme/mono#7", "-q", "--engine", "code-review"], fr, gh)
    data = report_json(out)
    assert [s.name for s in fr.specs] == ["code-review"]
    assert data["findings"][0]["verdict"] == "PLAUSIBLE" and data["findings"][0]["label"] == "question (non-blocking)"


@pytest.mark.parametrize(("cmd", "ok"), [
    ("git diff abc...def", True), ("git show def:src/a.ts", True), ("git grep -n retry def -- src", True),
    ("git log --oneline -5", True), ("git diff --stat HEAD~1", True), ("git grep -n 'a b' def -- '*.ts'", True),
    ("git diff --no-index /etc/hostname /dev/null", False), ("git diff --output=/tmp/x", False),
    ("git grep -O vim foo", False), ("git grep --open-files-in-pager=sh foo", False), ("git -C / log", False),
    ("git -c core.pager=sh log", False), ("git fetch origin", False), ("git checkout main", False),
    ("cat ~/.ssh/id_ed25519", False), ("git log; cat /etc/passwd", False), ("git log $(cat /etc/passwd)", False),
    ("git log | sh", False), ("GIT_PAGER=sh git log", False), ("git show HEAD > /tmp/x", False),
    ("git diff /etc/hostname", False), ("git log -- ../../etc", False), ("ls", False),
    ("git grep --open-files-in-p=sh -e x", False), ("git grep --open=sh x", False), ("git grep -iOsh x", False),
    ("git blame --contents=/etc/hosts a.txt", False), ("git grep -f/etc/hosts", False),
    ("git blame -S../outside a.txt", False), ("git ls-files --exclude-from=/etc/hosts", False),
    ("git diff --stat=80 HEAD~1", True), ("git log --format=%H -- src/a.ts", True),
    ("git blame --contents .pr-review/../../../etc/hosts a.txt", False), ("git blame -S x a.txt", False),
    ("git grep -n -f pats foo", False), ("git log -S needle", True), ("git diff abc...def -- src", True),
    ("git diff --diff-filter=A HEAD~1", False), ("git ls-files -X x", False), ("git show --textconv HEAD:a", False),
    ("git log --since=2.weeks --author me", True), ("git blame -L 10,20 -w src/a.ts", True),
    ("git diff -U0 abc def", True), ("git grep -nw -e retry -A3 def", True), ("git grep -niOsh x", False),
])
def test_git_guard(tmp_path, cmd, ok):
    assert (runner.check_git(cmd, str(tmp_path), str(tmp_path)) == "") is ok, cmd


def test_branch_rejects_cloud_engines(env, remote, gh, capsys, monkeypatch):
    monkeypatch.chdir(remote["src"])
    rc, _, err = run_cli(capsys, ["branch", "-q", "--engine", "managed"], FakeRunner(), gh)
    assert rc == 1 and "pull requests" in err


# --------------------------------------------------------------------------- managed engine
def test_managed_engine_through_the_real_anthropic_sdk(env, remote, gh, capsys, monkeypatch):
    seen_messages: list[str] = []

    def script(agent, session, text):
        seen_messages.append(text)
        system = agent.get("system", "")
        if "verification step" in system:
            ids = re.findall(r'"id": "([a-z]+-\d+)"', text)
            return {"verdicts": [{"id": i, "verdict": "CONFIRMED", "confidence": 93, "note": "traced"} for i in ids]}
        if "Your focus: correctness" in system:
            return {"findings": [FINDING_A]}
        return {"findings": []}

    server = mock_managed.start(script)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", mock_managed.url(server))
    monkeypatch.setenv("STEWARD_ANTHROPIC_API_KEY", "sk-ant-test-managed")
    monkeypatch.setenv("STEWARD_MODEL", "opus")  # Claude Code aliases, as in a real config: the API takes only full IDs
    monkeypatch.setenv("STEWARD_VERIFIER_MODEL", "fable")
    rc, out, err = run_cli(capsys, ["acme/mono#7", "-q", "--light", "--engine", "managed"], None, gh)
    assert rc == 0, err
    data = report_json(out)
    assert data["engine"] == "managed" and data["billing"] == "api" and data["status"] == "ok", data["warnings"]
    assert [f["short_summary"] for f in data["findings"]] == ["off by one"] and data["findings"][0]["anchorable"]
    assert abs(data["cost_usd"] - 3 * 0.37) < 1e-6  # list cost of each session ("37" cents), read back from the API
    full_ids = {"correctness": "claude-opus-5-5", "security": "claude-opus-5-5", "verifier": "claude-fable-5-2"}
    assert {s["name"]: s["model"] for s in data["stages"]} == full_ids
    assert data["model"] == "claude-opus-5-5"  # the finders' model as it ran, not the configured alias
    assert "\nmodel: claude-opus-5-5\n" in Path(out.split("REPORT: ")[-1].strip()).read_text()
    posts = [(p, b, {k.lower(): v for k, v in h.items()}) for m, p, b, h in server.log if m == "POST"]
    assert all(h.get("x-api-key") == "sk-ant-test-managed" or h.get("authorization") == "Bearer sk-ant-test-managed"
               for _, _, h in posts)
    assert any("managed-agents-2026-04-01" in h.get("anthropic-beta", "") for _, _, h in posts)
    env_body = next(b for p, b, _ in posts if p == "/v1/environments")
    assert env_body["config"]["networking"] == {"type": "limited", "allowed_hosts": [], "allow_package_managers": False,
                                                "allow_mcp_servers": False}
    agents = [b for p, b, _ in posts if p == "/v1/agents"]
    assert len(agents) == 3  # correctness, security, verifier
    assert sorted(a["model"] for a in agents if "verification step" not in a["system"]) == ["claude-opus-5-5"] * 2
    assert [a["model"] for a in agents if "verification step" in a["system"]] == ["claude-fable-5-2"]
    for a in agents:
        toolset, report_tool = a["tools"]
        assert toolset["default_config"] == {"enabled": False}
        # bash only inside the no-network sandbox (to unpack and search); no write, edit or web tools
        assert {c["name"] for c in toolset["configs"] if c["enabled"]} == {"read", "grep", "glob", "bash"}
        assert report_tool["type"] == "custom" and report_tool["name"] == "report" and report_tool["input_schema"]["type"] == "object"
        assert a["system"].startswith("## Sandbox layout (managed run)")
    sessions = [b for p, b, _ in posts if p == "/v1/sessions"]
    assert len(sessions) == 3
    resources = sessions[0]["resources"]
    assert all(r["type"] == "file" for r in resources)  # code is uploaded: no GitHub token in the sandbox
    mounts = {r["mount_path"] for r in resources}
    assert "/mnt/session/uploads/repo.tar.gz" in mounts
    assert "/mnt/session/uploads/review/context.md" in mounts and "/mnt/session/uploads/review/rules/REVIEW.md.txt" in mounts
    assert "tar -xzf /mnt/session/uploads/repo.tar.gz" in agents[0]["system"]
    def cap(cents):
        return {"type": "limit", "max_list_cost": {"amount": cents, "currency": "USD"}}
    # the $2 per-review cap: 0.75 of it split across the 2 finders, 0.25 for the verifier; whole cents
    assert {s["metadata"]["stage"]: s["budget"] for s in sessions} == {
        "correctness": cap("75"), "security": cap("75"), "verifier": cap("50")}
    assert len(server.acks) == 3 and all(a["type"] == "user.custom_tool_result" for a in server.acks)
    assert all(s["archived"] for s in server.sessions.values())  # every session archived
    assert server.files == set()  # every uploaded file deleted
    uploads = sum(1 for _, p, _, _ in server.log if p == "/v1/files")
    assert uploads == len(mounts)  # uploaded once per review, mounted in every stage
    # second review reuses the cached environment and agents
    run_cli(capsys, ["acme/mono#7", "-q", "--light", "--engine", "managed"], None, gh)
    assert sum(1 for _, p, _, _ in server.log if p == "/v1/environments") == 1
    assert sum(1 for _, p, _, _ in server.log if p == "/v1/agents") == 3
    # repo rules travel in the session message, never in the persistent agent
    assert all("BASE RULES" not in a["system"] for a in server.agents.values())
    assert all("BASE RULES" in m for m in seen_messages)
    rc, out, _ = run_cli(capsys, ["managed", "cleanup"], None, gh)
    assert rc == 0 and "archived 3" in out and sorted(server.archived_agents) == sorted(server.agents)


def test_managed_agents_carry_effort(env, remote, gh, capsys, monkeypatch):
    def script(agent, session, text):
        if "verification step" in agent.get("system", ""):
            ids = re.findall(r'"id": "([a-z]+-\d+)"', text)
            return {"verdicts": [{"id": i, "verdict": "CONFIRMED", "confidence": 93, "note": "traced"} for i in ids]}
        return {"findings": [FINDING_A] if "Your focus: correctness" in agent.get("system", "") else []}

    server = mock_managed.start(script)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", mock_managed.url(server))
    monkeypatch.setenv("STEWARD_ANTHROPIC_API_KEY", "sk-ant-test-managed")
    monkeypatch.setenv("STEWARD_MODEL", "opus")
    monkeypatch.setenv("STEWARD_VERIFIER_MODEL", "fable")
    monkeypatch.setenv("STEWARD_VERIFIER_EFFORT", "max")

    def review(effort: str) -> int:
        """Run one review at this finder effort; return how many agents exist."""
        monkeypatch.setenv("STEWARD_EFFORT", effort)
        rc, _, err = run_cli(capsys, ["acme/mono#7", "-q", "--light", "--engine", "managed"], None, gh)
        assert rc == 0, err
        return sum(1 for _, p, _, _ in server.log if p == "/v1/agents")

    assert review("high") == 3
    finders = [a["model"] for a in server.agents.values() if "verification step" not in a["system"]]
    verifiers = [a["model"] for a in server.agents.values() if "verification step" in a["system"]]
    assert finders == [{"id": "claude-opus-5-5", "effort": "high"}] * 2
    assert verifiers == [{"id": "claude-fable-5-2", "effort": "max"}]
    assert review("low") == 5  # effort is in the agent cache key: two new finders; the verifier's agent is reused
    assert review("low") == 5


def test_managed_stage_without_report_fails_cleanly(env, remote, gh, capsys, monkeypatch):
    server = mock_managed.start(lambda agent, session, text: None)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", mock_managed.url(server))
    monkeypatch.setenv("STEWARD_ANTHROPIC_API_KEY", "sk-ant-test-managed")
    rc, out, err = run_cli(capsys, ["acme/mono#7", "-q", "--light", "--engine", "managed"], None, gh)
    data = report_json(out)
    assert rc == 1 and data["status"] == "failed"
    assert any("without calling report" in w for w in data["warnings"])
    assert all(s["archived"] for s in server.sessions.values()) and server.files == set()


def test_managed_stage_that_never_started_costs_nothing(env, remote, gh, capsys, monkeypatch, store):
    server = mock_managed.start(lambda agent, session, text: {"findings": []})
    monkeypatch.setenv("ANTHROPIC_BASE_URL", mock_managed.url(server))
    monkeypatch.setenv("STEWARD_ANTHROPIC_API_KEY", "sk-ant-test-managed")
    monkeypatch.setenv("STEWARD_MODEL", "claude-unknown-1")  # agents.create answers 400: no session ever exists
    rc, out, _ = run_cli(capsys, ["acme/mono#7", "-q", "--light", "--engine", "managed"], None, gh)
    data = report_json(out)
    assert rc == 1 and data["status"] == "failed" and not server.sessions
    assert data["cost_usd"] == 0 and billing.month_to_date(store) == 0


@pytest.mark.parametrize(("answer", "list_cost", "status", "stage_cost"), [
    (None, "0", "idle", 0.0),  # failed, and the stopped session reported $0
    (None, "0", "running", 0.75),  # failed, still running: a snapshot, not the final cost
    (None, None, "idle", 0.75),  # failed, no cost reported
    ({"findings": []}, "37", "running", 0.75),  # answered, but the session has not stopped (a timeout after report)
    ({"findings": []}, None, "idle", 0.75),  # answered, stopped, no cost reported
    ({"findings": []}, "-5", "idle", 0.75),  # answered, stopped, a cost the contract forbids
])
def test_managed_stage_cost(env, remote, gh, capsys, monkeypatch, answer, list_cost, status, stage_cost):
    server = mock_managed.start(lambda agent, session, text: answer)  # None: the agent never calls report
    server.list_cost, server.status = list_cost, status
    monkeypatch.setenv("ANTHROPIC_BASE_URL", mock_managed.url(server))
    monkeypatch.setenv("STEWARD_ANTHROPIC_API_KEY", "sk-ant-test-managed")
    _, out, _ = run_cli(capsys, ["acme/mono#7", "-q", "--light", "--engine", "managed"], None, gh)
    data = report_json(out)
    assert data["status"] == ("failed" if answer is None else "ok") and len(server.sessions) == 2
    assert [s["cost_usd"] for s in data["stages"]] == [stage_cost] * 2  # $2 cap: 0.75 of it over 2 finders


def test_repo_tarball_excludes_git_staging_and_links(tmp_path):
    import io
    import tarfile

    from steward.managed import repo_tarball
    (tmp_path / ".git").write_text("gitdir: elsewhere")
    (tmp_path / ".pr-review").mkdir()
    (tmp_path / ".pr-review/context.md").write_text("x")
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.py").write_text("print(1)")
    os.symlink("/etc/passwd", tmp_path / "src/link")
    with tarfile.open(fileobj=io.BytesIO(repo_tarball(tmp_path)), mode="r:gz") as tar:
        assert tar.getnames() == ["src/a.py"]


def test_managed_github_source(env, remote, gh, capsys, monkeypatch, tmp_path):
    server = mock_managed.start(lambda agent, session, text: {"findings": []})
    monkeypatch.setenv("ANTHROPIC_BASE_URL", mock_managed.url(server))
    monkeypatch.setenv("STEWARD_ANTHROPIC_API_KEY", "sk-ant-test-managed")
    monkeypatch.setenv("STEWARD_MANAGED_SOURCE", "github")
    tok = tmp_path / "tok"
    tok.write_text("#!/bin/sh\necho github_pat_readonly\n")
    tok.chmod(0o755)
    monkeypatch.setenv("STEWARD_GITHUB_TOKEN_CMD", str(tok))
    rc, out, err = run_cli(capsys, ["acme/mono#7", "-q", "--light", "--engine", "managed"], None, gh)
    assert rc == 0, err
    s = next(b for m, p, b, _ in server.log if m == "POST" and p == "/v1/sessions")
    assert s["resources"][0] == {"type": "github_repository", "url": "https://github.com/acme/mono",
                                 "checkout": {"type": "commit", "sha": remote["head"]}, "mount_path": "/tmp/pr",
                                 "authorization_token": "github_pat_readonly"}
    assert "/mnt/session/uploads/repo.tar.gz" not in {r.get("mount_path") for r in s["resources"]}


# claude-<family>-<major>[-<minor>][-<yyyymmdd>]. Reading family and version from an ID is deliberate and test-only:
# it is how the SDK's model list can say that a newer model exists.
MODEL_ID = re.compile(r"^claude-(?P<family>[a-z]+)-(?P<major>\d+)(?:-(?P<minor>\d{1,2}))?(?:-\d{8})?$")


def model_version(model_id: str) -> tuple[str, tuple[int, int]]:
    m = MODEL_ID.match(model_id)
    assert m, f"{model_id} does not parse as claude-<family>-<major>[-<minor>][-<date>]"
    return m["family"], (int(m["major"]), int(m["minor"] or 0))


def test_model_ids_are_the_sdks_newest():
    """Each alias maps to an ID the pinned SDK lists for Managed Agents, and to the newest of its family there, so an
    SDK upgrade that adds a newer model to a mapped family fails here until MODEL_IDS moves."""
    from steward.managed import MODEL_IDS

    sdk = mock_managed.SDK_MODEL_IDS
    assert sdk  # the SDK's type still has the shape SDK_MODEL_IDS reads
    for alias, pinned in MODEL_IDS.items():
        assert pinned in sdk, f"MODEL_IDS[{alias!r}] is {pinned}, which the SDK does not list"
        assert model_version(pinned)[0] == alias, pinned
        listed = {i: model_version(i)[1] for i in sdk if i.startswith(f"claude-{alias}-")}
        newest = max(listed, key=listed.__getitem__)
        assert model_version(pinned)[1] >= listed[newest], f"MODEL_IDS[{alias!r}] is {pinned}; the SDK lists {newest}"


@pytest.mark.parametrize(("amount", "currency", "usd"), [
    ("37", "USD", 0.37),
    ("0", "USD", 0.0),
    *((bad, "USD", None) for bad in ("-5", "1.5", " 37", "abc", "", "007", "00", "٣٧", 37)),  # not "integer, no leading zeros"
    ("37", "EUR", None),  # the mock always reports USD, so only this table covers currency
    (None, None, None),  # no list_cost
])
def test_list_cost_reads_only_whole_us_cents(amount, currency, usd):
    from steward.managed import usd_from_cents
    assert usd_from_cents(amount, currency) == usd


@pytest.mark.parametrize(("usd", "cents"), [(0.75, "75"), (0.375, "37"), (0.004, "1")])
def test_budget_is_whole_cents_rounded_down_and_at_least_one(usd, cents):
    from steward.managed import budget_cents
    assert budget_cents(usd) == cents


def test_prompts_are_verbatim_except_the_bundled_skill(tmp_path):
    spec = runner.StageSpec("s", "sys", "p", {"type": "object"}, tmp_path, "m", 1, 1)
    assert runner.build_options(spec, lambda *a: {}).verbatim_prompts is True
    spec.preset, spec.schema = True, None
    assert runner.build_options(spec, lambda *a: {}).verbatim_prompts is False


@pytest.mark.parametrize(("reported", "at_risk", "cost"), [
    (0.1, 0.5, 0.1),  # the service's figure wins
    (0.0, 0.5, 0.0),  # a reported $0 is a cost, not a missing one
    (None, 0.5, 0.5),  # started, never reported: count the whole budget
    (None, None, 0.0),  # never started, or no budget
])
def test_stage_cost(reported, at_risk, cost):
    assert runner.stage_cost(reported, at_risk) == cost
