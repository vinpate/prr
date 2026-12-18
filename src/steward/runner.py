"""Run one Claude stage through the Agent SDK: read-only tools, enforced schema, path guard, cost.

Safety model for each stage (verified against the real Claude Code binary, see tests/test_cli_real.py):
- setting_sources=[]: no user/project/local settings, CLAUDE.md, hooks, skills or agents load.
- tools=[Read, Grep, Glob] and no allow rules + permission_mode="dontAsk": reads inside the
  checkout are allowed by Claude Code's defaults, everything else is denied without a prompt.
  (A bare "Read" allow rule would let it read any file on the machine.)
- A PreToolUse hook also denies any tool other than Read/Grep/Glob/StructuredOutput and any path
  that resolves outside the checkout.
- No MCP servers: strict MCP config, claude.ai connectors and auto memory switched off.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

ALLOWED_TOOLS = ("Read", "Grep", "Glob")
HOOK_PASS = {*ALLOWED_TOOLS, "StructuredOutput"}
DENIED_TOOLS = ["Bash", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch", "Agent", "Task", "Skill", "Workflow"]


@dataclass(frozen=True)
class GitOpts:
    """The options one git subcommand may take. Anything else is refused: git has hundreds of options and
    accepts abbreviations of them, so naming the dangerous ones (--open-files-in-pager, --contents, -f) never
    stays complete."""

    long: frozenset[str] = frozenset()  # exact names; a value may follow after '=' or as the next word
    flags: str = ""  # short options without a value; may be clustered (-nw)
    valued: str = ""  # short options with a value, glued (-U5) or as the next word (-e foo)
    counts: bool = False  # -<n> as a count (git log -5)


_LOG_LONG = {"--oneline", "--format", "--pretty", "--stat", "--name-only", "--name-status", "--patch", "--follow",
             "--since", "--until", "--after", "--before", "--author", "--max-count", "--reverse", "--first-parent",
             "--no-merges", "--merges", "--graph", "--decorate", "--abbrev-commit", "--date", "--no-patch"}
_DIFF_LONG = {"--stat", "--numstat", "--shortstat", "--name-only", "--name-status", "--unified", "--word-diff",
              "--format", "--pretty", "--no-patch", "--patch", "--cached", "--staged", "--merge-base",
              "--ignore-all-space", "--ignore-space-change", "--function-context", "--minimal"}
# git subcommands a reviewer may run (engine code-review reads the change through git)
SAFE_GIT_OPTS: dict[str, GitOpts] = {
    "diff": GitOpts(frozenset(_DIFF_LONG), "pwW", "U"),
    "show": GitOpts(frozenset(_DIFF_LONG | _LOG_LONG), "pwW", "U"),
    "log": GitOpts(frozenset(_LOG_LONG), "p", "nSGL", counts=True),
    "grep": GitOpts(frozenset({"--line-number", "--ignore-case", "--word-regexp", "--files-with-matches", "--count",
                               "--extended-regexp", "--fixed-strings", "--perl-regexp", "--after-context",
                               "--before-context", "--context", "--function-context", "--cached", "--all-match",
                               "--and", "--or", "--not", "--max-depth", "--heading", "--break", "--show-function",
                               "--full-name", "--invert-match", "--max-count"}), "niwlcEFPWhHvp", "eABCm"),
    "blame": GitOpts(frozenset({"--porcelain", "--line-porcelain", "--show-email", "--date"}), "wMCse", "L"),
    "ls-files": GitOpts(frozenset({"--cached", "--stage", "--full-name", "--error-unmatch"}), "cst"),
    "ls-tree": GitOpts(frozenset({"--name-only", "--name-status", "--full-tree", "--full-name", "--long",
                                  "--abbrev"}), "rtld"),
    "rev-parse": GitOpts(frozenset({"--verify", "--short", "--abbrev-ref", "--symbolic-full-name"}), "q"),
    "merge-base": GitOpts(frozenset({"--is-ancestor", "--fork-point", "--all", "--octopus"}), "a"),
    "rev-list": GitOpts(frozenset({"--count", "--max-count", "--first-parent", "--reverse", "--no-merges",
                                   "--left-right"}), "", "n", counts=True),
    "cat-file": GitOpts(frozenset(), "tsep"),
    "status": GitOpts(frozenset({"--short", "--porcelain", "--branch"}), "sb"),
    "describe": GitOpts(frozenset({"--tags", "--always", "--long", "--contains", "--abbrev"})),
    "shortlog": GitOpts(frozenset({"--summary", "--numbered", "--email"}), "sne"),
    "name-rev": GitOpts(frozenset({"--name-only", "--tags"})),
}
SAFE_GIT = tuple(SAFE_GIT_OPTS)
GIT_ALLOW_RULES = [f"Bash(git {c} *)" for c in SAFE_GIT] + [f"Bash(git {c})" for c in SAFE_GIT]
SHELL_META = set(";&|$`<>\\\n\r(){}")
SAFE_ENV = {
    "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS": "1",
}


@dataclass
class StageSpec:
    name: str
    system_prompt: str
    prompt: str
    schema: dict[str, Any] | None  # None: parse a JSON array from the final text into {"findings": [...]}
    cwd: Path
    model: str
    max_turns: int
    timeout: float
    budget_usd: float | None = None
    tools: tuple[str, ...] = ALLOWED_TOOLS
    allow_git: bool = False  # let Bash run read-only git commands (checked by the guard)
    preset: bool = False  # use Claude Code's own system prompt (needed by the bundled /code-review)
    ref: dict[str, Any] = field(default_factory=dict)  # repo, head, label: used by the managed runner
    rules: str = ""  # the trusted rule text inlined in system_prompt; the managed runner moves it to the message
    effort: str = ""  # empty = the model's default; the managed runner sends it on the agent's model


@dataclass
class StageResult:
    name: str
    ok: bool
    data: dict[str, Any] | None = None
    error: str = ""
    cost_usd: float = 0.0
    duration_ms: int = 0
    num_turns: int = 0
    session_id: str = ""
    denials: list[str] = field(default_factory=list)
    model: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if k != "data"}


def stage_cost(reported_usd: float | None, at_risk_usd: float | None) -> float:
    """The cost to log for one stage: what the service reported, even $0. With no report, `at_risk_usd`, the most
    the stage could have spent (its budget once it started, None before it did), so the monthly API cap errs high,
    never low."""
    return reported_usd if reported_usd is not None else (at_risk_usd or 0.0)


class Runner(Protocol):
    async def run(self, spec: StageSpec) -> StageResult: ...


def json_array(text: str) -> list | None:
    """The last JSON array in a reply (fenced or bare), as the bundled /code-review returns its findings."""
    blocks = re.findall(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.S) or re.findall(r"(\[\s*(?:\{.*?\}\s*,?\s*)*\])", text, re.S)
    for raw in reversed(blocks):
        try:
            v = json.loads(raw)
        except ValueError:
            continue
        if isinstance(v, list):
            return v
    return None


def _inside(root: str, path: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def check_git(command: str, real_root: str, cwd: str) -> str:
    """'' if `command` is one read-only git command that stays inside the checkout, else the reason."""
    if any(ch in SHELL_META for ch in command):
        return "shell syntax is not allowed; run one plain git command"
    if re.search(r"(^|[\s=:])~", command):  # tilde expansion (HEAD~1 is fine)
        return "home-relative paths are not allowed"
    try:
        argv = shlex.split(command)
    except ValueError:
        return "could not parse the command"
    if len(argv) < 2 or argv[0] != "git":
        return "only read-only git commands are available"
    if argv[1] not in SAFE_GIT:
        return f"git {argv[1]} is not allowed (allowed: {', '.join(SAFE_GIT)})"
    for a in argv[2:]:
        if bad := _unlisted_option(SAFE_GIT_OPTS[argv[1]], a):
            return f"git {argv[1]} option {bad} is not allowed (only listed read options are)"
        if any(not _inside(real_root, os.path.realpath(os.path.join(cwd, p))) for p in _path_candidates(a)):
            return "paths outside the checkout are not allowed"
    return ""


def _unlisted_option(opts: GitOpts, arg: str) -> str:
    """'' when `arg` is not an option or is one `opts` lists, else the offending option."""
    if not arg.startswith("-") or arg == "--":
        return ""
    if arg.startswith("--"):
        name = arg.split("=", 1)[0]
        return "" if name in opts.long else name
    if opts.counts and arg[1:].isdigit():
        return ""
    for c in arg[1:]:
        if c in opts.valued:
            return ""  # the rest of the word is its value; the path check sees it
        if c not in opts.flags:
            return f"-{c}"
    return "" if len(arg) > 1 else arg


def _path_candidates(arg: str) -> list[str]:
    """Every place a path can start in one argument: the whole word, after '=', or glued to a short option."""
    if not arg.startswith("-"):
        return [arg] if arg.startswith("/") or ".." in arg else []  # also a value given after its option
    return [arg[i:] for i in range(1, len(arg)) if arg[i] == "/" or arg.startswith("..", i)]


def make_path_guard(root: Path, log: list[str], allow_git: bool = False) -> Callable[..., Any]:
    """PreToolUse hook: allow only read tools, only inside `root` (after resolving symlinks).

    With allow_git, Bash may also run single read-only git commands (no shell syntax, no options
    that write, run programs or read outside the repository).
    """
    real_root = os.path.realpath(root)

    async def guard(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
        tool = str(input_data.get("tool_name") or "")
        ti = input_data.get("tool_input") or {}
        cwd = str(input_data.get("cwd") or real_root)
        reason = ""
        if tool == "Bash" and allow_git:
            reason = check_git(str(ti.get("command") or ""), real_root, cwd)
            if not _inside(real_root, os.path.realpath(cwd)):
                reason = reason or "commands must run inside the checkout"
        elif tool not in HOOK_PASS:
            reason = f"{tool} is not available in a read-only review"
        elif tool in ALLOWED_TOOLS:
            raw = ti.get("file_path") if tool == "Read" else ti.get("path")
            raw = str(raw) if raw else "."
            if raw.startswith("~"):
                reason = "home-relative paths are blocked"
            else:
                real = os.path.realpath(os.path.join(cwd, raw))
                if not _inside(real_root, real):
                    reason = "path is outside the checkout"
            for key in ("pattern", "glob") if tool in ("Glob", "Grep") else ():
                pat = str(ti.get(key) or "")
                if key == "pattern" and tool == "Grep":
                    continue  # a Grep pattern is a regex, not a path
                if pat.startswith(("/", "~")) or ".." in pat.split("/"):
                    reason = f"{key} must stay inside the checkout"
        if reason:
            log.append(f"{tool}: {reason}: {str(ti)[:160]}")
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": f"steward: {reason}",
                }
            }
        return {}

    return guard


def build_options(spec: StageSpec, guard: Callable[..., Any], extra_env: dict[str, str] | None = None) -> Any:
    from claude_agent_sdk import ClaudeAgentOptions, HookMatcher

    env = dict(SAFE_ENV)
    if spec.preset:
        # the bundled /code-review runs as a built-in agent; this switch would silently disable it
        env.pop("CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS")
    env.update(extra_env or {})
    tools = list(spec.tools)
    if spec.allow_git and "Bash" not in tools:
        tools.append("Bash")
    system: Any = spec.system_prompt
    if spec.preset:
        system = {"type": "preset", "preset": "claude_code", "append": spec.system_prompt}
    return ClaudeAgentOptions(
        cwd=str(spec.cwd),
        model=spec.model,
        effort=spec.effort or None,
        system_prompt=system,
        tools=tools,
        allowed_tools=list(GIT_ALLOW_RULES) if spec.allow_git else [],
        disallowed_tools=[t for t in DENIED_TOOLS if t not in tools],
        permission_mode="dontAsk",
        setting_sources=[],
        strict_mcp_config=True,
        mcp_servers={},
        max_turns=spec.max_turns,
        max_budget_usd=spec.budget_usd,
        output_format={"type": "json_schema", "schema": spec.schema} if spec.schema else None,
        hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[guard])]},
        env=env,
        # a skill that runs as a forked agent (the bundled /code-review) answers in the fork's own text
        forward_subagent_text=spec.schema is None,
        # prompts carry PR file names and model text: an @/path in them must not read a local file.
        # The bundled /code-review needs slash dispatch, and its prompt holds only two SHAs.
        verbatim_prompts=not spec.preset,
    )


class SdkRunner:
    """Real runner. Uses whatever login the Claude Code binary has (your Claude plan by default)."""

    def __init__(self, extra_env: dict[str, str] | None = None, on_event: Callable[[str], None] | None = None):
        self.extra_env = extra_env or {}
        self.on_event = on_event or (lambda s: None)

    async def run(self, spec: StageSpec) -> StageResult:
        from claude_agent_sdk import AssistantMessage, ResultMessage, query

        denials: list[str] = []
        guard = make_path_guard(spec.cwd, denials, allow_git=spec.allow_git)
        opts = build_options(spec, guard, self.extra_env)
        stderr_tail: list[str] = []

        def keep_stderr(line: str) -> None:
            stderr_tail.append(line)
            del stderr_tail[:-20]

        opts.stderr = keep_stderr
        res = StageResult(name=spec.name, ok=False, model=spec.model)
        t0 = time.monotonic()

        texts: list[str] = []
        reported: float | None = None
        saw_message = False  # Claude Code sends a message before its first model request (tests/test_cli_real.py)

        async def consume() -> None:
            nonlocal reported, saw_message
            async for msg in query(prompt=spec.prompt, options=opts):
                saw_message = True
                if isinstance(msg, AssistantMessage):
                    texts.extend(b.text for b in msg.content if hasattr(b, "text") and isinstance(b.text, str))
                if isinstance(msg, ResultMessage):
                    reported = msg.total_cost_usd
                    res.num_turns = int(msg.num_turns or 0)
                    res.session_id = msg.session_id or ""
                    res.duration_ms = int(msg.duration_ms or 0)
                    for d in msg.permission_denials or []:
                        name = d.get("tool_name") if isinstance(d, dict) else str(d)
                        denials.append(f"{name}: denied by Claude Code")
                    if msg.is_error or msg.subtype != "success":
                        detail = "; ".join(str(e) for e in (msg.errors or [])) or (msg.result or "")
                        res.error = f"{msg.subtype}: {detail}".strip()[:500]
                    elif isinstance(msg.structured_output, dict):
                        res.data = msg.structured_output
                        res.ok = True
                    elif spec.schema is None and (found := json_array("\n".join([*texts, msg.result or ""]))) is not None:
                        res.data, res.ok = {"findings": found}, True
                    else:
                        res.error = "the run ended without structured output" + (
                            f" (final text: {(msg.result or '')[:200]!r})" if msg.result else "")

        try:
            await asyncio.wait_for(consume(), timeout=spec.timeout)
        except TimeoutError:
            res.ok = False
            res.error = f"timed out after {int(spec.timeout)}s"
        except Exception as e:  # SDK raises after an error result; keep what we captured
            if not res.error:
                tail = " | ".join(stderr_tail[-3:])
                res.error = f"{type(e).__name__}: {e}"[:400] + (f" [{tail[:300]}]" if tail else "")
            res.ok = res.ok and res.data is not None
        res.cost_usd = stage_cost(reported, spec.budget_usd if saw_message and not res.ok else None)
        res.denials = denials
        if not res.duration_ms:
            res.duration_ms = int((time.monotonic() - t0) * 1000)
        self.on_event(f"{spec.name}: {'ok' if res.ok else 'failed'} ({res.duration_ms / 1000:.0f}s, ${res.cost_usd:.3f})")
        return res
