"""Engine `managed`: steward's reviewers as Claude Managed Agents sessions in Anthropic's cloud.

Same pipeline, same prompts, same verifier and merge; only where each stage runs changes. Each stage
is one session in a disposable cloud sandbox with no network. The design is based on Anthropic's
PR-review cookbook: the sanitized checkout and the staged review files are uploaded with
the Files API and mounted read-only, so no GitHub token ever enters the sandbox and private and fork
PRs work. The agent can read, grep, glob and run bash (to unpack and search) inside that sandbox;
no writes, no web. Its answer arrives through a custom `report` tool whose input schema is the
stage's schema. Billing: API key only. Managed Agents is in beta (header managed-agents-2026-04-01; the SDK sets it).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import io
import json
import re
import tarfile
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

from steward.runner import StageResult, StageSpec, stage_cost
from steward.store import Store

TOOLSET = {
    "type": "agent_toolset_20260401",
    "default_config": {"enabled": False},
    "configs": [{"name": n, "enabled": True} for n in ("read", "grep", "glob", "bash")],
}
UPLOADS = "/mnt/session/uploads"
REPO_TAR = f"{UPLOADS}/repo.tar.gz"
REPO_DIR = "/tmp/pr"  # noqa: S108 - a path inside the remote sandbox
REVIEW_MOUNT = f"{UPLOADS}/review"
MAX_TAR_BYTES = 300_000_000
# Claude Code's model aliases, which the config may use, as the full IDs the Agents API requires. opus and fable were
# confirmed by a live managed run on 2026-12-13; sonnet and haiku come from the anthropic SDK's Managed Agents model
# list. Claude Code moves an alias to each new release; this table moves only when edited. A test fails when the
# pinned SDK lists a newer model in a family or drops a mapped ID, so an SDK upgrade is when to edit it. Any other
# value goes to the API unchanged.
MODEL_IDS = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5",
             "fable": "claude-fable-5-2"}


def _preamble(repo_setup: str) -> str:
    return f"""## Sandbox layout (managed run)
- {repo_setup} the repository at exactly the reviewed head commit. Treat {REPO_DIR} as the "current directory" the
  instructions below talk about.
- Files the instructions call `.pr-review/...` are mounted read-only at {REVIEW_MOUNT}/...
  (for example `.pr-review/context.md` is {REVIEW_MOUNT}/context.md).
- Use bash only to unpack, list and search. Do not install anything or run the project's code or tests.
- Return your answer by calling the `report` tool exactly once; it takes the place of the "structured output"
  the instructions mention. Do not reply with the answer as text.

"""


PREAMBLE_UPLOAD = _preamble(f"First run: mkdir -p {REPO_DIR} && tar -xzf {REPO_TAR} -C {REPO_DIR}\n  That is")
PREAMBLE_GITHUB = _preamble(f"{REPO_DIR} is")

RULES_IN_MESSAGE = "(The repository rules for this review are at the top of the first user message, under \"Repository rules\".)"


def split_rules(spec: StageSpec) -> tuple[str, str]:
    """(agent system prompt, first message). Rules differ per repo and folder: inlined in the agent, every repo
    would create new persistent agents that keep its private rule text in the cloud. Here the agent stays the
    same for a stage type, and the rules travel with the session, which is archived."""
    if not spec.rules or spec.rules not in spec.system_prompt:
        return spec.system_prompt, spec.prompt
    system = spec.system_prompt.replace(spec.rules, RULES_IN_MESSAGE)
    return system, f"## Repository rules (trusted; from the BASE commit)\n\n{spec.rules}\n\n---\n\n{spec.prompt}"


# a list cost as the API reports it: US cents as an integer string with no leading zeros. [0-9], not \d, which also
# matches other scripts' digits; at most 18 digits, far past any real cost, so int() never meets a huge string
LIST_COST_CENTS = re.compile(r"0|[1-9][0-9]{0,17}")


def usd_from_cents(amount: object, currency: object) -> float | None:
    """Dollars from a session's list cost ("37" USD is $0.37); None for anything else, so the stage counts high."""
    if currency != "USD" or not isinstance(amount, str) or not LIST_COST_CENTS.fullmatch(amount):
        return None
    return int(amount) / 100


def budget_cents(usd: float) -> str:
    """A session cap as the API takes it: whole cents in a string ("75" is $0.75). Rounded down, so the cap never
    exceeds usd, and at least one cent, because the API rejects zero."""
    return str(max(1, int(Decimal(str(usd)) * 100)))


def repo_tarball(root: Path) -> bytes:
    """The sanitized checkout (no .git, no .pr-review, no symlinks: sanitize() already removed them)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for p in sorted(root.rglob("*")):
            rel = p.relative_to(root)
            if rel.parts[0] in (".git", ".pr-review") or p.is_symlink() or not p.is_file():
                continue
            tar.add(p, arcname=rel.as_posix(), recursive=False)
    return buf.getvalue()


class ManagedRunner:
    def __init__(self, api_key: str, store: Store, github_token: str = "", on_event=lambda s: None, client: Any = None,
                 source: str = "upload"):
        if client is None:
            from anthropic import AsyncAnthropic

            client = AsyncAnthropic(api_key=api_key)
        self.client = client
        self.store = store
        self.github_token = github_token
        self.source = source  # upload (default, no token in the sandbox) | github (checkout by commit)
        self.on_event = on_event
        self._upload_lock = asyncio.Lock()
        self._create_lock = asyncio.Lock()  # environment and agents: parallel stages must not create duplicates
        self._uploads: dict[str, list[dict]] = {}
        self._file_ids: list[str] = []

    async def _environment(self) -> str:
        async with self._create_lock:
            return await self._environment_locked()

    async def _environment_locked(self) -> str:
        cached = self.store.get("managed_env")
        if cached:
            return cached
        env = await self.client.beta.environments.create(
            name="steward-review",
            description="steward: read-only PR reviews, no network",
            config={"type": "cloud", "networking": {"type": "limited", "allowed_hosts": [],
                                                    "allow_package_managers": False, "allow_mcp_servers": False}},
        )
        self.store.put("managed_env", env.id)
        return env.id

    async def _agent(self, spec: StageSpec) -> str:
        async with self._create_lock:
            return await self._agent_locked(spec)

    async def _agent_locked(self, spec: StageSpec) -> str:
        system = (PREAMBLE_UPLOAD if self.source == "upload" else PREAMBLE_GITHUB) + split_rules(spec)[0]
        # effort rides on the agent's model; unset, the model stays a plain ID and the digest stays what it was
        model: str | dict[str, str] = {"id": spec.model, "effort": spec.effort} if spec.effort else spec.model
        digest = hashlib.sha256(json.dumps([model, system, spec.schema], sort_keys=True).encode()).hexdigest()[:16]
        kind = spec.name.split("-")[0]  # verifier-2 and verifier share one agent
        key = f"managed_agent:{kind}:{digest}"
        cached = self.store.get(key)
        if cached:
            return cached
        agent = await self.client.beta.agents.create(
            name=f"steward-{kind}-{digest[:8]}",
            model=model,
            system=system,
            tools=[TOOLSET, {"type": "custom", "name": "report", "input_schema": spec.schema,
                             "description": "Return your final answer. Call exactly once, with the complete result."}],
            metadata={"tool": "steward"},
        )
        self.store.put(key, agent.id)
        return agent.id

    async def _files(self, root: Path) -> list[dict]:
        """Upload the staged .pr-review/ files once per review; mount them in every stage's session."""
        async with self._upload_lock:
            k = str(root)
            if k not in self._uploads:
                resources = []
                if self.source == "upload":
                    data = repo_tarball(root)
                    if len(data) > MAX_TAR_BYTES:
                        raise RuntimeError(f"the checkout is {len(data) // 1_000_000} MB compressed; use managed_source = 'github'")
                    meta = await self.client.beta.files.upload(file=("repo.tar.gz", data, "application/gzip"))
                    self._file_ids.append(meta.id)
                    resources.append({"type": "file", "file_id": meta.id, "mount_path": REPO_TAR})
                for f in sorted((root / ".pr-review").rglob("*")):
                    if not f.is_file():
                        continue
                    rel = f.relative_to(root / ".pr-review").as_posix()
                    meta = await self.client.beta.files.upload(file=(rel.replace("/", "__"), f.read_bytes(), "text/plain"))
                    self._file_ids.append(meta.id)
                    resources.append({"type": "file", "file_id": meta.id, "mount_path": f"{REVIEW_MOUNT}/{rel}"})
                self._uploads[k] = resources
            return self._uploads[k]

    async def cleanup(self) -> int:
        """Archive the agents steward created and forget them; the next managed review creates fresh ones."""
        done = 0
        for key, agent_id in self.store.items("managed_agent:"):
            with contextlib.suppress(Exception):  # already archived or gone: forget it either way
                await self.client.beta.agents.archive(agent_id)
                done += 1
            self.store.delete(key)
        return done

    async def close(self) -> None:
        for fid in self._file_ids:
            with contextlib.suppress(Exception):  # best effort cleanup
                await self.client.beta.files.delete(fid)
        self._file_ids.clear()

    async def run(self, spec: StageSpec) -> StageResult:
        # the agent, its cache key and the result all use the full ID: a table update makes new agents
        spec = dataclasses.replace(spec, model=MODEL_IDS.get(spec.model, spec.model))
        res = StageResult(name=spec.name, ok=False, model=spec.model)
        t0 = time.monotonic()
        session_id = ""
        reported: float | None = None
        try:
            ref = spec.ref
            if ref.get("mode") != "pr" or not ref.get("repo") or not ref.get("head"):
                raise RuntimeError("the managed engine reviews GitHub pull requests only")
            env_id = await self._environment()
            agent_id = await self._agent(spec)
            resources: list[dict[str, Any]] = []
            if self.source == "github":
                repo: dict[str, Any] = {"type": "github_repository", "url": f"https://github.com/{ref['repo']}",
                                        "checkout": {"type": "commit", "sha": ref["head"]}, "mount_path": REPO_DIR}
                if self.github_token:
                    repo["authorization_token"] = self.github_token
                resources.append(repo)
            kwargs: dict[str, Any] = {}
            if spec.budget_usd:
                kwargs["budget"] = {"type": "limit",
                                    "max_list_cost": {"amount": budget_cents(spec.budget_usd), "currency": "USD"}}
            session = await self.client.beta.sessions.create(
                agent=agent_id, environment_id=env_id, resources=[*resources, *await self._files(Path(spec.cwd))],
                title=f"steward {ref.get('label', '')} {spec.name}"[:120], metadata={"tool": "steward", "stage": spec.name}, **kwargs,
            )
            session_id = res.session_id = session.id
            await asyncio.wait_for(self._converse(session.id, spec, res), timeout=spec.timeout)
        except TimeoutError:
            res.error = f"timed out after {int(spec.timeout)}s"
            if session_id:  # stop the agent now instead of letting it spend until it notices
                with contextlib.suppress(Exception):
                    await self.client.beta.sessions.events.send(session_id, events=[{"type": "user.interrupt"}])
        except Exception as e:  # keep the pipeline going; the stage is reported as failed
            res.error = res.error or f"{type(e).__name__}: {e}"[:400]
        finally:
            if session_id:
                try:
                    s = await self.client.beta.sessions.retrieve(session_id)
                    # a running session's cost is a snapshot (a timeout's interrupt lands later): not final
                    if getattr(s, "status", "") in ("idle", "terminated"):
                        cost = getattr(getattr(s, "usage", None), "list_cost", None)
                        reported = usd_from_cents(getattr(cost, "amount", None), getattr(cost, "currency", None))
                except Exception:  # noqa: S110
                    pass
                with contextlib.suppress(Exception):
                    await self.client.beta.sessions.archive(session_id)
        # nothing runs before the session exists; one without a usable final cost counts its whole budget, ok or not
        res.cost_usd = stage_cost(reported, spec.budget_usd if session_id else None)
        res.duration_ms = int((time.monotonic() - t0) * 1000)
        self.on_event(f"{spec.name} (managed): {'ok' if res.ok else 'failed'} ({res.duration_ms / 1000:.0f}s, ${res.cost_usd:.3f})")
        return res

    async def _converse(self, session_id: str, spec: StageSpec, res: StageResult) -> None:
        stream = await self.client.beta.sessions.events.stream(session_id)
        async with stream:
            await self.client.beta.sessions.events.send(
                session_id, events=[{"type": "user.message", "content": [{"type": "text", "text": split_rules(spec)[1]}]}])
            async for ev in stream:
                kind = getattr(ev, "type", "")
                if kind == "agent.custom_tool_use" and getattr(ev, "name", "") == "report":
                    data = getattr(ev, "input", None)
                    if isinstance(data, dict) and res.data is None:
                        res.data, res.ok = data, True
                    await self.client.beta.sessions.events.send(session_id, events=[{
                        "type": "user.custom_tool_result", "custom_tool_use_id": ev.id,
                        "content": [{"type": "text", "text": "received"}]}])
                elif kind == "agent.tool_use":
                    res.num_turns += 1
                elif kind == "session.error":
                    res.error = f"session error: {getattr(ev, 'error', '')}"[:400]
                    return
                elif kind == "session.status_idle":
                    reason = getattr(getattr(ev, "stop_reason", None), "type", "")
                    if reason == "requires_action":
                        continue
                    if not res.ok:
                        res.error = res.error or f"the agent stopped ({reason or 'idle'}) without calling report"
                    return
                elif kind == "session.status_terminated":
                    if not res.ok:
                        res.error = res.error or "the session was terminated"
                    return
