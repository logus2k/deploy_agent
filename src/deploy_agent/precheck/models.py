"""Finding / Report — the shared result shape for every check."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from enum import StrEnum


class Severity(StrEnum):
    #: the build is wrong and will misbehave at runtime — fail the gate
    BLOCKING = "blocking"
    #: a real defect that does not stop the app from running
    MAJOR = "major"
    #: worth reporting, not worth failing on
    MINOR = "minor"
    #: not a defect — context the reader needs to interpret the run
    INFO = "info"


@dataclass(frozen=True)
class Finding:
    check: str
    rule: str
    severity: Severity
    message: str
    file: str = ""
    line: int = 0
    #: what was observed, verbatim — never a paraphrase
    evidence: str = ""

    def location(self) -> str:
        if self.file and self.line:
            return f"{self.file}:{self.line}"
        return self.file or "-"


@dataclass
class Report:
    repo: str
    project: str = ""
    findings: list[Finding] = field(default_factory=list)
    #: check name -> why it could not run. A skipped check is NOT a pass.
    skipped: dict[str, str] = field(default_factory=dict)

    def add(self, finding: Finding) -> None:
        self.findings.append(finding)

    def skip(self, check: str, reason: str) -> None:
        self.skipped[check] = reason

    def by_severity(self, severity: Severity) -> list[Finding]:
        return [f for f in self.findings if f.severity == severity]

    @property
    def blocking(self) -> list[Finding]:
        return self.by_severity(Severity.BLOCKING)

    def to_json(self) -> str:
        return json.dumps(
            {
                "repo": self.repo,
                "project": self.project,
                "findings": [asdict(f) for f in self.findings],
                "skipped": self.skipped,
                "counts": {
                    s.value: len(self.by_severity(s)) for s in Severity
                },
            },
            indent=2,
        )
