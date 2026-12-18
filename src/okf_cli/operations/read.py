"""Read and project concepts without coupling search or access checks to a renderer."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from okf_cli.errors import IdentityMismatch, OperationalError, UsageError
from okf_cli.metadata import (
    Filters,
    dotted_get,
    dotted_set,
    is_stale,
    latest_verification,
    status,
    trust_tier,
)
from okf_cli.model import (
    Document,
    FrontmatterMode,
    concept_id,
    concept_path,
    iter_concepts,
    parse_document,
    safe_resolve,
)

DEFAULT_LIST = (
    "id",
    "meta.type",
    "meta.title",
    "meta.tags",
    "status",
    "trust",
    "freshness",
    "meta.stale_after",
    "latest_verification",
)
DEFAULT_GET = ("id", "identity", "meta", "body")
DEFAULT_SEARCH = ("id", "meta.title", "match_count")
SEARCH_WEIGHTS = {
    "meta.title": 8,
    "id": 8,
    "meta.tags": 6,
    "meta.description": 4,
    "meta.type": 2,
    "body": 2,
}
READ_FIELDS = {
    "id",
    "identity",
    "meta",
    "body",
    "raw",
    "trust",
    "status",
    "freshness",
    "latest_verification",
}


def target_path(root: Path, value: str | None) -> Path | None:
    if value is None:
        return None
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = safe_resolve(root, candidate)
    if not candidate.exists() and candidate.suffix != ".md":
        markdown_candidate = safe_resolve(root, Path(f"{candidate}.md"))
        if markdown_candidate.exists():
            candidate = markdown_candidate
    if not candidate.exists():
        raise OperationalError(f"path does not exist: {value}")
    return candidate


def fields(value: str, *, search: bool = False, inputs: bool = False) -> tuple[str, ...]:
    allowed = {"id", "body"} if inputs else READ_FIELDS
    if search:
        allowed = allowed | {"matches", "match_count"}
    result = tuple(dict.fromkeys(part.strip() for part in value.split(",")))
    for name in result:
        if name in allowed:
            continue
        if not name.startswith("meta.") or not all(name.split(".")):
            raise UsageError(f"invalid field: {name}")
        if any(name.startswith(parent + ".") for parent in result):
            raise UsageError(f"overlapping fields: {name}")
    return result


@dataclass(frozen=True)
class Target:
    id: str
    identity: str | None = None


def targets(data: dict[str, Any]) -> list[Target]:
    items = data.get("items")
    if set(data) != {"items"} or not isinstance(items, list):
        raise UsageError("expected an object with an items array")
    result = []
    for item in items:
        if (
            not isinstance(item, dict)
            or item.keys() - {"id", "identity"}
            or not isinstance(item.get("id"), str)
        ):
            raise UsageError("expected items with id and optional identity")
        if "identity" in item and not isinstance(item["identity"], str):
            raise UsageError("identity must be a string")
        result.append(Target(item["id"], item.get("identity")))
    return result


def project(
    doc: Document,
    name: str,
    selected: Sequence[str],
    today: date,
    matches: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    meta: dict[str, Any] = doc.frontmatter or {}
    item: dict[str, Any] = {}
    for key in selected:
        if key == "id":
            item[key] = name
        elif key == "identity":
            item[key] = doc.identity
        elif key == "meta":
            item[key] = doc.frontmatter
        elif key.startswith("meta."):
            try:
                value = dotted_get(meta, key[5:])
            except UsageError:
                continue
            dotted_set(item, key, value)
        elif key == "body":
            item[key] = doc.text_body
        elif key == "raw":
            item[key] = doc.raw.decode("utf-8")
        elif key == "trust":
            item[key] = trust_tier(meta)
        elif key == "status":
            item[key] = status(meta)
        elif key == "freshness":
            item[key] = "stale" if is_stale(meta, today) else "fresh"
        elif key == "latest_verification":
            latest = latest_verification(meta)
            item[key] = latest.isoformat() if latest else None
        elif key == "matches":
            item[key] = matches
        elif key == "match_count":
            item[key] = len(matches or [])
    return item


def get(
    root: Path,
    requested: Sequence[Target],
    selected: Sequence[str],
    today: date,
    *,
    preserve_format: bool,
) -> list[dict[str, Any]]:
    result = []
    mode: FrontmatterMode = "roundtrip" if preserve_format else "plain"
    if set(selected) <= {"id", "identity", "body", "raw"}:
        mode = "skip"
    for target in requested:
        path = concept_path(root, target.id, allow_reserved=True)
        doc = parse_document(path, mode=mode)
        if target.identity is not None and target.identity != doc.identity:
            raise IdentityMismatch(target.id)
        result.append(project(doc, concept_id(root, path), selected, today))
    return result


def candidates(
    doc: Document, name: str, scan: Sequence[str]
) -> Iterator[tuple[str, str, int | None]]:
    for key in scan:
        if key == "body":
            start = doc.prefix.count(b"\n") + 1
            for number, line in enumerate(doc.text_body.splitlines(), start=start):
                yield key, line, number
        elif key == "id":
            yield key, name, None
        else:
            try:
                value = dotted_get(doc.frontmatter or {}, key[5:])
            except UsageError:
                continue
            for text in value if isinstance(value, list) else [value]:
                if isinstance(text, str):
                    yield key, text, None


@dataclass(frozen=True)
class Search:
    query: str
    scan: Sequence[str] = tuple(SEARCH_WEIGHTS)
    case_sensitive: bool = False

    def rank(self, doc: Document, name: str) -> tuple[int, int, list[dict[str, Any]]]:
        phrase = self.query if self.case_sensitive else self.query.casefold()
        terms = phrase.split() or [phrase]
        needles = list(dict.fromkeys((phrase, *terms)))
        hits: list[tuple[int, bool, dict[str, Any]]] = []
        weights: dict[str, int] = {}
        for field, text, line_number in candidates(doc, name, self.scan):
            haystack = text if self.case_sensitive else text.casefold()
            positions = {n: pos for n in needles if (pos := haystack.find(n)) >= 0}
            if not positions:
                continue
            for needle in positions:
                weight = SEARCH_WEIGHTS.get(field, 2) + (haystack.strip() == needle)
                weights[needle] = max(weights.get(needle, 0), weight)
            anchor = phrase if phrase in positions else min(positions, key=positions.__getitem__)
            position = positions[anchor]
            hits.append(
                (
                    -SEARCH_WEIGHTS.get(field, 2),
                    field != "meta.title",
                    {
                        "field": field.removeprefix("meta."),
                        "excerpt": text[max(0, position - 40) : position + len(anchor) + 40],
                        "line": line_number,
                    },
                )
            )
        hits.sort(key=lambda hit: (hit[0], hit[1]))
        matches = [match for _, _, match in hits]
        return sum(term in weights for term in terms), sum(weights.values()), matches


def query(
    root: Path,
    path: str | None,
    selected: Sequence[str],
    today: date,
    filters: Filters,
    search: Search | None = None,
    *,
    preserve_format: bool,
) -> list[dict[str, Any]]:
    rows = []
    for file in iter_concepts(root, target_path(root, path)):
        doc = parse_document(file, mode="roundtrip" if preserve_format else "plain")
        if doc.frontmatter is None or not filters.matches(doc.frontmatter, today):
            continue
        name = concept_id(root, file)
        coverage, score, matches = search.rank(doc, name) if search else (0, 0, [])
        if search and not matches:
            continue
        rows.append(((-coverage, -score, name), project(doc, name, selected, today, matches)))
    if search:
        rows.sort(key=lambda row: row[0])
    return [item for _, item in rows]
