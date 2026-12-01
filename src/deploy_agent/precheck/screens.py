"""Screen-map conformance — does the built app cover the product spec?

product_agent exists because the UI otherwise falls out of the technical
decomposition: one page per service plus a link index, with no user and no
journey. This check holds the build to the spec product_agent produced —
every declared screen reachable, and the landing screen real.

Convention-aware by design: in this environment login is NOT an application
screen. It is oauth2-proxy in front of the domain (see the auth-design /
google-auth skills), so a spec screen for signing in has no page to find and
must not be reported as missing. A check that does not know the house
conventions manufactures false positives.
"""

from __future__ import annotations

import json
from pathlib import Path

from .graph import GraphUnavailable
from .models import Finding, Severity

CHECK = "screens"

#: screens satisfied by infrastructure rather than a generated page
_PROXY_HANDLED = frozenset({"login", "signin", "sign_in", "logout", "sign_out", "auth"})

#: a landing screen is conventionally served as the site index
_INDEX_STEMS = frozenset({"index", "home", "main"})

_PAGE_SUFFIXES = (".html", ".htm")


def _load_spec(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _page_stems(code_dir: Path, is_source) -> set[str]:
    stems: set[str] = set()
    for suffix in _PAGE_SUFFIXES:
        for page in code_dir.rglob(f"*{suffix}"):
            if not is_source(page):
                continue
            stem = page.stem
            # builder writes validation scratch pages beside the real ones
            if stem.startswith("_"):
                continue
            stems.add(stem.lower())
    return stems


def _route_stems(routes: list[str]) -> set[str]:
    """Last path segment of each route, lowercased, query string dropped."""
    stems: set[str] = set()
    for route in routes:
        path = route.split("?", 1)[0]
        segment = path.rstrip("/").rsplit("/", 1)[-1]
        if segment:
            stems.add(segment.lower())
    return stems


def run(ctx, report) -> None:
    spec_path = ctx.repo / "product" / "product_spec.json"
    if not spec_path.is_file():
        report.skip(CHECK, "no product/product_spec.json — product stage has not run")
        return

    spec = _load_spec(spec_path)
    if spec is None:
        report.add(
            Finding(
                check=CHECK,
                rule="S0-unreadable-spec",
                severity=Severity.MAJOR,
                message="product_spec.json is missing or not valid JSON",
                file=ctx.rel(spec_path),
            )
        )
        return

    screens = spec.get("screens") or []
    if not screens:
        report.skip(CHECK, "product_spec.json declares no screens")
        return

    if not ctx.code_dir.is_dir():
        report.skip(CHECK, "no code directory — nothing built to compare the spec against")
        return

    built = _page_stems(ctx.code_dir, ctx.is_source)

    # Routes sharpen the match for apps that serve pages from code rather than
    # files. Their absence weakens the check but must not silently pass it.
    graph_note = ""
    if ctx.graph is not None:
        try:
            built |= _route_stems(ctx.graph.routes())
        except GraphUnavailable as exc:
            graph_note = f" (routes unavailable: {exc})"
    else:
        graph_note = " (graph not consulted — file-based match only)"

    landing = str(spec.get("landing_screen") or "").lower()

    for screen in screens:
        screen_id = str(screen.get("id") or "").lower()
        if not screen_id:
            continue
        title = screen.get("name") or screen.get("title") or screen_id
        requirements = screen.get("requirement_ids") or screen.get("requirements") or []

        if screen_id in _PROXY_HANDLED:
            report.add(
                Finding(
                    check=CHECK,
                    rule="S3-proxy-handled",
                    severity=Severity.INFO,
                    message=(
                        f"screen '{screen_id}' ({title}) has no generated page, which is "
                        "correct here — authentication is served by oauth2-proxy, not by "
                        "the application"
                    ),
                    file=ctx.rel(spec_path),
                    evidence=f"requirements: {', '.join(requirements) or 'none declared'}",
                )
            )
            continue

        is_landing = screen_id == landing
        matched = screen_id in built or (is_landing and bool(built & _INDEX_STEMS))

        if not matched:
            report.add(
                Finding(
                    check=CHECK,
                    rule="S1-screen-not-built",
                    severity=Severity.MAJOR,
                    message=(
                        f"screen '{screen_id}' ({title}) is declared in the product spec "
                        f"but no page or route was built for it{graph_note}"
                    ),
                    file=ctx.rel(spec_path),
                    evidence=f"requirements at risk: {', '.join(requirements) or 'none declared'}",
                )
            )

    if not landing:
        report.add(
            Finding(
                check=CHECK,
                rule="S2-no-landing-screen",
                severity=Severity.MAJOR,
                message="product spec declares no landing_screen — the app has no defined entry point",
                file=ctx.rel(spec_path),
            )
        )
    elif landing not in built and not (built & _INDEX_STEMS):
        report.add(
            Finding(
                check=CHECK,
                rule="S2-landing-not-built",
                severity=Severity.BLOCKING,
                message=(
                    f"landing_screen '{landing}' resolves to no built page — the app's "
                    f"entry point does not exist{graph_note}"
                ),
                file=ctx.rel(spec_path),
            )
        )
