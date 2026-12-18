"""User LaunchAgent that runs `steward watch` every few minutes (macOS)."""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

LABEL = "com.local.steward-watch"
# launchd starts the job with none of the shell's variables. Without this one Claude Code looks for its
# login in ~/.claude, and every auto review fails with "Not logged in".
CARRIED_ENV = ("CLAUDE_CONFIG_DIR",)


def plist_path(home: Path) -> Path:
    return home / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def steward_executable() -> str:
    # keep the ~/.local/bin/steward link (not its target) so a reinstall does not break the job
    return shutil.which("steward") or os.path.realpath(sys.argv[0])


def stable_dir(tool_path: str) -> str:
    """The folder to put on the job's PATH for a tool. A mise install folder names the version
    (.../mise/installs/gh/2/gh_2.107.0_macOS_arm64/bin) and disappears on upgrade; mise's shims folder stays."""
    if "/mise/installs/" in tool_path:
        return tool_path.split("/installs/", 1)[0] + "/shims"
    return os.path.dirname(tool_path)


def build(steward: str, home: Path, state: Path, interval: int, *, carry: Mapping[str, str] | None = None) -> dict:
    """The job's plist. `carry` holds the variables of the installing shell that the job must see too."""
    path_dirs: list[str] = []
    for tool in ("gh", "git", "terminal-notifier", "agy"):
        w = shutil.which(tool)
        if w:
            path_dirs.append(stable_dir(w))
    path_dirs += [str(home / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    path = ":".join(dict.fromkeys(path_dirs))
    return {
        "Label": LABEL,
        "ProgramArguments": [steward, "watch"],
        "StartInterval": int(interval),
        "RunAtLoad": True,
        "ProcessType": "Background",
        "EnvironmentVariables": {"PATH": path, **(carry or {})},
        "StandardOutPath": str(state / "launchd.out.log"),
        "StandardErrorPath": str(state / "launchd.err.log"),
    }


def install(home: Path, state: Path, interval: int, launchctl: str = "launchctl", *,
            carry: Mapping[str, str] | None = None) -> Path:
    p = plist_path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    with p.open("wb") as fh:
        plistlib.dump(build(steward_executable(), home, state, interval, carry=carry), fh)
    domain = f"gui/{os.getuid()}"
    subprocess.run([launchctl, "bootout", f"{domain}/{LABEL}"], capture_output=True, check=False)
    r = subprocess.run([launchctl, "bootstrap", domain, str(p)], capture_output=True, text=True, check=False)
    if r.returncode != 0:
        raise RuntimeError(f"launchctl bootstrap failed: {r.stderr.strip()[:300]}")
    subprocess.run([launchctl, "kickstart", "-k", f"{domain}/{LABEL}"], capture_output=True, check=False)
    return p


def uninstall(home: Path, launchctl: str = "launchctl") -> bool:
    p = plist_path(home)
    if shutil.which(launchctl):  # absent off macOS, where nothing was scheduled
        subprocess.run([launchctl, "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, check=False)
    existed = p.exists()
    p.unlink(missing_ok=True)
    return existed


def loaded(launchctl: str = "launchctl") -> bool:
    if not shutil.which(launchctl):
        return False
    r = subprocess.run([launchctl, "print", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, check=False)
    return r.returncode == 0
