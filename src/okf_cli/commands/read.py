"""Translate read arguments to projections and render them."""

from __future__ import annotations

import argparse
import io
import sys
from datetime import date
from typing import Any

from okf_cli.errors import UsageError
from okf_cli.metadata import Filters, dotted_get
from okf_cli.operations.read import (
    DEFAULT_GET,
    DEFAULT_LIST,
    DEFAULT_SEARCH,
    SEARCH_WEIGHTS,
    Search,
    Target,
    fields,
    get,
    query,
    targets,
)
from okf_cli.output import TableColumn, print_table

from .common import _format, _paginate, _print_page_json, _root, _today, json_input


def _yaml_text(value: Any) -> str:
    from ruamel.yaml import YAML

    output = io.StringIO()
    yaml = YAML()
    yaml.width = 4096
    yaml.dump(value, output)
    return output.getvalue()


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


def _render(
    args: argparse.Namespace, records: list[dict[str, Any]], selected: tuple[str, ...]
) -> int:
    page = _paginate(args, records)
    if _format(args) == "json":
        _print_page_json(page, page.items)
    elif args.fields is not None or args.command == "get":
        if len(page.items) == 1 and len(selected) == 1:
            item = page.items[0]
            if item:
                value = dotted_get(item, selected[0])
                if selected[0] in {"raw", "body"}:
                    sys.stdout.buffer.write(value.encode("utf-8"))
                elif isinstance(value, dict | list):
                    sys.stdout.write(_yaml_text(value))
                else:
                    print(value)
        elif page.items:
            sys.stdout.write(_yaml_text(page.items))
    elif args.command == "list":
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
                    item.get("meta", {}).get("type"),
                    item.get("meta", {}).get("title") or item["id"].split("/")[-1],
                    item["status"],
                    item["trust"],
                    item["freshness"],
                )
                for item in page.items
            ),
        )
    else:
        rows: list[tuple[str, str, str]] = []
        for record in page.items:
            concept, matches = record["id"], record["matches"]
            shown = matches[:1]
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


def cmd_get(args: argparse.Namespace) -> int:
    if (args.input is not None) == bool(args.ids):
        raise UsageError("pass either IDs or --input")
    requested = (
        targets(json_input(args.input)) if args.input is not None else [Target(i) for i in args.ids]
    )
    selected: tuple[str, ...] = DEFAULT_GET if args.format == "json" else ("raw",)
    if args.fields is not None:
        selected = fields(args.fields)
    records = get(
        _root(args, inspection=True),
        requested,
        selected,
        _today(args),
        preserve_format=_format(args) != "json",
    )
    return _render(args, records, selected)


def cmd_query(args: argparse.Namespace) -> int:
    search = None
    selected: tuple[str, ...] = DEFAULT_LIST
    if args.command == "search":
        if not args.query.strip():
            raise UsageError("supply a non-empty query")
        scan = tuple(SEARCH_WEIGHTS) if args.scan is None else fields(args.scan, inputs=True)
        search = Search(args.query, scan, args.case_sensitive)
        selected = DEFAULT_SEARCH if args.format == "json" else ("id", "matches")
    if args.fields is not None:
        selected = fields(args.fields, search=search is not None)
    records = query(
        _root(args, inspection=True),
        args.path,
        selected,
        _today(args),
        _filters(args),
        search,
        preserve_format=_format(args) != "json" and args.fields is not None,
    )
    return _render(args, records, selected)
