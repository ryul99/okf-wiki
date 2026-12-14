# OKF Wiki CLI

`okf` manages file-based [Open Knowledge Format](https://github.com/GoogleCloudPlatform/knowledge-catalog/blob/main/okf/SPEC.md) v0.2 bundles while
keeping Markdown files authoritative. It creates and inspects concepts, safely
updates YAML frontmatter, writes concept bodies, validates bundles, searches
content, checks links and citations, reports trust and lifecycle state, and
performs recoverable concept moves.

> This repository is vibe-coded: most of its code and docs are written by AI
> coding agents under human direction.

## Installation

Install the `okf` command directly from GitHub with `uv`:

```sh
uv tool install git+https://github.com/ryul99/okf-wiki.git
```

Alternatively, install it with pip into the active Python environment:

```sh
python -m pip install git+https://github.com/ryul99/okf-wiki.git
```

After installation, verify the command is available:

```sh
okf --help
```

## Codex and Claude Code plugins

The base `okf-wiki` plugin helps Codex and Claude Code inspect, update,
validate, and safely move OKF concepts using the installed `okf` command. It
does not install hooks.

Install it from the `ryul99-ai-tools` marketplace:

```sh
# Codex
codex plugin marketplace add ryul99/ai-tools
codex plugin add okf-wiki@ryul99-ai-tools

# Claude Code
claude plugin marketplace add ryul99/ai-tools
claude plugin install okf-wiki@ryul99-ai-tools
```

Codex and Claude Code users can optionally install the handoff companion
after installing the base plugin:

```sh
# Codex
codex plugin add okf-wiki-handoff@ryul99-ai-tools

# Claude Code
claude plugin install okf-wiki-handoff@ryul99-ai-tools
```

After installing the companion in Codex, open `/hooks` and trust its hook
definition. Handoff keeps per-session notes separately from the wiki. Use plugin
versions that support the 0.4 CLI; older versions expect different commands
and JSON output.

Run the agent inside an OKF bundle, or optionally set its default wiki root:

```sh
export OKF_ROOT=/path/to/wiki
```

Then ask it to search concepts, edit metadata, check links and citations,
validate the bundle, or move a concept safely. If no bundle or `OKF_ROOT` is
available, the skill asks for the wiki root.

## Development

This project uses Python 3.11 or newer and [`uv`](https://docs.astral.sh/uv/).

```sh
uv sync --all-groups
uv run pre-commit install
uv run okf --help
uv run pytest
uv run pre-commit run --all-files
```

The CLI reads its version from the installed package metadata, which is generated
from `[project].version` in `pyproject.toml`. To change the version, update that
field, then run:

```sh
uv sync --all-groups
uv run okf --version
uv run pytest tests/test_cli.py -k version_matches_project_metadata
```

Commit the resulting `uv.lock` update with `pyproject.toml`. Existing installations
must be upgraded or reinstalled to pick up a new release.

## Quick start

```sh
uv run okf init knowledge
cd knowledge
uv run okf create tables/orders --type "BigQuery Table" --title "Orders"
uv run okf check
```

Every mutating command accepts `--dry-run`. Read and validation commands, as
well as move plans, support stable machine-readable output with
`--format json`.

## Select documents and fields

Version 0.4 replaces the previous command and JSON interfaces. It does not
require a migration of Markdown files. Use `get` for known IDs, `list` for a
directory or filters, and `search` for text. Use `--fields` to return only
what you need. Metadata stays nested; absent paths are omitted.

```sh
okf get tables/orders tables/products --fields id,identity,meta.title --format json
okf list tables --tag sales --fields id,meta.owner --format json
okf search orders --path tables --in meta.title,body --fields id,matches --format json
okf links tables/orders --direction both
okf check tables --only links,citations
```

Use `--in` to select where to search, independently of what to return.
`okf get --help` lists selectable fields. Search results also support
`matches` and `match_count`. For conditional reads, pass a JSON file to
`okf get --input FILE` or pipe it into `okf get --input -`:

```json
{"items":[{"id":"tables/orders","identity":"<sha256>"},{"id":"tables/products"}]}
```

The CLI preserves ID order and checks each supplied identity before printing
any records. A changed document fails the entire batch. In JSON mode usage
and operational errors go to stderr as `{"error":{"code":"...","message":"..."}}`.
On `IDENTITY_MISMATCH`, read the document again and reconcile changes.

## Paginate lists

`get`, `list`, `search`, `tags`, and `links` accept `--limit` (a positive integer) and `--offset` (a
non-negative integer). With neither option, they return all results. With only `--offset`, they return all remaining items.

```sh
okf list --limit 20
okf list --limit 20 --offset 20
okf search "orders" --limit 20 --format json
```

JSON always returns a page, even without pagination flags or with a single ID:

```json
{"items": [], "has_more": false, "next_offset": null}
```

When more items remain, `has_more` is `true` and `next_offset` is the offset
for the next request. Keep the same query, filters, and limit when continuing.
Text output keeps its existing layout and prints continuation options to stderr.
Paginated JSON uses the object fields instead of a stderr continuation notice.

Pagination follows filtering and ordering. Concept lists use path order,
searches use relevance then ID order, tags use alphabetical order,
and links retain document traversal order.
Search limits count concepts, not individual matches; `--fields id,matches` still
includes every match for each selected concept. Tag counts cover the entire
selected scope, not just the page.

Pagination bounds output, not the underlying scan. It does not provide a
snapshot: editing the bundle between requests can shift page boundaries.

## Inspect tags

List the distinct tags used in a bundle, optionally scoped to a concept or
directory:

```sh
uv run okf tags
uv run okf tags tables
```

Tags are sorted and printed one per line. Add `--counts` to show the number of
concepts using each tag, or `--format json` for machine-readable output:

```sh
uv run okf tags --counts
uv run okf tags --format json
```

## Read and write concept bodies

Read a concept's Markdown body, then replace it from a file or stdin. The
frontmatter bytes are kept exactly as they are:

```sh
uv run okf get notes/handoff --fields body > handoff.md
# Edit handoff.md, then write it back.
uv run okf update notes/handoff --body-file handoff.md

printf '# Handoff\n\nNext: add tests.\n' | uv run okf update notes/handoff --body-file -
```

Pass `--if-match` with the `identity` reported by `okf get <id> --format json` in
`items[0].identity` to refuse a write when the file changed since it
was read, and
`--warnings-as-errors` to refuse a write that introduces new link or citation
warnings.

## Change a document atomically

```sh
okf update tables/orders --set title=Orders --add-tag sales --unset stale_after --dry-run
okf update tables/orders --set status=stable --remove-tag draft --body-file orders.md --dry-run
printf '%s' '{"set":{"custom.enabled":true},"body":"# Orders\\n"}' | okf update tables/orders --input - --dry-run
```

Review before repeating without `--dry-run`. `--set` assigns strings at
dotted metadata paths. For typed values use JSON instead of change flags.
Both `create --type TYPE` and `update` accept `set` (an object), `add_tags`
(an array), and `body` (a string). Update also accepts `remove_tags` and
`unset` arrays, and `if_match`. Do not set and remove the same field in one
request. Frontmatter changes normalize line endings to LF.

Use `source add` and `source remove` for references, `get ID --fields meta.sources`
to inspect them, and `verify ID --by ACTOR` to append a verification. Run
`okf check` to check structure, links and citations together.

## Interrupted move recovery

Move transactions use hidden `.okf-transaction-*` directories inside the
bundle. If a process stops after a transaction is staged or partially applied,
the next mutating command automatically restores every original file, removes
the newly created destination, and cleans up the transaction directory. If its
recovery manifest is damaged, mutation is refused and the transaction directory
is retained for manual recovery.

The CLI never initializes Git, stores knowledge in a database, or launches an
editor.
