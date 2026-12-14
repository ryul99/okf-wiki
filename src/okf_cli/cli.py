"""Argument grammar and process boundary."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from typing import Never

from okf_cli.commands.inspect import cmd_check, cmd_links, cmd_tags
from okf_cli.commands.read import cmd_get, cmd_query
from okf_cli.commands.write import (
    cmd_create,
    cmd_init,
    cmd_move,
    cmd_source_add,
    cmd_source_remove,
    cmd_update,
    cmd_verify,
)
from okf_cli.errors import IdentityMismatch, OkfError, OperationalError, UsageError
from okf_cli.metadata import STATUSES, TRUST_TIERS


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise UsageError(message)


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
    return commands.add_parser(name, help=description, description=description, allow_abbrev=False)


class _Version(argparse.Action):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        from okf_cli import __version__

        print(f"okf {__version__}")
        parser.exit()


def build_parser() -> ArgumentParser:
    parser = ArgumentParser(
        prog="okf", description="Manage an Open Knowledge Format bundle", allow_abbrev=False
    )
    parser.add_argument(
        "--version", action=_Version, nargs=0, help="Show the CLI version and exit."
    )
    parser.add_argument("--root")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--today")
    commands = parser.add_subparsers(
        dest="command", required=True, title="commands", metavar="COMMAND"
    )

    init = _command(commands, "init", "Initialize a new OKF bundle.")
    init.add_argument("path", nargs="?")
    init.add_argument("--version", default="0.2")
    _common(init)
    _dry(init)
    init.set_defaults(handler=cmd_init)

    read = _command(commands, "get", "Read one or more concepts by ID.")
    read.add_argument("ids", nargs="*")
    read.add_argument(
        "--input", metavar="FILE", help="JSON items with id and optional identity (- for stdin)."
    )
    _common(read, today=True)
    read.set_defaults(handler=cmd_get)

    listing = _command(commands, "list", "List concepts in the bundle.")
    listing.add_argument("path", nargs="?")
    search = _command(commands, "search", "Search concept metadata and content.")
    search.add_argument("query")
    search.add_argument("--path", help="Search only within this concept or directory.")
    search.add_argument(
        "--in",
        dest="scan",
        metavar="FIELDS",
        help="Search id, body or specific meta.* fields (comma-separated).",
    )
    search.add_argument("--case-sensitive", action="store_true")
    for command in (listing, search):
        _add_filters(command)
        command.set_defaults(handler=cmd_query)
    for command in (read, listing, search):
        _add_pagination(command)
        command.add_argument(
            "--fields",
            help="Comma-separated id, identity, meta, meta.KEY, raw, body, "
            "status, trust, freshness, latest_verification; "
            "search also supports matches, match_count.",
        )

    create = _command(commands, "create", "Create a new concept.")
    create.add_argument("--type", dest="concept_type", required=True)
    for flag in ("title", "description", "resource"):
        create.add_argument("--" + flag)
    create.add_argument("--tag", dest="tags", action="append")
    create.add_argument("--generated-by", default=os.environ.get("OKF_ACTOR"))
    create.set_defaults(handler=cmd_create)

    update = _command(commands, "update", "Apply one atomic change to a concept.")
    update.add_argument("--if-match", metavar="IDENTITY", help="Refuse to replace a changed file.")
    update.add_argument("--unset", action="append", metavar="KEY")
    update.add_argument("--add-tag", action="append", dest="add_tags")
    update.add_argument("--remove-tag", action="append", dest="remove_tags")
    update.set_defaults(handler=cmd_update)
    for command in (create, update):
        command.add_argument("concept")
        command.add_argument(
            "--set",
            dest="assign",
            action="append",
            metavar="KEY=VALUE",
            help="Assign a string at a dotted metadata path. Use --input for typed values.",
        )
        command.add_argument("--body-file", metavar="FILE", help="UTF-8 Markdown (- for stdin).")
        command.add_argument(
            "--input",
            metavar="FILE",
            help="JSON file (- for stdin): set, add_tags, body; update also accepts "
            "unset, remove_tags and if_match.",
        )
        command.add_argument("--warnings-as-errors", action="store_true")
        _common(command)
        _dry(command)

    move = _command(commands, "move", "Move a concept and update its links.")
    move.add_argument("source")
    move.add_argument("destination")
    _common(move, today=True)
    _dry(move)
    move.set_defaults(handler=cmd_move)

    links = _command(commands, "links", "Inspect links between concepts.")
    links.add_argument("concept")
    links.add_argument("--direction", choices=("outgoing", "incoming", "both"), default="outgoing")
    links.set_defaults(handler=cmd_links)
    tags = _command(commands, "tags", "List distinct tags.")
    tags.add_argument("path", nargs="?")
    tags.add_argument("--counts", action="store_true")
    tags.set_defaults(handler=cmd_tags)
    for command in (links, tags):
        _common(command)
        _add_pagination(command)

    source = _command(commands, "source", "Manage a concept's sources.")
    source_commands = source.add_subparsers(dest="source_action", required=True)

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

    check = _command(commands, "check", "Validate an OKF bundle or path.")
    check.add_argument("path", nargs="?")
    check.add_argument(
        "--only",
        metavar="CHECKS",
        help="Limit checks to links, citations, or both (comma-separated).",
    )
    check.add_argument("--warnings-as-errors", action="store_true")
    _common(check, today=True)
    check.set_defaults(handler=cmd_check)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    values = list(sys.argv[1:] if argv is None else argv)
    as_json = any(
        v == "--format=json" or (v == "--format" and values[i + 1 : i + 2] == ["json"])
        for i, v in enumerate(values)
    )
    try:
        args = build_parser().parse_args(values)
        as_json = args.format == "json"
        return int(args.handler(args))
    except BrokenPipeError:
        return 0
    except Exception as exc:
        error = exc if isinstance(exc, OkfError) else OperationalError(str(exc))
        if as_json:
            details = {"code": error.code, "message": str(error)}
            if isinstance(error, IdentityMismatch):
                details["id"] = error.concept
            print(json.dumps({"error": details}), file=sys.stderr)
        else:
            print(f"error: {error}", file=sys.stderr)
        return error.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
