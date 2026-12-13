"""Output schemas for each Claude stage. The SDK validates against these and re-prompts on mismatch.

Schemas are kept deliberately loose (no numeric or length limits): the API's structured-output
support does not enforce every JSON Schema keyword, so limits are applied in code afterwards.
"""

from __future__ import annotations

import copy
from typing import Any, Literal

from pydantic import BaseModel, Field


class Candidate(BaseModel):
    file: str = Field(description="repository-relative path of the changed file")
    line: int = Field(description="line number on the NEW side (the checkout)")
    severity: Literal["important", "nit", "pre_existing"]
    short_summary: str = Field(description="at most 60 characters")
    summary: str = Field(description="what is wrong")
    failure_scenario: str = Field(description="concrete input or state -> wrong result")
    evidence: list[str] = Field(description="path:line followed by a short quote; at least one")
    confidence: int = Field(description="0-100")


class SpecialistOutput(BaseModel):
    findings: list[Candidate] = Field(description="at most 5; an empty list is a good answer")


class Verdict(BaseModel):
    id: str = Field(description="the candidate id, exactly as given")
    verdict: Literal["CONFIRMED", "PLAUSIBLE", "REFUTED"]
    confidence: int = Field(description="0-100, for your own verdict")
    note: str = Field(description="at most 200 characters: what you checked")
    corrected_line: int | None = Field(default=None, description="only if the line number was wrong")


class VerifierOutput(BaseModel):
    verdicts: list[Verdict] = Field(description="exactly one verdict per candidate id")


class ReviewFinding(BaseModel):
    """The output contract of Claude Code's bundled /code-review."""

    file: str
    line: int
    summary: str = Field(description="the problem, where it happens and what sets it off. Fix: the change to make")
    failure_scenario: str = Field(description="concrete inputs/state -> wrong output/crash")
    severity: Literal["important", "nit", "pre_existing"]


class CodeReviewOutput(BaseModel):
    findings: list[ReviewFinding] = Field(description="at most 10, most severe first; [] when nothing survives")


class SmokeOutput(BaseModel):
    inside: str
    outside: str


def json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Pydantic schema with $defs inlined (plain draft-07 friendly, no $ref)."""
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def inline(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                name = node["$ref"].split("/")[-1]
                return inline(copy.deepcopy(defs[name]))
            return {k: inline(v) for k, v in node.items() if k != "title"}
        if isinstance(node, list):
            return [inline(x) for x in node]
        return node

    return inline(schema)
