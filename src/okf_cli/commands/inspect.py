"""Bundle checks and relationship summaries."""

from __future__ import annotations

import argparse

from okf_cli.errors import UsageError
from okf_cli.model import Bundle, concept_id, concept_path, iter_concepts, parse_document
from okf_cli.operations.read import target_path
from okf_cli.output import TableColumn, print_table

from .common import _format, _json, _paginate, _print_page_json, _root, _today


def cmd_tags(args: argparse.Namespace) -> int:
    root = _root(args, inspection=True)
    target = target_path(root, args.path)
    counts: dict[str, int] = {}
    for path in iter_concepts(root, target):
        document = parse_document(path, mode="plain")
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


def cmd_links(args: argparse.Namespace) -> int:
    from okf_cli.inspection import all_links, links_for_document

    root = _root(args, inspection=True)
    path = concept_path(root, args.concept)
    bundle = Bundle(root)
    records = (
        links_for_document(root, bundle.document(path)) if args.direction != "incoming" else []
    )
    if args.direction != "outgoing":
        target = path.relative_to(root).as_posix()
        source = concept_id(root, path)
        records.extend(
            record
            for record in all_links(bundle)
            if record.resolved_path == target
            and not (args.direction == "both" and record.source == source)
        )
    page = _paginate(args, records)
    if _format(args) == "json":
        _print_page_json(page, [record.as_dict() for record in page.items])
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


def cmd_check(args: argparse.Namespace) -> int:
    from okf_cli.inspection import citation_diagnostics, link_diagnostics
    from okf_cli.validation import validate_bundle

    root = _root(args, inspection=True)
    bundle = Bundle(root)
    path = target_path(root, args.path)
    if args.only is None:
        diagnostics = validate_bundle(bundle, path, _today(args))
    else:
        selected = set(args.only.split(","))
        if selected - {"links", "citations"}:
            raise UsageError("--only accepts links,citations")
        diagnostics = link_diagnostics(bundle, path) if "links" in selected else []
        if "citations" in selected:
            diagnostics.extend(citation_diagnostics(bundle, path))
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
        if args.only is None:
            print(f"{len(errors)} error(s), {len(warnings)} warning(s)")
    return 1 if errors or (args.warnings_as_errors and warnings) else 0
