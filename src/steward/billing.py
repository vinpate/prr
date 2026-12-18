"""Where a review's tokens are paid from.

plan  Your Claude login. Uses your Claude Code usage limits. Default for reviews you start.
api   A Console API key, billed to its Console organization; never touches your Claude Code limits.
      Default for reviews the watcher starts on its own.

The key is never stored by steward: it comes from STEWARD_ANTHROPIC_API_KEY or from `api_key_cmd`, run
without a shell, and is passed only to the Claude processes of that review.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from steward.config import Config
from steward.store import Store


class BillingError(RuntimeError):
    pass


@dataclass
class Billing:
    name: str  # plan | api
    env: dict[str, str]  # extra environment for the Claude runs of this review
    budget_usd: float | None  # per-review cap (client-side estimate), split across stages
    api_key: str = ""
    note: str = ""  # why this mode was chosen over the one asked for, for the log
    label_override: str = ""

    @property
    def label(self) -> str:
        if self.label_override:
            return self.label_override
        return "Claude plan (Claude Code limits)" if self.name == "plan" else "API credits (Console)"


def run_secret_cmd(cmd: str, setting: str) -> str:
    """stdout of a configured command, run without a shell and with no terminal to prompt on."""
    try:
        p = subprocess.run(shlex.split(cmd), capture_output=True, text=True, timeout=30,
                           stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise BillingError(f"{setting} failed: {e}") from e
    if p.returncode != 0:
        raise BillingError(f"{setting} exited {p.returncode}: {p.stderr.strip()[:200]}")
    return p.stdout.strip()


def api_key(cfg: Config) -> str:
    key = os.environ.get("STEWARD_ANTHROPIC_API_KEY", "").strip()
    if not key and cfg.keep_api_key:
        key = os.environ.get("ANTHROPIC_API_KEY", "").strip()  # older setting: use the key from your shell
    if key:
        return key
    if cfg.api_key_cmd:
        out = run_secret_cmd(cfg.api_key_cmd, "api_key_cmd")
        return out.splitlines()[0].strip() if out else ""
    return ""


def has_api_key(cfg: Config) -> bool:
    try:
        return bool(api_key(cfg))
    except BillingError:
        return False


def month_to_date(store: Store) -> float:
    return store.api_spend_since(datetime.now(UTC).strftime("%Y-%m-01T00:00:00Z"))


def resolve(cfg: Config, store: Store, name: str, *, auto: bool = False) -> Billing:
    """Pick and check a billing mode. `auto` falls back to plan when no API key is configured."""
    if name == "api":
        try:
            key = api_key(cfg)
        except BillingError as e:
            if not auto:
                raise
            # launchd has no terminal: a locked 1Password or a Keychain prompt must not fail every auto review
            return replace(resolve(cfg, store, "plan"), note=f"{e}; this auto review uses your plan")
        if not key:
            if auto:
                return resolve(cfg, store, "plan")
            raise BillingError("billing=api needs a Console API key: set api_key_cmd in ~/.config/steward/config.toml "
                               "or STEWARD_ANTHROPIC_API_KEY (create the key in Console > Keys)")
        spent = month_to_date(store)
        left = round(cfg.api_monthly_cap_usd - spent, 2)
        # a remainder under half a cent rounds to $0, and a $0 budget would mean no cap at all
        if cfg.api_monthly_cap_usd > 0 and left <= 0:
            raise BillingError(f"API spend this month is ~${spent:.2f}, at the api_monthly_cap_usd of "
                               f"${cfg.api_monthly_cap_usd:.2f}; use --billing plan or raise the cap")
        budget = cfg.max_budget_usd if cfg.max_budget_usd > 0 else cfg.api_max_usd_per_review
        if cfg.api_monthly_cap_usd > 0:
            budget = min(budget, left)
        return Billing("api", {"ANTHROPIC_API_KEY": key}, budget or None, api_key=key)
    if name != "plan":
        raise BillingError(f"unknown billing mode {name!r}")
    return Billing("plan", {}, cfg.max_budget_usd or None)


def prepare_process(billing: Billing) -> None:
    """Make sure nothing in this process's environment overrides the chosen mode."""
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        os.environ.pop(k, None)
    if billing.name == "plan":
        for k in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"):
            os.environ.pop(k, None)
