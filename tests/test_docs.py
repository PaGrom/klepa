"""The docs' links lead somewhere, and their sequence diagrams have no ";", which ends a Mermaid statement: GitHub then
shows an error instead of the picture (eight diagrams of the architecture document never rendered, found 2026-12-21)."""

import re
from pathlib import Path

ROOT = Path(__file__).parent.parent
DOCS = [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]


def _slug(heading: str) -> str:
    text = re.sub(r"[`*]", "", heading.strip().lower())
    return re.sub(r"[^\w\- ]", "", text).replace(" ", "-")


def _anchors(path: Path) -> set[str]:
    return {_slug(heading) for heading in re.findall(r"^#{1,6} (.+)$", path.read_text(encoding="utf-8"), re.M)}


def test_every_link_between_the_docs_leads_to_a_heading_that_is_there():
    lost = []
    for doc in DOCS:
        for link in re.findall(r"\]\(([^)\s]+)\)", doc.read_text(encoding="utf-8")):
            if link.startswith("http"):
                continue
            name, _, anchor = link.partition("#")
            target = (doc.parent / name).resolve() if name else doc
            if not target.exists() or (anchor and anchor not in _anchors(target)):
                lost.append(f"{doc.name}: {link}")
    assert lost == []


def test_no_sequence_diagram_has_a_semicolon_in_its_words():
    broken = []
    for doc in DOCS:
        for diagram in re.findall(r"```mermaid\n(sequenceDiagram\n.*?)```", doc.read_text(encoding="utf-8"), re.S):
            broken += [line.strip() for line in diagram.splitlines() if ";" in re.sub(r"[&#]\w+;", "", line)]
    assert broken == []
