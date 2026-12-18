"""Desktop notifications. PR titles are untrusted: text only ever travels as separate argv entries."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from dataclasses import dataclass

_CTRL = re.compile(r"[\x00-\x1f\x7f]")
# fixed script; the text arrives as argv, so it can never become AppleScript source
_OSASCRIPT = ["osascript", "-e", "on run argv", "-e",
              "display notification (item 1 of argv) with title (item 2 of argv)", "-e", "end run"]


@dataclass
class Delivery:
    """backend: who took it. error: '' when the backend accepted it, which is not proof that a banner showed:
    macOS accepts a notification and then a Focus may mute it (it still lands in Notification Center)."""

    backend: str
    error: str = ""


def _clean(s: str, n: int) -> str:
    return _CTRL.sub(" ", s or "")[:n]


def argv_for(backend: str, title: str, message: str, url: str, cmd: str = "") -> list[str]:
    """The command line for one backend; text and URL are separate argv entries."""
    if backend == "notify_cmd":
        return [cmd, title, message, url]
    if backend == "terminal-notifier":
        # one group per URL: a later banner about the same PR replaces the earlier one, others stay
        return ["terminal-notifier", "-title", title, "-message", message, "-group", url or "steward"] + (["-open", url] if url else [])
    if backend == "osascript":
        return [*_OSASCRIPT, message, title]
    return ["notify-send", title, message]


def notify(title: str, message: str, url: str = "", cmd: str = "") -> Delivery:
    """Send one notification through the first backend that accepts it; stderr when none does."""
    title, message = _clean(title, 120), _clean(message, 240)
    url = url if url.startswith(("https://", "file://")) else ""
    backends = (["notify_cmd"] if cmd else []) + [b for b in ("terminal-notifier", "osascript", "notify-send") if shutil.which(b)]
    errors: list[str] = []
    for backend in backends:
        try:
            p = subprocess.run(argv_for(backend, title, message, url, cmd), capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, check=False, timeout=15)
        except (OSError, subprocess.TimeoutExpired) as e:
            errors.append(f"{backend}: {e}")
            continue
        if p.returncode == 0:
            return Delivery(backend, "; ".join(errors))
        errors.append(f"{backend} exited {p.returncode}: {(p.stderr or '').strip()[:200]}")
    print(f"[notify] {title}: {message} {url}", file=sys.stderr)
    return Delivery("stderr", "; ".join(errors) or "no notification backend found")
