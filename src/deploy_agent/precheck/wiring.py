"""Plan-to-code coverage — did every planned deliverable actually land?

The one check that needs the code graph: a question about the repo as a whole,
which no single-file verifier can answer.

WHAT THIS CAN AND CANNOT DO — measured, not assumed. On the reference product
repo (63 code tasks) the three buckets came out 24 / 28 / 11:

  matched   the deliverable's filename exists in the built tree. Solid.
  renamed   no such file, but the deliverable's subject words appear somewhere
            in the tree, in a symbol, or in a route. The planner names a
            deliverable; the builder is free to place it elsewhere, so this is
            the normal case, not a defect.
  absent    nothing anywhere in the repo mentions the subject. A LEAD, not a
            verdict: hand-checking the 11 on the reference repo, roughly a
            third were real (an entire map feature planned and never built) and
            the rest were artifacts of what the corpus can see.

Because of that measured precision, this check reports INFO only. It never
fails the gate and never calls a task "missing" — it hands you a short list to
look at. Requirement-to-behaviour proof is tester_agent's job, not this one's.
"""

from __future__ import annotations

import json
from pathlib import Path

from .graph import GraphUnavailable
from .models import Finding, Severity

CHECK = "wiring"

#: task kinds whose deliverable is not a code artifact
_NON_CODE_KINDS = frozenset({"schema", "config", "docs", "doc", "data", "asset"})

#: words that describe a deliverable's ROLE rather than its SUBJECT. Stripping
#: them is what lets 'map_component' and 'map_view' collapse onto 'map'.
_ROLE_WORDS = frozenset(
    {
        "fast", "api", "handler", "util", "utils", "helper", "component",
        "components", "view", "renderer", "service", "interface", "function",
        "endpoint", "module", "class", "script", "definition", "file",
        "for", "the", "and", "of", "with", "data", "new", "base", "main", "core",
    }
)


def _subject_words(deliverable: str) -> list[str]:
    """The words that say WHAT the deliverable is about, role words removed."""
    stem = Path(deliverable.strip()).stem.lower()
    return [word for word in stem.split("_") if word and word not in _ROLE_WORDS]


def _last_segment(qualified_name: str) -> str:
    return qualified_name.rsplit(".", 1)[-1].lower()


def _built_corpus(ctx, graph) -> tuple[set[str], str]:
    """(file basenames, one lowercase haystack of paths + symbols + routes)."""
    basenames: set[str] = set()
    parts: list[str] = []

    for path in ctx.code_dir.rglob("*"):
        if path.is_file() and ctx.is_source(path):
            basenames.add(path.name)
            parts.append(ctx.rel(path).lower())

    for record in graph.callables():
        qualified = str(record.get("qn") or record.get("name") or "")
        if qualified:
            parts.append(_last_segment(qualified))

    for route in graph.routes():
        parts.append(route.split("?", 1)[0].lower())

    return basenames, " ".join(parts)


def run(ctx, report) -> None:
    plan_path = ctx.repo / "plans" / "plan.json"
    if not plan_path.is_file():
        report.skip(CHECK, "no plans/plan.json — planner stage has not run")
        return

    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        report.add(
            Finding(
                check=CHECK,
                rule="W0-unreadable-plan",
                severity=Severity.MAJOR,
                message="plans/plan.json is missing or not valid JSON",
                file=ctx.rel(plan_path),
                evidence=str(exc),
            )
        )
        return

    tasks = [
        t
        for t in (plan.get("tasks") or [])
        if str(t.get("kind") or "code").lower() not in _NON_CODE_KINDS
        and t.get("deliverable")
    ]
    if not tasks:
        report.skip(CHECK, "plan declares no code-producing tasks")
        return
    if not ctx.code_dir.is_dir():
        report.skip(CHECK, "no code directory — nothing built to compare the plan against")
        return
    if ctx.graph is None:
        report.skip(CHECK, "code graph not available — coverage cannot be assessed")
        return

    try:
        basenames, haystack = _built_corpus(ctx, ctx.graph)
    except GraphUnavailable as exc:
        report.skip(CHECK, f"code graph unavailable: {exc}")
        return

    matched: list[str] = []
    renamed: list[str] = []
    absent: list[tuple[str, str]] = []
    indeterminate: list[str] = []

    for task in tasks:
        task_id = str(task.get("task_id") or "?")
        deliverable = str(task.get("deliverable"))

        if deliverable in basenames:
            matched.append(deliverable)
            continue

        words = _subject_words(deliverable)
        if not words:
            indeterminate.append(f"{task_id} {deliverable}")
            continue
        if any(word in haystack for word in words):
            renamed.append(deliverable)
            continue
        absent.append((f"{task_id} {deliverable}", "/".join(words)))

    total = len(tasks)
    report.add(
        Finding(
            check=CHECK,
            rule="W1-plan-coverage",
            severity=Severity.INFO,
            message=(
                f"{total} code tasks: {len(matched)} deliverable files present, "
                f"{len(renamed)} built under another name, {len(absent)} with no trace, "
                f"{len(indeterminate)} indeterminate"
            ),
            file=ctx.rel(plan_path),
        )
    )

    if absent:
        report.add(
            Finding(
                check=CHECK,
                rule="W3-no-trace-leads",
                severity=Severity.INFO,
                message=(
                    f"{len(absent)} planned deliverables whose subject appears nowhere in "
                    "the built tree, its symbols, or its routes — REVIEW THESE, they are "
                    "leads and not all of them will be real"
                ),
                file=ctx.rel(plan_path),
                evidence="; ".join(f"{name} [{subject}]" for name, subject in absent),
            )
        )
