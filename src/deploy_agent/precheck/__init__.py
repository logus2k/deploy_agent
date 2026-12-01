"""Release precondition — is this build a faithful realization of what was specified?

Runs once, at deploy time, on a settled tree. Answers the SET-LEVEL questions no
single-file check can: does the built app cover the product spec's screen map,
and did every planned deliverable actually land.

Deliberately NOT here (owned upstream, never duplicated):
  * per-deliverable parse / stub detection  -> builder_agent.verify
  * route hygiene on generated routers      -> builder_agent.verify.route_hygiene
  * page runtime errors in a browser        -> builder_agent.frontend_gate
  * requirement -> behaviour proof by test  -> tester_agent

DELTA SCOPING — the rule that makes this safe on a CHANGE REQUEST. On a second
or later run most of the tree is pre-existing, so a finding in code this run did
not touch must NOT block the deploy: otherwise every historical defect blocks
every future release. Such findings are reported at INFO with a `pre-existing`
marker. Only findings inside the delta keep their severity and can gate.

The delta is `git diff --name-only <last deployed sha>..HEAD`. The first deploy
has no recorded sha, so everything is in scope — which is correct, it is all new.

SINGLE WRITER: this module never indexes. reqoach owns indexing (it owns the
commits), so the graph read here is whatever the last commit produced.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from .graph import CodeGraph, GraphUnavailable
from .models import Finding, Report, Severity
from . import screens, wiring

CHECKS = (("screens", screens.run), ("wiring", wiring.run))

_VENDOR_DIRS = frozenset({
    ".git", "__pycache__", "node_modules", ".venv", "venv", ".opencode",
    "dist", "build", ".pytest_cache", ".mypy_cache", ".ruff_cache",
})


@dataclass
class RunContext:
    repo: Path
    graph: CodeGraph | None = None

    @property
    def code_dir(self) -> Path:
        return self.repo / "code"

    def rel(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.repo))
        except ValueError:
            return str(path)

    def is_source(self, path: Path) -> bool:
        return not (_VENDOR_DIRS & set(path.parts))


def changed_paths(repo: Path, base_sha: str | None) -> set | None:
    """Repo-relative paths changed since base_sha, or None for 'everything is in
    scope' (no base recorded — a first deploy). Returns None on any git failure
    rather than an empty set: an empty set would silently make every finding
    pre-existing and the gate would pass on anything."""
    if not base_sha:
        return None
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "diff", "--name-only", f"{base_sha}..HEAD"],
            capture_output=True, text=True, timeout=60, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    return {line.strip() for line in out.stdout.splitlines() if line.strip()}


def _in_delta(finding: Finding, delta: set | None) -> bool:
    if delta is None:
        return True
    if not finding.file:
        return True          # not attributable to a file — keep it in scope
    return finding.file in delta


def run_precheck(repo: Path, project: str, base_sha: str | None = None) -> Report:
    """Every check, delta-scoped. Never indexes; reads whatever graph exists."""
    report = Report(repo=str(repo), project=project)

    graph: CodeGraph | None = CodeGraph(project)
    try:
        if not graph.is_indexed():
            raise GraphUnavailable(
                f"project '{project}' is not indexed — reqoach indexes code/ on commit"
            )
    except GraphUnavailable as exc:
        report.skip("graph", str(exc))
        graph = None

    ctx = RunContext(repo=repo, graph=graph)
    try:
        for name, run in CHECKS:
            try:
                run(ctx, report)
            except Exception as exc:        # one broken check must not mask the rest
                report.skip(name, f"check raised {type(exc).__name__}: {exc}")
    finally:
        # The graph client holds a long-lived subprocess (one handshake, then
        # millisecond queries). Close it here or a long-running service leaks one
        # ~280 MB process per run.
        if graph is not None:
            graph.close()

    delta = changed_paths(repo, base_sha)
    if delta is not None:
        rescoped = []
        for f in report.findings:
            if _in_delta(f, delta) or f.severity == Severity.INFO:
                rescoped.append(f)
                continue
            rescoped.append(Finding(
                check=f.check, rule=f.rule, severity=Severity.INFO,
                message=f"[pre-existing, not gating] {f.message}",
                file=f.file, line=f.line, evidence=f.evidence,
            ))
        report.findings = rescoped
    return report


def gate(repo: Path, project: str, base_sha: str | None = None) -> tuple:
    """(ok, report). ok is False only on a blocking finding INSIDE the delta.
    A skipped check does not pass the gate silently — it is reported as skipped
    and the caller decides; deploy treats it as a warning, not an all-clear."""
    report = run_precheck(repo, project, base_sha)
    return (not report.blocking), report


def summarize(report: Report) -> str:
    counts = ", ".join(
        f"{len(report.by_severity(s))} {s.value}"
        for s in (Severity.BLOCKING, Severity.MAJOR, Severity.MINOR, Severity.INFO)
    )
    tail = f"; skipped: {', '.join(report.skipped)}" if report.skipped else ""
    return counts + tail
