"""Command-line interface for OKF bundles."""

from __future__ import annotations

import argparse
import difflib
import io
import json
import os
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Never, TypeVar

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from okf_cli import __version__
from okf_cli.diagnostics import Diagnostic
from okf_cli.errors import OkfError, OperationalError, UsageError
from okf_cli.inspection import (
    all_links,
    citation_diagnostics,
    document_citation_diagnostics,
    document_link_diagnostics,
    link_diagnostics,
    links_for_document,
)
from okf_cli.metadata import (
    LIFECYCLE_KEYS,
    STATUSES,
    TRUST_TIERS,
    Filters,
    dotted_get,
    dotted_set,
    dotted_unset,
    is_stale,
    latest_verification,
    normalize_verified,
    parse_date,
    status,
    trust_tier,
)
from okf_cli.model import (
    TRANSACTION_PREFIX,
    Bundle,
    Document,
    atomic_write,
    concept_id,
    concept_path,
    discover_root,
    iter_concepts,
    parse_bytes,
    parse_document,
    require_mutable_document,
    safe_resolve,
    yaml_plain,
)
from okf_cli.move import build_move_plan, execute_move, recover_transactions
from okf_cli.output import TableColumn, print_table
from okf_cli.pagination import Page, paginate
from okf_cli.validation import validate_bundle

Handler = Callable[[argparse.Namespace], int]
T = TypeVar("T")


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise UsageError(message)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _today(args: argparse.Namespace) -> date:
    value = getattr(args, "today", None)
    if value is None:
        return date.today()
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise UsageError("--today must use YYYY-MM-DD") from exc


def _root(args: argparse.Namespace, *, inspection: bool = False) -> Path:
    return discover_root(Path.cwd(), getattr(args, "root", None), inspection=inspection)


def _format(args: argparse.Namespace) -> str:
    return str(getattr(args, "format", "text"))


def _json(value: Any) -> None:
    print(json.dumps(yaml_plain(value), ensure_ascii=False, sort_keys=False, separators=(",", ":")))


def _paginate(args: argparse.Namespace, items: list[T]) -> Page[T]:
    page = paginate(items, limit=args.limit, offset=args.offset)
    if _format(args) != "json" and page.has_more:
        print(
            f"note: more items available; continue with --limit {args.limit} "
            f"--offset {page.next_offset}",
            file=sys.stderr,
        )
    return page


def _print_page_json(args: argparse.Namespace, page: Page[Any], items: Any) -> None:
    if args.limit is not None or args.offset is not None:
        _json({"items": items, "has_more": page.has_more, "next_offset": page.next_offset})
    else:
        _json(items)


def _yaml_text(value: Any) -> str:
    output = io.StringIO()
    yaml = YAML()
    yaml.width = 4096
    yaml.dump(value, output)
    return output.getvalue()


def _print_diff(document: Document, proposed: bytes) -> None:
    before = document.raw.decode("utf-8").splitlines(keepends=True)
    after = proposed.decode("utf-8").splitlines(keepends=True)
    sys.stdout.writelines(
        difflib.unified_diff(before, after, fromfile=str(document.path), tofile=str(document.path))
    )


def _apply_mutation(
    args: argparse.Namespace, document: Document, proposed: bytes, *, allowed: bool = True
) -> tuple[bool, bool]:
    """Show or write a proposed file and report whether it changed and was written."""

    changed = proposed != document.raw and allowed
    written = changed and not args.dry_run
    if args.dry_run and _format(args) != "json":
        _print_diff(document, proposed)
    elif written:
        atomic_write(document.path, proposed, expected_identity=document.identity)
    return changed, written


def _finish_mutation(
    root: Path,
    args: argparse.Namespace,
    document: Document,
    fields: Mapping[str, Any],
) -> None:
    changed, _ = _apply_mutation(args, document, document.render())
    if _format(args) == "json":
        _json({"id": concept_id(root, document.path), **fields, "changed": changed})


def _finish_creation(
    args: argparse.Namespace, path: Path, content: bytes, payload: dict[str, Any], message: str
) -> None:
    if not args.dry_run:
        atomic_write(path, content)
    if _format(args) == "json":
        result = {**payload, "changed": True}
        if args.dry_run:
            result["content"] = content.decode()
        _json(result)
    elif args.dry_run:
        sys.stdout.buffer.write(content)
    else:
        print(message)


def _prepare_mutation(args: argparse.Namespace) -> Path:
    root = _root(args)
    if getattr(args, "dry_run", False):
        pending = sorted(root.glob(f"{TRANSACTION_PREFIX}*"))
        if pending:
            raise OperationalError(
                "an interrupted transaction must be recovered by a non-dry-run mutation first"
            )
        return root
    recovered = recover_transactions(root)
    if recovered:
        print(f"recovered interrupted transaction: {', '.join(recovered)}", file=sys.stderr)
    return root


def _target_path(root: Path, value: str | None) -> Path | None:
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


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def _non_negative_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a non-negative integer") from exc
    if number < 0:
        raise argparse.ArgumentTypeError("must be a non-negative integer")
    return number


def _filters(args: argparse.Namespace) -> Filters:
    due = getattr(args, "due_before", None)
    try:
        due_date = date.fromisoformat(due) if due else None
    except ValueError as exc:
        raise UsageError("--due-before must use YYYY-MM-DD") from exc
    return Filters(
        getattr(args, "filter_type", None),
        getattr(args, "tag", None),
        getattr(args, "status", None),
        getattr(args, "trust", None),
        getattr(args, "stale", False),
        due_date,
    )


def _record(root: Path, path: Path, metadata: Mapping[str, Any], today: date) -> dict[str, Any]:
    stale = is_stale(metadata, today)
    latest = latest_verification(metadata)
    return {
        "id": concept_id(root, path),
        "type": metadata.get("type"),
        "title": metadata.get("title") or path.stem,
        "status": status(metadata),
        "trust": trust_tier(metadata),
        "freshness": "stale" if stale else "fresh",
        "stale_after": yaml_plain(metadata.get("stale_after")),
        "latest_verification": latest.isoformat() if latest else None,
        "tags": yaml_plain(metadata.get("tags", [])),
    }


def cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.path or getattr(args, "root", None) or ".").expanduser().resolve()
    index = target / "index.md"
    if index.exists():
        raise UsageError(f"refusing to overwrite existing file: {index}")
    content = f'---\nokf_version: "{args.version}"\n---\n\n# Concepts\n'.encode()
    _finish_creation(
        args,
        index,
        content,
        {"path": str(index), "version": args.version},
        f"initialized OKF bundle at {target}",
    )
    return 0


def cmd_new(args: argparse.Namespace) -> int:
    root = _prepare_mutation(args)
    path = concept_path(root, args.concept)
    if path.exists():
        raise UsageError(f"refusing to overwrite existing file: {path}")
    if not args.concept_type.strip():
        raise UsageError("--type must be non-empty")
    metadata = CommentedMap()
    metadata["type"] = args.concept_type
    for name in ("title", "description", "resource"):
        value = getattr(args, name)
        if value is not None:
            metadata[name] = value
    if args.tags:
        metadata["tags"] = CommentedSeq(dict.fromkeys(args.tags))
    if args.status is not None:
        metadata["status"] = args.status
    if args.generated_by is not None:
        metadata["generated"] = CommentedMap({"by": args.generated_by, "at": _utc_now()})
    _finish_creation(
        args,
        path,
        Document(path, b"", metadata, b"\n", b"").render(),
        {
            "id": concept_id(root, path),
            "path": path.relative_to(root).as_posix(),
            "generated_by": args.generated_by,
        },
        concept_id(root, path),
    )
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    root = _root(args, inspection=True)
    target = _target_path(root, args.path)
    today = _today(args)
    filters = _filters(args)
    records: list[dict[str, Any]] = []
    for path in iter_concepts(root, target):
        document = parse_document(path)
        if document.frontmatter is not None and filters.matches(document.frontmatter, today):
            records.append(_record(root, path, document.frontmatter, today))
    page = _paginate(args, records)
    if _format(args) == "json":
        _print_page_json(args, page, page.items)
    else:
        print_table(
            (
                TableColumn("ID", style="cyan", ratio=2),
                TableColumn("Type", ratio=1),
                TableColumn("Title", ratio=2),
                TableColumn("Status", no_wrap=True),
                TableColumn("Trust", no_wrap=True),
                TableColumn("Freshness", no_wrap=True),
            ),
            (
                (
                    item["id"],
                    item["type"],
                    item["title"],
                    item["status"],
                    item["trust"],
                    item["freshness"],
                )
                for item in page.items
            ),
        )
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    root = _root(args, inspection=True)
    path = concept_path(root, args.concept, allow_reserved=True)
    document = parse_document(path)
    if _format(args) == "json":
        _json(
            {
                "id": concept_id(root, path),
                "identity": document.identity,
                "frontmatter": document.frontmatter,
                "body": document.text_body,
                "source": document.raw.decode("utf-8"),
            }
        )
    else:
        sys.stdout.buffer.write(document.raw)
    return 0


def cmd_body_get(args: argparse.Namespace) -> int:
    root = _root(args, inspection=True)
    path = concept_path(root, args.concept, allow_reserved=True)
    document = parse_document(path)
    if _format(args) == "json":
        _json(
            {
                "id": concept_id(root, path),
                "identity": document.identity,
                "body": document.text_body,
            }
        )
    else:
        sys.stdout.buffer.write(document.body)
    return 0


# A type is shared by many concepts, so matching one says little about relevance.
SEARCH_FIELD_WEIGHTS = {"title": 8, "id": 8, "tags": 6, "description": 4, "type": 2, "body": 2}


def cmd_search(args: argparse.Namespace) -> int:
    root = _root(args, inspection=True)
    today = _today(args)
    filters = _filters(args)
    phrase = args.query if args.case_sensitive else args.query.casefold()
    terms = phrase.split() or [phrase]
    needles = list(dict.fromkeys((phrase, *terms)))
    ranked: list[tuple[int, int, str, str | None, list[dict[str, Any]]]] = []
    for path in iter_concepts(root):
        document = parse_document(path)
        metadata = document.frontmatter
        if metadata is None or not filters.matches(metadata, today):
            continue
        concept = concept_id(root, path)
        candidates: list[tuple[str, str, int | None]] = [("id", concept, None)]
        for field in ("type", "title", "description"):
            if isinstance(metadata.get(field), str):
                candidates.append((field, metadata[field], None))
        tags = metadata.get("tags", [])
        if isinstance(tags, list):
            candidates.extend(("tags", tag, None) for tag in tags if isinstance(tag, str))
        if not args.metadata_only:
            first_body_line = document.prefix.count(b"\n") + 1
            candidates.extend(
                ("body", line, number)
                for number, line in enumerate(
                    document.text_body.splitlines(), start=first_body_line
                )
            )
        matches: list[dict[str, Any]] = []
        weights: dict[str, int] = {}
        for field, text, line_number in candidates:
            haystack = text if args.case_sensitive else text.casefold()
            positions = {needle: haystack.find(needle) for needle in needles if needle in haystack}
            if not positions:
                continue
            for needle in positions:
                # Tags are nearly always exact, so an exact match may only break
                # ties within its field tier, never lift it into the next one.
                weight = SEARCH_FIELD_WEIGHTS[field] + (haystack.strip() == needle)
                weights[needle] = max(weights.get(needle, 0), weight)
            anchor = phrase if phrase in positions else min(positions, key=positions.__getitem__)
            position = positions[anchor]
            matches.append(
                {
                    "field": field,
                    "excerpt": text[max(0, position - 40) : position + len(anchor) + 40],
                    "line": line_number,
                }
            )
        if matches:
            matches.sort(
                key=lambda match: (
                    -SEARCH_FIELD_WEIGHTS[match["field"]],
                    match["field"] != "title",
                )
            )
            coverage = sum(term in weights for term in terms)
            title = metadata["title"] if isinstance(metadata.get("title"), str) else None
            ranked.append((coverage, sum(weights.values()), concept, title, matches))
    # Coverage outranks field weight: a title hit on one word should not bury a
    # concept that contains everything the query asked for.
    ranked.sort(key=lambda item: (-item[0], -item[1], item[2]))
    page = _paginate(args, ranked)
    if _format(args) == "json":
        _print_page_json(
            args,
            page,
            [
                {
                    "id": concept,
                    "title": title,
                    "match_count": len(matches),
                    **({"matches": matches} if args.with_matches else {}),
                }
                for _, _, concept, title, matches in page.items
            ],
        )
    else:
        rows: list[tuple[str, str, str]] = []
        for _, _, concept, _, matches in page.items:
            shown = matches if args.with_matches else matches[:1]
            hidden = len(matches) - len(shown)
            suffix = f" (+{hidden} more)" if hidden else ""
            rows.extend(
                (
                    f"{concept}:{match['line']}" if match["line"] is not None else concept,
                    match["field"],
                    f"{match['excerpt']}{suffix}",
                )
                for match in shown
            )
        print_table(
            (
                TableColumn("Location", style="cyan", ratio=2),
                TableColumn("Field", style="magenta", no_wrap=True),
                TableColumn("Match", ratio=5),
            ),
            rows,
        )
    return 0


def _parse_meta_value(raw: str, value_type: str | None) -> Any:
    if value_type is None:
        lowered = raw.lower()
        ambiguous = (
            lowered in {"true", "false", "null", "yes", "no"}
            or raw.startswith(("{", "["))
            or parse_date(raw) is not None
        )
        try:
            float(raw)
            ambiguous = True
        except ValueError:
            pass
        if ambiguous:
            raise UsageError("ambiguous scalar requires explicit --type")
        return raw
    if value_type == "string":
        return raw
    if value_type == "number":
        try:
            number = (
                float(raw)
                if any(character in raw.lower() for character in (".", "e"))
                else int(raw)
            )
        except ValueError as exc:
            raise UsageError("value is not a valid number") from exc
        return number
    if value_type == "boolean":
        if raw.lower() not in {"true", "false"}:
            raise UsageError("boolean value must be true or false")
        return raw.lower() == "true"
    if value_type == "date":
        parsed = parse_date(raw)
        if parsed is None:
            raise UsageError("date value must use YYYY-MM-DD")
        return parsed
    try:
        parsed_json = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise UsageError(f"invalid JSON value: {exc.msg}") from exc
    if not isinstance(parsed_json, dict | list):
        raise UsageError("--type json requires an object or array")
    return parsed_json


def cmd_meta_get(args: argparse.Namespace) -> int:
    root = _root(args, inspection=True)
    _, metadata = require_mutable_document(root, args.concept)
    value = metadata if args.key is None else dotted_get(metadata, args.key)
    if _format(args) == "json":
        _json(value)
    elif isinstance(value, Mapping | list):
        sys.stdout.write(_yaml_text(value))
    else:
        print(yaml_plain(value))
    return 0


def cmd_meta_set(args: argparse.Namespace) -> int:
    root = _prepare_mutation(args)
    document, metadata = require_mutable_document(root, args.concept)
    value = _parse_meta_value(args.value, args.value_type)
    if args.key == "type" and (not isinstance(value, str) or not value.strip()):
        raise UsageError("type must remain a non-empty string")
    dotted_set(metadata, args.key, value)
    _finish_mutation(root, args, document, {"key": args.key, "value": value})
    return 0


def cmd_meta_unset(args: argparse.Namespace) -> int:
    if args.key == "type" or args.key.startswith("type."):
        raise UsageError("the required type field cannot be removed")
    root = _prepare_mutation(args)
    document, metadata = require_mutable_document(root, args.concept)
    dotted_unset(metadata, args.key)
    _finish_mutation(root, args, document, {"key": args.key})
    return 0


def _read_body_input(source: str | None) -> bytes:
    if source is not None:
        try:
            content = Path(source).expanduser().read_bytes()
        except OSError as exc:
            raise OperationalError(f"cannot read {source}: {exc}") from exc
    elif sys.stdin is None or sys.stdin.isatty():
        raise UsageError("pass --from-file or pipe the body content through stdin")
    else:
        content = sys.stdin.buffer.read()
    try:
        content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise UsageError("body content must be valid UTF-8") from exc
    return content


def _body_diagnostics(root: Path, document: Document) -> list[Diagnostic]:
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


def cmd_body_set(args: argparse.Namespace) -> int:
    root = _prepare_mutation(args)
    document, _ = require_mutable_document(root, args.concept)
    if args.if_match is not None and args.if_match != document.identity:
        raise OperationalError(f"{document.path}: content identity does not match --if-match")
    body = _read_body_input(args.from_file)
    proposed = parse_bytes(document.path, document.prefix + body)
    warnings = _new_body_warnings(root, document, proposed)
    is_blocked = bool(args.warnings_as_errors and warnings)
    is_changed, is_written = _apply_mutation(args, document, proposed.raw, allowed=not is_blocked)
    if _format(args) == "json":
        payload: dict[str, Any] = {
            "id": concept_id(root, document.path),
            "changed": is_changed,
            "identity": proposed.identity if is_written else document.identity,
            "warnings": [item.as_dict() for item in warnings],
        }
        if args.dry_run:
            payload["body"] = body.decode("utf-8")
        _json(payload)
    else:
        for item in warnings:
            print(item.as_text(), file=sys.stderr)
    if is_blocked:
        print("error: new warnings block the body write (--warnings-as-errors)", file=sys.stderr)
        return 1
    return 0


def cmd_tag_list(args: argparse.Namespace) -> int:
    root = _root(args, inspection=True)
    target = _target_path(root, args.path)
    counts: dict[str, int] = {}
    for path in iter_concepts(root, target):
        document = parse_document(path)
        if document.frontmatter is None:
            continue
        tags = document.frontmatter.get("tags", [])
        if not isinstance(tags, list):
            continue
        unique_tags = {tag for tag in tags if isinstance(tag, str) and tag}
        for tag in unique_tags:
            counts[tag] = counts.get(tag, 0) + 1

    page = _paginate(args, sorted(counts))
    if _format(args) == "json":
        _print_page_json(
            args,
            page,
            [{"tag": tag, "count": counts[tag]} for tag in page.items]
            if args.counts
            else page.items,
        )
    elif args.counts and page.items:
        print_table(
            (
                TableColumn("Tag", style="cyan", ratio=1),
                TableColumn("Count", no_wrap=True),
            ),
            ((tag, counts[tag]) for tag in page.items),
        )
    else:
        for tag in page.items:
            print(tag)
    return 0


def cmd_tag(args: argparse.Namespace) -> int:
    root = _prepare_mutation(args)
    document, metadata = require_mutable_document(root, args.concept)
    existing = metadata.get("tags", [])
    if not isinstance(existing, list) or not all(isinstance(tag, str) for tag in existing):
        raise OperationalError("existing tags field is not a list of strings")
    tags = list(existing)
    if args.tag_action == "add":
        tags.extend(tag for tag in args.tags if tag not in tags)
    else:
        removal = set(args.tags)
        tags = [tag for tag in tags if tag not in removal]
    if tags:
        metadata["tags"] = CommentedSeq(tags)
    else:
        metadata.pop("tags", None)
    _finish_mutation(root, args, document, {"tags": tags})
    return 0


def cmd_source_list(args: argparse.Namespace) -> int:
    root = _root(args, inspection=True)
    _, metadata = require_mutable_document(root, args.concept)
    sources = metadata.get("sources", [])
    if (args.limit is not None or args.offset is not None) and not isinstance(sources, list):
        raise OperationalError("existing sources field is not a list")
    page = _paginate(args, sources)
    if _format(args) == "json":
        _print_page_json(args, page, page.items)
    elif page.items:
        sys.stdout.write(_yaml_text(page.items))
    return 0


def cmd_source_add(args: argparse.Namespace) -> int:
    root = _prepare_mutation(args)
    document, metadata = require_mutable_document(root, args.concept)
    if not args.resource.strip():
        raise UsageError("--resource must be non-empty")
    sources = metadata.get("sources", [])
    if not isinstance(sources, list):
        raise OperationalError("existing sources field is not a list")
    if args.source_id is not None and any(
        isinstance(source, Mapping) and source.get("id") == args.source_id for source in sources
    ):
        raise UsageError(f"duplicate source ID: {args.source_id}")
    source = CommentedMap()
    for field, value in (
        ("id", args.source_id),
        ("resource", args.resource),
        ("title", args.title),
        ("author", args.author),
        ("usage_count", args.usage_count),
        ("last_modified", args.last_modified),
    ):
        if value is not None:
            source[field] = value
    if (args.usage_from is None) != (args.usage_to is None):
        raise UsageError("--usage-from and --usage-to must be supplied together")
    if args.usage_from is not None:
        for value in (args.usage_from, args.usage_to):
            if parse_date(value) is None:
                raise UsageError("usage window dates must use YYYY-MM-DD")
        source["usage_window"] = CommentedMap({"from": args.usage_from, "to": args.usage_to})
        if date.fromisoformat(args.usage_from) > date.fromisoformat(args.usage_to):
            raise UsageError("--usage-from must not be after --usage-to")
    if args.last_modified is not None and parse_date(args.last_modified) is None:
        raise UsageError("--last-modified must use YYYY-MM-DD")
    if args.usage_count is not None and args.usage_count < 0:
        raise UsageError("--usage-count must be non-negative")
    updated = CommentedSeq(sources)
    updated.append(source)
    metadata["sources"] = updated
    _finish_mutation(root, args, document, {"added": source})
    return 0


def cmd_source_remove(args: argparse.Namespace) -> int:
    root = _prepare_mutation(args)
    document, metadata = require_mutable_document(root, args.concept)
    sources = metadata.get("sources", [])
    if not isinstance(sources, list):
        raise OperationalError("existing sources field is not a list")
    updated = [
        source
        for source in sources
        if not (
            isinstance(source, Mapping)
            and (
                (args.source_id is not None and source.get("id") == args.source_id)
                or (args.resource is not None and source.get("resource") == args.resource)
            )
        )
    ]
    if updated:
        metadata["sources"] = CommentedSeq(updated)
    else:
        metadata.pop("sources", None)
    removed = len(sources) - len(updated)
    _finish_mutation(root, args, document, {"removed": removed})
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    root = _prepare_mutation(args)
    document, metadata = require_mutable_document(root, args.concept)
    if not args.by.strip():
        raise UsageError("--by must be non-empty")
    at = args.at or _utc_now()
    try:
        parsed_at = datetime.fromisoformat(at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise UsageError("--at must be an ISO 8601 datetime") from exc
    if parsed_at.tzinfo is None:
        at = parsed_at.replace(tzinfo=UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    events = normalize_verified(metadata.get("verified"))
    events.append(CommentedMap({"by": args.by, "at": at}))
    metadata["verified"] = CommentedSeq(events)
    _finish_mutation(root, args, document, {"verification": events[-1]})
    return 0


def cmd_lifecycle_mutate(args: argparse.Namespace) -> int:
    root = _prepare_mutation(args)
    document, metadata = require_mutable_document(root, args.concept)
    fields: dict[str, Any] = {"key": args.key}
    if args.lifecycle_action == "unset":
        metadata.pop(args.key, None)
    else:
        if args.key == "status" and args.value not in STATUSES:
            raise UsageError(f"status must be one of: {', '.join(sorted(STATUSES))}")
        if args.key == "stale_after" and parse_date(args.value) is None:
            raise UsageError("stale_after must use YYYY-MM-DD")
        metadata[args.key] = args.value
        fields["value"] = args.value
    _finish_mutation(root, args, document, fields)
    return 0


def cmd_links(args: argparse.Namespace) -> int:
    root = _root(args, inspection=True)
    if args.links_action == "outgoing":
        path = concept_path(root, args.concept)
        records = links_for_document(root, parse_document(path))
    else:
        target = concept_path(root, args.concept)
        records = [
            record
            for record in all_links(Bundle(root))
            if record.resolved_path == target.relative_to(root).as_posix()
        ]
    page = _paginate(args, records)
    if _format(args) == "json":
        _print_page_json(args, page, [record.as_dict() for record in page.items])
    else:
        print_table(
            (
                TableColumn("Source", style="cyan", ratio=2),
                TableColumn("Destination", ratio=2),
                TableColumn("Resolved", ratio=2),
            ),
            (
                (
                    f"{record.source}:{record.line}",
                    record.destination,
                    record.resolved_path or "external",
                )
                for record in page.items
            ),
        )
    return 0


def _report_check(args: argparse.Namespace, diagnostics: list[Diagnostic]) -> int:
    if _format(args) == "json":
        _json({"diagnostics": [item.as_dict() for item in diagnostics]})
    else:
        for item in diagnostics:
            print(item.as_text())
    return 1 if args.warnings_as_errors and diagnostics else 0


def cmd_links_check(args: argparse.Namespace) -> int:
    root = _root(args, inspection=True)
    return _report_check(args, link_diagnostics(Bundle(root), _target_path(root, args.path)))


def cmd_citations(args: argparse.Namespace) -> int:
    root = _root(args, inspection=True)
    return _report_check(args, citation_diagnostics(Bundle(root), _target_path(root, args.path)))


def cmd_validate(args: argparse.Namespace) -> int:
    root = _root(args, inspection=True)
    diagnostics = validate_bundle(Bundle(root), _target_path(root, args.path), _today(args))
    errors = [item for item in diagnostics if item.severity == "error"]
    warnings = [item for item in diagnostics if item.severity == "warning"]
    if _format(args) == "json":
        _json(
            {
                "valid": not errors,
                "errors": len(errors),
                "warnings": len(warnings),
                "diagnostics": [item.as_dict() for item in diagnostics],
            }
        )
    else:
        for item in diagnostics:
            print(item.as_text())
        print(f"{len(errors)} error(s), {len(warnings)} warning(s)")
    return 1 if errors or (args.warnings_as_errors and warnings) else 0


def cmd_move(args: argparse.Namespace) -> int:
    root = _prepare_mutation(args)
    plan = build_move_plan(root, args.source, args.destination, _today(args))
    if not args.dry_run:
        execute_move(root, plan, _today(args))
    if _format(args) == "json":
        _json({**plan.as_dict(), "changed": True})
    elif args.dry_run:
        print(f"move {plan.source} -> {plan.destination}")
        for change in plan.changes:
            print(
                f"{change.file}: {change.kind} {change.location}: {change.before} -> {change.after}"
            )
    else:
        print(f"moved {plan.source} -> {plan.destination}")
    return 0


def _common(
    parser: argparse.ArgumentParser,
    *,
    today: bool = False,
    formats: tuple[str, ...] = ("text", "json"),
) -> None:
    parser.add_argument("--root", default=argparse.SUPPRESS)
    parser.add_argument("--format", choices=formats, default=argparse.SUPPRESS)
    if today:
        parser.add_argument("--today", default=argparse.SUPPRESS)


def _dry(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--dry-run", action="store_true")


def _add_pagination(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--limit", type=_positive_int, help="Maximum number of items to return.")
    parser.add_argument(
        "--offset", type=_non_negative_int, help="Number of items to skip (default: 0)."
    )


def _add_filters(parser: argparse.ArgumentParser, *, today: bool = True) -> None:
    parser.add_argument("--type", dest="filter_type")
    parser.add_argument("--tag")
    parser.add_argument("--status", choices=STATUSES)
    parser.add_argument("--trust", choices=TRUST_TIERS)
    parser.add_argument("--stale", action="store_true")
    parser.add_argument("--due-before")
    _common(parser, today=today)


def _command(
    commands: argparse._SubParsersAction[ArgumentParser],
    name: str,
    description: str,
) -> ArgumentParser:
    return commands.add_parser(name, help=description, description=description)


def build_parser() -> ArgumentParser:
    parser = ArgumentParser(prog="okf", description="Manage an Open Knowledge Format bundle")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--root")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--today")
    commands = parser.add_subparsers(dest="command", required=True)

    init = _command(commands, "init", "Initialize a new OKF bundle.")
    init.add_argument("path", nargs="?")
    init.add_argument("--version", default="0.2")
    _common(init)
    _dry(init)
    init.set_defaults(handler=cmd_init)

    new = _command(commands, "new", "Create a new concept.")
    new.add_argument("concept")
    new.add_argument("--type", dest="concept_type", required=True)
    new.add_argument("--title")
    new.add_argument("--description")
    new.add_argument("--resource")
    new.add_argument("--tag", dest="tags", action="append", default=[])
    new.add_argument("--status", choices=STATUSES)
    new.add_argument("--generated-by", default=os.environ.get("OKF_ACTOR"))
    _common(new)
    _dry(new)
    new.set_defaults(handler=cmd_new)

    listing = _command(commands, "list", "List concepts in the bundle.")
    listing.add_argument("path", nargs="?")
    _add_filters(listing)
    _add_pagination(listing)
    listing.set_defaults(handler=cmd_list)

    show = _command(commands, "show", "Show a concept's contents.")
    show.add_argument("concept")
    _common(show)
    show.set_defaults(handler=cmd_show)

    search = _command(commands, "search", "Search concept metadata and content.")
    search.add_argument("query")
    search.add_argument("--metadata-only", action="store_true")
    search.add_argument("--case-sensitive", action="store_true")
    search.add_argument("--with-matches", action="store_true")
    _add_pagination(search)
    _add_filters(search)
    search.set_defaults(handler=cmd_search)

    meta = _command(commands, "meta", "Read or update concept metadata.")
    meta_commands = meta.add_subparsers(dest="meta_action", required=True)
    meta_get = _command(meta_commands, "get", "Get metadata from a concept.")
    meta_get.add_argument("concept")
    meta_get.add_argument("key", nargs="?")
    _common(meta_get)
    meta_get.set_defaults(handler=cmd_meta_get)
    meta_set = _command(meta_commands, "set", "Set a metadata value on a concept.")
    meta_set.add_argument("concept")
    meta_set.add_argument("key")
    meta_set.add_argument("value")
    meta_set.add_argument(
        "--type", dest="value_type", choices=("string", "number", "boolean", "date", "json")
    )
    _common(meta_set)
    _dry(meta_set)
    meta_set.set_defaults(handler=cmd_meta_set)
    meta_unset = _command(meta_commands, "unset", "Remove a metadata value from a concept.")
    meta_unset.add_argument("concept")
    meta_unset.add_argument("key")
    _common(meta_unset)
    _dry(meta_unset)
    meta_unset.set_defaults(handler=cmd_meta_unset)

    body = _command(commands, "body", "Read or replace a concept's Markdown body.")
    body_commands = body.add_subparsers(dest="body_action", required=True)
    body_get = _command(body_commands, "get", "Print a concept's Markdown body.")
    body_get.add_argument("concept")
    _common(body_get)
    body_get.set_defaults(handler=cmd_body_get)
    body_set = _command(body_commands, "set", "Replace a concept's body from a file or stdin.")
    body_set.add_argument("concept")
    body_set.add_argument("--from-file")
    body_set.add_argument("--if-match")
    body_set.add_argument("--warnings-as-errors", action="store_true")
    _common(body_set)
    _dry(body_set)
    body_set.set_defaults(handler=cmd_body_set)

    tag = _command(commands, "tag", "List, add, or remove concept tags.")
    tag_commands = tag.add_subparsers(dest="tag_action", required=True)
    tag_list = _command(tag_commands, "list", "List tags in the bundle.")
    tag_list.add_argument("path", nargs="?")
    tag_list.add_argument("--counts", action="store_true")
    _common(tag_list)
    _add_pagination(tag_list)
    tag_list.set_defaults(handler=cmd_tag_list)
    tag_descriptions = {
        "add": "Add tags to a concept.",
        "remove": "Remove tags from a concept.",
    }
    for action, description in tag_descriptions.items():
        action_parser = _command(tag_commands, action, description)
        action_parser.add_argument("concept")
        action_parser.add_argument("tags", nargs="+")
        _common(action_parser)
        _dry(action_parser)
        action_parser.set_defaults(handler=cmd_tag)

    source = _command(commands, "source", "Manage a concept's sources.")
    source_commands = source.add_subparsers(dest="source_action", required=True)
    source_list = _command(source_commands, "list", "List sources for a concept.")
    source_list.add_argument("concept")
    _common(source_list)
    _add_pagination(source_list)
    source_list.set_defaults(handler=cmd_source_list)
    source_add = _command(source_commands, "add", "Add a source to a concept.")
    source_add.add_argument("concept")
    source_add.add_argument("--resource", required=True)
    source_add.add_argument("--id", dest="source_id")
    source_add.add_argument("--title")
    source_add.add_argument("--author")
    source_add.add_argument("--usage-count", type=int)
    source_add.add_argument("--last-modified")
    source_add.add_argument("--usage-from")
    source_add.add_argument("--usage-to")
    _common(source_add)
    _dry(source_add)
    source_add.set_defaults(handler=cmd_source_add)
    source_remove = _command(source_commands, "remove", "Remove a source from a concept.")
    source_remove.add_argument("concept")
    source_choice = source_remove.add_mutually_exclusive_group(required=True)
    source_choice.add_argument("--id", dest="source_id")
    source_choice.add_argument("--resource")
    _common(source_remove)
    _dry(source_remove)
    source_remove.set_defaults(handler=cmd_source_remove)

    verify = _command(commands, "verify", "Record a concept verification.")
    verify.add_argument("concept")
    verify.add_argument("--by", required=True)
    verify.add_argument("--at")
    _common(verify)
    _dry(verify)
    verify.set_defaults(handler=cmd_verify)

    lifecycle = _command(commands, "lifecycle", "Manage concept lifecycle state.")
    lifecycle_commands = lifecycle.add_subparsers(dest="lifecycle_action", required=True)
    lifecycle_set = _command(
        lifecycle_commands, "set", "Set a concept's lifecycle status or stale date."
    )
    lifecycle_set.add_argument("concept")
    lifecycle_set.add_argument("key", choices=LIFECYCLE_KEYS)
    lifecycle_set.add_argument("value")
    _common(lifecycle_set)
    _dry(lifecycle_set)
    lifecycle_set.set_defaults(handler=cmd_lifecycle_mutate)
    lifecycle_unset = _command(
        lifecycle_commands, "unset", "Remove a concept's lifecycle status or stale date."
    )
    lifecycle_unset.add_argument("concept")
    lifecycle_unset.add_argument("key", choices=LIFECYCLE_KEYS)
    _common(lifecycle_unset)
    _dry(lifecycle_unset)
    lifecycle_unset.set_defaults(handler=cmd_lifecycle_mutate)

    links = _command(commands, "links", "Inspect links between concepts.")
    links_commands = links.add_subparsers(dest="links_action", required=True)
    link_descriptions = {
        "outgoing": "List links from a concept.",
        "backlinks": "List links to a concept.",
    }
    for action, description in link_descriptions.items():
        action_parser = _command(links_commands, action, description)
        action_parser.add_argument("concept")
        _common(action_parser)
        _add_pagination(action_parser)
        action_parser.set_defaults(handler=cmd_links)
    links_check = _command(links_commands, "check", "Check links for problems.")
    links_check.add_argument("path", nargs="?")
    links_check.add_argument("--warnings-as-errors", action="store_true")
    _common(links_check)
    links_check.set_defaults(handler=cmd_links_check)

    citations = _command(commands, "citations", "Inspect source citations.")
    citations_commands = citations.add_subparsers(dest="citations_action", required=True)
    citations_check = _command(citations_commands, "check", "Check citations for problems.")
    citations_check.add_argument("path", nargs="?")
    citations_check.add_argument("--warnings-as-errors", action="store_true")
    _common(citations_check)
    citations_check.set_defaults(handler=cmd_citations)

    validate = _command(commands, "validate", "Validate an OKF bundle or path.")
    validate.add_argument("path", nargs="?")
    validate.add_argument("--warnings-as-errors", action="store_true")
    _common(validate, today=True)
    validate.set_defaults(handler=cmd_validate)

    move = _command(commands, "move", "Move a concept and update its links.")
    move.add_argument("source")
    move.add_argument("destination")
    _common(move, today=True)
    _dry(move)
    move.set_defaults(handler=cmd_move)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    try:
        parser = build_parser()
        args = parser.parse_args(argv)
        handler: Handler = args.handler
        return handler(args)
    except OkfError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code
    except BrokenPipeError:
        return 0
    except (OSError, UnicodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3
    except Exception as exc:
        print(f"error: unexpected failure: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
