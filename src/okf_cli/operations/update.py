"""Plan a single-file change before committing any part of it."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ruamel.yaml.comments import CommentedMap, CommentedSeq

from okf_cli.diagnostics import Diagnostic
from okf_cli.errors import IdentityMismatch, OperationalError, UsageError
from okf_cli.metadata import STATUSES, dotted_set, dotted_unset, parse_date
from okf_cli.model import Document, parse_bytes


def _strings(payload: dict[str, Any], key: str) -> list[str]:
    values = payload.get(key, [])
    if not isinstance(values, list) or not all(isinstance(x, str) and x for x in values):
        raise UsageError(f"{key} must be an array of non-empty strings")
    return values


@dataclass(frozen=True)
class Change:
    values: dict[str, Any]
    unset: list[str]
    add_tags: list[str]
    remove_tags: list[str]
    body: bytes | None
    if_match: str | None

    @classmethod
    def parse(cls, data: dict[str, Any], *, creating: bool = False) -> Change:
        allowed = {"set", "body", "add_tags"}
        if not creating:
            allowed.update(("unset", "remove_tags", "if_match"))
        if data.keys() - allowed:
            raise UsageError(f"unknown change fields: {sorted(data.keys() - allowed)}")
        values = data.get("set", {})
        if not isinstance(values, dict):
            raise UsageError("set must be an object")
        for key in ("body", "if_match"):
            if key in data and not isinstance(data[key], str):
                raise UsageError(f"{key} must be a string")
        unset = _strings(data, "unset")
        add = _strings(data, "add_tags")
        remove = _strings(data, "remove_tags")
        if set(add).intersection(remove):
            raise UsageError("cannot add and remove the same tag")
        keys = [*values, *unset]
        if add or remove:
            keys.append("tags")
        seen: set[str] = set()
        for key in sorted(keys):
            if (
                not all(key.split("."))
                or key in seen
                or any(key.startswith(parent + ".") for parent in seen)
            ):
                raise UsageError(f"invalid or conflicting metadata path: {key}")
            if "." in key and key.split(".")[0] in {"status", "stale_after", "type", "tags"}:
                raise UsageError(f"not a mapping: {key}")
            seen.add(key)
        if "type" in unset or (
            "type" in values and (not isinstance(values["type"], str) or not values["type"].strip())
        ):
            raise UsageError("type must remain a non-empty string")
        if "status" in values and values["status"] not in STATUSES:
            raise UsageError(f"status must be one of: {', '.join(STATUSES)}")
        if "stale_after" in values and parse_date(values["stale_after"]) is None:
            raise UsageError("stale_after must use YYYY-MM-DD")
        if "tags" in values:
            _strings(values, "tags")
        body = data["body"].encode("utf-8") if "body" in data else None
        if not creating and not keys and body is None:
            raise UsageError("no changes supplied")
        return cls(values, unset, add, remove, body, data.get("if_match"))

    def apply(self, metadata: CommentedMap) -> None:
        for key, value in self.values.items():
            dotted_set(metadata, key, value)
        for key in self.unset:
            dotted_unset(metadata, key)
        if self.add_tags or self.remove_tags:
            existing = metadata.get("tags", [])
            if not isinstance(existing, list) or not all(isinstance(tag, str) for tag in existing):
                raise OperationalError("existing tags field is not a list of strings")
            tags = dict.fromkeys([*existing, *self.add_tags])
            for tag in self.remove_tags:
                tags.pop(tag, None)
            if tags:
                metadata["tags"] = CommentedSeq(tags)
            else:
                metadata.pop("tags", None)


def _body_diagnostics(root: Path, document: Document) -> list[Diagnostic]:
    from okf_cli.inspection import document_citation_diagnostics, document_link_diagnostics

    return [
        *document_link_diagnostics(root, document),
        *document_citation_diagnostics(root, document),
    ]


def _new_body_warnings(root: Path, before: Document, after: Document) -> list[Diagnostic]:
    # Lines shift when a body changes, so a warning is matched by what it says, not where.
    existing = Counter((item.code, item.message) for item in _body_diagnostics(root, before))
    added: list[Diagnostic] = []
    for item in _body_diagnostics(root, after):
        key = (item.code, item.message)
        if existing[key]:
            existing[key] -= 1
        else:
            added.append(item)
    return added


def plan_update(
    root: Path, name: str, original: Document, change: Change
) -> tuple[Document, list[Diagnostic]]:
    if change.if_match is not None and change.if_match != original.identity:
        raise IdentityMismatch(name)
    body = original.body if change.body is None else change.body
    if change.values or change.unset or change.add_tags or change.remove_tags:
        # Keep the old metadata available for the before/after citation check.
        metadata = deepcopy(original.frontmatter)
        assert metadata is not None
        change.apply(metadata)
        raw = Document(original.path, b"", metadata, body, b"").render()
    else:
        raw = original.prefix + body
    proposed = parse_bytes(original.path, raw)
    check_body = change.body is not None or "sources" in change.values or "sources" in change.unset
    warnings = _new_body_warnings(root, original, proposed) if check_body else []
    return proposed, warnings
