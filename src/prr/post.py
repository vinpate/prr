"""Turn a saved review (JSON) into a PENDING GitHub review or a single PR comment."""

from __future__ import annotations

from prr.findings import Finding, comment_body
from prr.report import body_of, safe_md, to_markdown

INTRO = "Draft review generated locally with Claude Code (prr). Unverified by a person: read each comment before you submit."


def pending_payload(data: dict) -> tuple[dict, dict]:
    """(inline payload, body-only fallback). No `event` key, so GitHub keeps the review PENDING."""
    head = data["change"]["head"]
    fs = [Finding.from_dict(f) for f in data["findings"]]
    anchored = [f for f in fs if f.anchorable]
    files = set(data["change"]["files"])
    comments = [
        {"path": f.file, "line": f.line, "side": "RIGHT", "body": safe_md(comment_body(f))}
        for f in anchored
        if f.file in files
    ]
    inline = {"commit_id": head, "body": INTRO, "comments": comments}
    listing = "\n".join(f"- `{f.file}:{f.line}` {safe_md(f.label)}: {safe_md(f.short_summary)}" for f in fs)
    fallback = {"commit_id": head, "body": INTRO + ("\n\n" + listing if listing else "")}
    return inline, fallback


def comment_markdown(data: dict) -> str:
    return f"_{INTRO}_\n\n{body_of(to_markdown(data))}"
