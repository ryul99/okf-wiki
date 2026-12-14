"""Command adapters for single-document changes and recoverable moves."""

from __future__ import annotations

import argparse
import difflib
import sys
from collections.abc import Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from ruamel.yaml.comments import CommentedMap, CommentedSeq

from okf_cli.errors import OperationalError, UsageError
from okf_cli.metadata import normalize_verified, parse_date
from okf_cli.model import (
    TRANSACTION_PREFIX,
    Document,
    atomic_write,
    concept_id,
    concept_path,
    content_identity,
    parse_bytes,
    require_mutable_document,
)
from okf_cli.operations.update import Change, _body_diagnostics, plan_update

from .common import _format, _json, _root, _today, json_input, read_input


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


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
    from okf_cli.move import recover_transactions

    recovered = recover_transactions(root)
    if recovered:
        print(f"recovered interrupted transaction: {', '.join(recovered)}", file=sys.stderr)
    return root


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


def _change(args: argparse.Namespace, *, creating: bool = False) -> Change:
    data: dict[str, Any] = {}
    if args.input is not None:
        if (
            args.assign
            or args.body_file is not None
            or any(getattr(args, key, None) for key in ("unset", "add_tags", "remove_tags"))
        ):
            raise UsageError("do not mix --input with change flags")
        data = json_input(args.input)
    else:
        values: dict[str, str] = {}
        for entry in args.assign or []:
            key, sep, value = entry.partition("=")
            if not sep or key in values:
                raise UsageError("use --set KEY=VALUE once per key")
            values[key] = value
        data["set"] = values
        if args.body_file is not None:
            try:
                data["body"] = read_input(args.body_file).decode("utf-8")
            except UnicodeError as exc:
                raise UsageError("body content must be valid UTF-8") from exc
        if not creating:
            data.update(
                unset=args.unset or [],
                add_tags=args.add_tags or [],
                remove_tags=args.remove_tags or [],
            )
    if not creating and args.if_match is not None:
        if "if_match" in data:
            raise UsageError("supply if_match only once")
        data["if_match"] = args.if_match
    return Change.parse(data, creating=creating)


def cmd_create(args: argparse.Namespace) -> int:
    change = _change(args, creating=True)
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
    if args.generated_by is not None:
        metadata["generated"] = CommentedMap({"by": args.generated_by, "at": _utc_now()})
    if metadata.keys() & change.values.keys() or (args.tags and change.add_tags):
        raise UsageError("supply each initial metadata field only once")
    change.apply(metadata)
    body = change.body if change.body is not None else b"\n"
    raw = Document(path, b"", metadata, body, b"").render()
    warnings = _body_diagnostics(root, parse_bytes(path, raw)) if change.body is not None else []
    blocked = bool(warnings and args.warnings_as_errors)
    name = concept_id(root, path)
    payload = {
        "id": name,
        "path": path.relative_to(root).as_posix(),
        "generated_by": args.generated_by,
        "identity": content_identity(raw),
        "warnings": [w.as_dict() for w in warnings],
    }
    if args.format != "json":
        for warning in warnings:
            print(warning.as_text(), file=sys.stderr)
    if blocked:
        if args.format == "json":
            _json({**payload, "changed": False})
        return 1
    _finish_creation(args, path, raw, payload, name)
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    change = _change(args)
    root = _prepare_mutation(args)
    document, _ = require_mutable_document(root, args.concept)
    name = concept_id(root, document.path)
    proposed, warnings = plan_update(root, name, document, change)
    blocked = bool(warnings and args.warnings_as_errors)
    changed, written = _apply_mutation(args, document, proposed.raw, allowed=not blocked)
    if args.format == "json":
        _json(
            {
                "id": name,
                "changed": changed,
                "identity": proposed.identity if written else document.identity,
                "warnings": [w.as_dict() for w in warnings],
                **({"content": proposed.raw.decode("utf-8")} if args.dry_run else {}),
            }
        )
    else:
        for warning in warnings:
            print(warning.as_text(), file=sys.stderr)
    return int(blocked)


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


def cmd_move(args: argparse.Namespace) -> int:
    root = _prepare_mutation(args)
    from okf_cli.move import build_move_plan, execute_move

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
