"""Parse unified diffs (git diff output) into per-file new-side line information.

GitHub can attach a review comment to any line inside a hunk on the RIGHT side, so a
finding is "anchorable" when its line falls inside one of the file's new-side hunk ranges.
Lines the change actually added are tracked separately to tell in-scope from pre-existing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


@dataclass
class FileDiff:
    path: str
    ranges: list[tuple[int, int]] = field(default_factory=list)  # inclusive new-side ranges
    added: set[int] = field(default_factory=set)

    def in_hunk(self, line: int) -> bool:
        return any(a <= line <= b for a, b in self.ranges)

    def nearest_hunk_line(self, line: int, slack: int = 3) -> int | None:
        """A line inside a hunk within `slack` lines of `line` (models are sometimes off by a few)."""
        if self.in_hunk(line):
            return line
        best: int | None = None
        for a, b in self.ranges:
            cand = a if line < a else b
            if abs(cand - line) <= slack and (best is None or abs(cand - line) < abs(best - line)):
                best = cand
        return best


def parse(diff_text: str) -> dict[str, FileDiff]:
    files: dict[str, FileDiff] = {}
    cur: FileDiff | None = None
    new_line = 0
    remaining = 0
    for raw in diff_text.splitlines():
        if raw.startswith("diff --git "):
            cur = None
            remaining = 0
            continue
        if remaining == 0:
            if raw.startswith("+++ "):
                target = raw[4:].strip()
                if target == "/dev/null":
                    cur = None
                    continue
                path = target[2:] if target.startswith("b/") else target
                cur = files.setdefault(path, FileDiff(path))
                continue
            m = _HUNK.match(raw)
            if m and cur is not None:
                start = int(m.group(1))
                count = int(m.group(2)) if m.group(2) is not None else 1
                # deletion-only hunk: count == 0, nothing on the new side
                if count > 0:
                    cur.ranges.append((start, start + count - 1))
                new_line = start
                remaining = count
                continue
            continue
        # inside a hunk body
        if raw.startswith("\\"):
            continue
        if cur is None or raw.startswith("-"):
            continue
        if raw.startswith("+"):
            cur.added.add(new_line)
        new_line += 1
        remaining -= 1
    return files
