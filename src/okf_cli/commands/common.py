"""Shared input and output conventions."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any, TypeVar

from okf_cli.errors import UsageError
from okf_cli.model import discover_root, yaml_plain
from okf_cli.pagination import Page, paginate

T = TypeVar("T")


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


def _print_page_json(page: Page[Any], items: Any) -> None:
    _json({"items": items, "has_more": page.has_more, "next_offset": page.next_offset})


def read_input(path: str) -> bytes:
    if path != "-":
        return Path(path).expanduser().read_bytes()
    if sys.stdin is None or sys.stdin.isatty():
        raise UsageError("pipe content through stdin or supply a file")
    return sys.stdin.buffer.read()


def json_input(path: str) -> dict[str, Any]:
    try:
        data = json.loads(read_input(path).decode("utf-8"))
    except ValueError as exc:
        raise UsageError(f"invalid JSON input: {exc}") from exc
    if not isinstance(data, dict):
        raise UsageError("expected a JSON object")
    return data
