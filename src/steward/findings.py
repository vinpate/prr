"""Deterministic post-processing: normalise, verify-merge, dedupe, rank, cap, anchor.

Everything here is plain code with unit tests. Claude only produces candidates and verdicts.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath

from steward.diffparse import FileDiff
from steward.schema import Candidate, Verdict

SEVERITY_RANK = {"important": 0, "nit": 1, "pre_existing": 2}
SEVERITY_WORD = {"important": "Important", "nit": "Nit", "pre_existing": "Pre-existing"}
LABELS = {"important": "issue (blocking)", "nit": "nitpick (non-blocking)", "pre_existing": "issue (non-blocking)"}
QUESTION = "question (non-blocking)"
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean(s: str, limit: int) -> str:
    s = _CTRL.sub("", s or "").strip()
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


@dataclass
class Finding:
    id: str
    source: str  # specialist name
    file: str
    line: int
    severity: str
    short_summary: str
    summary: str
    failure_scenario: str
    evidence: list[str]
    confidence: int
    note: str = ""  # why code changed something (scope downgrade, line fix, merge)
    verdict: str = "UNVERIFIED"  # CONFIRMED | PLAUSIBLE | UNVERIFIED
    verifier_confidence: int = 0
    verifier_note: str = ""
    anchorable: bool = False
    also: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return QUESTION if self.verdict == "PLAUSIBLE" else LABELS[self.severity]

    @property
    def blocking(self) -> bool:
        return self.severity == "important" and self.verdict == "CONFIRMED"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["label"] = self.label
        return d

    @classmethod
    def from_dict(cls, d: dict) -> Finding:
        d = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**d)


@dataclass
class Dropped:
    finding: Finding
    reason: str


def _safe_path(p: str) -> str | None:
    p = (p or "").strip().removeprefix("./")
    if not p or p.startswith(("/", "~")) or "\\" in p:
        return None
    if any(part == ".." for part in PurePosixPath(p).parts):
        return None
    return p


def normalize(source: str, candidates: list[Candidate], diffs: dict[str, FileDiff]) -> tuple[list[Finding], list[Dropped]]:
    """Clean one specialist's candidates and enforce scope from the diff, not from the model's say-so."""
    kept: list[Finding] = []
    dropped: list[Dropped] = []
    for i, c in enumerate(candidates, 1):
        f = Finding(
            id=f"{source[:4]}-{i}",
            source=source,
            file=_safe_path(c.file) or "",
            line=max(1, int(c.line)),
            severity=c.severity,
            short_summary=clean(c.short_summary, 80),
            summary=clean(c.summary, 1500),
            failure_scenario=clean(c.failure_scenario, 800),
            evidence=[clean(e, 300) for e in c.evidence[:6] if clean(e, 300)],
            confidence=min(100, max(0, int(c.confidence))),
        )
        if not f.file:
            dropped.append(Dropped(f, f"unsafe or empty path {c.file!r}"))
            continue
        if not f.summary or not f.failure_scenario:
            dropped.append(Dropped(f, "no summary or failure scenario"))
            continue
        if not f.evidence:
            dropped.append(Dropped(f, "no evidence"))
            continue
        fd = diffs.get(f.file)
        if fd is None or not fd.in_hunk(f.line):
            near = fd.nearest_hunk_line(f.line) if fd else None
            if near is not None and f.severity != "pre_existing":
                f.note = f"line moved {f.line}->{near} to the nearest changed line"
                f.line = near
            elif f.severity != "pre_existing":
                f.note = "outside the changed lines: treated as pre-existing"
                f.severity = "pre_existing"
        kept.append(f)
    # per-specialist cap: 5 findings, at most 2 nits
    kept.sort(key=lambda x: (SEVERITY_RANK[x.severity], -x.confidence))
    out: list[Finding] = []
    nits = 0
    for f in kept:
        if len(out) >= 5:
            dropped.append(Dropped(f, "specialist cap (5)"))
            continue
        if f.severity == "nit":
            if nits >= 2:
                dropped.append(Dropped(f, "specialist nit cap (2)"))
                continue
            nits += 1
        out.append(f)
    return out, dropped


def apply_verdicts(
    findings: list[Finding], verdicts: list[Verdict], diffs: dict[str, FileDiff], min_confidence: int
) -> tuple[list[Finding], list[Dropped]]:
    by_id: dict[str, Verdict] = {}
    for v in verdicts:
        by_id.setdefault(v.id.strip(), v)
    kept: list[Finding] = []
    dropped: list[Dropped] = []
    for f in findings:
        v = by_id.get(f.id)
        if v is None:
            dropped.append(Dropped(f, "the verifier returned no verdict for it"))
            continue
        f.verdict = v.verdict
        f.verifier_confidence = min(100, max(0, int(v.confidence)))
        f.verifier_note = clean(v.note, 240)
        if v.verdict == "REFUTED":
            dropped.append(Dropped(f, f"refuted: {f.verifier_note}"))
            continue
        if f.verifier_confidence < min_confidence:
            dropped.append(Dropped(f, f"verifier confidence {f.verifier_confidence} < {min_confidence}"))
            continue
        if v.corrected_line and v.corrected_line != f.line:
            fd = diffs.get(f.file)
            if fd and fd.in_hunk(v.corrected_line):
                f.note = (f.note + "; " if f.note else "") + f"line corrected {f.line}->{v.corrected_line} by the verifier"
                f.line = v.corrected_line
        kept.append(f)
    return kept, dropped


def mark_unverified(findings: list[Finding], why: str) -> list[Finding]:
    """Findings no verifier could check: leads to read, never posted (anchor() refuses UNVERIFIED)."""
    for f in findings:
        f.verdict, f.verifier_confidence, f.verifier_note, f.anchorable = "UNVERIFIED", 0, why, False
    return findings


def dedupe(findings: list[Finding], window: int = 3) -> list[Finding]:
    """Merge findings on the same file within `window` lines; keep the strongest, remember the rest."""
    ordered = sorted(findings, key=lambda f: (f.file, f.line))
    groups: list[list[Finding]] = []
    for f in ordered:
        if groups and groups[-1][0].file == f.file and f.line - groups[-1][-1].line <= window:
            groups[-1].append(f)
        else:
            groups.append([f])
    out: list[Finding] = []
    for g in groups:
        g.sort(key=lambda x: (SEVERITY_RANK[x.severity], x.verdict != "CONFIRMED", -x.verifier_confidence, -x.confidence))
        best = g[0]
        for other in g[1:]:
            best.also.append(f"{other.source}: {other.short_summary} (line {other.line})")
            for e in other.evidence:
                if e not in best.evidence and len(best.evidence) < 8:
                    best.evidence.append(e)
        out.append(best)
    return out


def rank_and_cap(findings: list[Finding], caps: dict[str, int]) -> tuple[list[Finding], list[Dropped]]:
    ordered = sorted(findings, key=lambda f: (SEVERITY_RANK[f.severity], -f.verifier_confidence, -f.confidence, f.file, f.line))
    count: dict[str, int] = {}
    kept: list[Finding] = []
    dropped: list[Dropped] = []
    for f in ordered:
        n = count.get(f.severity, 0)
        if n >= caps.get(f.severity, 0):
            dropped.append(Dropped(f, f"report cap for {SEVERITY_WORD[f.severity]} ({caps.get(f.severity, 0)})"))
            continue
        count[f.severity] = n + 1
        kept.append(f)
    return kept, dropped


def anchor(findings: list[Finding], diffs: dict[str, FileDiff]) -> None:
    for f in findings:
        fd = diffs.get(f.file)
        f.anchorable = bool(fd and fd.in_hunk(f.line) and f.severity != "pre_existing" and f.verdict != "UNVERIFIED")


def comment_body(f: Finding) -> str:
    """Inline comment text, built only from finding fields (never free text from the model)."""
    parts = [
        f"**{f.label}: {f.short_summary}** ({SEVERITY_WORD[f.severity]})",
        f.summary,
        f"Failure scenario: {f.failure_scenario}",
        "Evidence: " + "; ".join(f.evidence),
    ]
    return clean("\n\n".join(parts), 900)
