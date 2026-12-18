from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest


def run_okf(
    *arguments: str,
    cwd: Path,
    expected: int = 0,
    environment: dict[str, str] | None = None,
    stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("OKF_ACTOR", None)
    if environment:
        env.update(environment)
    result = subprocess.run(
        [sys.executable, "-m", "okf_cli", *arguments],
        cwd=cwd,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        input=stdin,
    )
    assert result.returncode == expected, result.stderr + result.stdout
    return result


def init_bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "bundle"
    run_okf("init", str(bundle), cwd=tmp_path)
    return bundle


def test_version_matches_project_metadata(tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((project_root / "pyproject.toml").read_text(encoding="utf-8"))

    result = run_okf("--version", cwd=tmp_path)

    assert result.stdout == f"okf {project['project']['version']}\n"
    assert result.stderr == ""


def test_version_flag_still_accepts_global_options_and_init_version(tmp_path: Path) -> None:
    version = run_okf("--version", cwd=tmp_path).stdout
    assert run_okf("--format", "json", "--version", cwd=tmp_path).stdout == version
    run_okf("init", "--version", "0.1", cwd=tmp_path)
    assert 'okf_version: "0.1"' in (tmp_path / "index.md").read_text()


def test_explicit_root_body_read_does_not_load_yaml(tmp_path: Path) -> None:
    write_concept(tmp_path, "note.md", "type: Note", "content")
    result = run_okf(
        "get",
        "note",
        "--root",
        str(tmp_path),
        "--format",
        "json",
        "--fields",
        "id,identity,body",
        cwd=tmp_path,
        environment={"PYTHONPROFILEIMPORTTIME": "1"},
    )
    assert json.loads(result.stdout)["items"][0]["body"] == "content"
    assert "ruamel.yaml" not in result.stderr


def test_help_describes_each_command(tmp_path: Path) -> None:
    top_level = run_okf("--help", cwd=tmp_path).stdout
    for command in (
        "init",
        "create",
        "get",
        "list",
        "search",
        "update",
        "move",
        "links",
        "tags",
        "source",
        "verify",
        "check",
    ):
        assert f"    {command} " in top_level
    assert "--fields" in run_okf("get", "--help", cwd=tmp_path).stdout
    assert "--if-match" in run_okf("update", "--help", cwd=tmp_path).stdout


def write_concept(bundle: Path, relative: str, frontmatter: str, body: str = "") -> Path:
    path = bundle / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{frontmatter.rstrip()}\n---\n{body}", encoding="utf-8")
    return path


def test_init_create_list_get_and_global_options(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    run_okf(
        "--root",
        str(bundle),
        "create",
        "tables/orders",
        "--type",
        "BigQuery Table",
        "--title",
        "Orders",
        "--description",
        "Completed orders.",
        "--tag",
        "sales",
        cwd=tmp_path,
    )
    source = bundle / "tables/orders.md"
    assert source.read_text() == (
        "---\n"
        "type: BigQuery Table\n"
        "title: Orders\n"
        "description: Completed orders.\n"
        "tags:\n"
        "- sales\n"
        "---\n\n"
    )

    source.write_bytes(source.read_bytes() + b"# Schema\r\n\r\nBody bytes.\r\n")
    body = run_okf("get", "tables/orders", "--fields", "body", cwd=bundle).stdout
    assert body == "\n# Schema\n\nBody bytes.\n"
    shown = json.loads(
        run_okf("list", "--format", "json", "--today", "2026-08-06", cwd=bundle).stdout
    )
    shown = shown["items"]
    assert shown[0]["id"] == "tables/orders"
    assert shown[0]["trust"] == "unverified"
    assert shown[0]["freshness"] == "fresh"
    listing = run_okf("list", "--today", "2026-08-06", cwd=bundle).stdout
    for value in ("ID", "Type", "Title", "Status", "Trust", "Freshness", "Orders"):
        assert value in listing

    frontmatter = run_okf("get", "tables/orders", "--fields", "meta", cwd=bundle).stdout
    assert "type: BigQuery Table" in frontmatter
    shown_json = json.loads(run_okf("get", "tables/orders", "--format", "json", cwd=bundle).stdout)
    assert shown_json["items"][0]["meta"]["type"] == "BigQuery Table"
    assert "Body bytes." in shown_json["items"][0]["body"]


def test_metadata_mutations_preserve_body_and_unknown_fields(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    concept = write_concept(
        bundle,
        "notes/example.md",
        "type: Note\ncustom: keep # comment\ngenerated:\n  by: agent/v1",
        "\n# Authored\n\nKeep **exactly** this.\n",
    )
    original_body = concept.read_bytes().split(b"---\n", 2)[2]

    args = (
        "update",
        "notes/example",
        "--set",
        "generated.at=2026-08-06",
        "--add-tag",
        "one",
        "--add-tag",
        "two",
    )
    dry_run = run_okf(*args, "--dry-run", cwd=bundle)
    assert "2026-08-06" in dry_run.stdout
    assert b"at:" not in concept.read_bytes()
    run_okf(*args, cwd=bundle)
    run_okf(
        "update",
        "notes/example",
        "--input",
        "-",
        stdin=json.dumps({"set": {"enabled": True}, "remove_tags": ["one"]}),
        cwd=bundle,
    )
    assert concept.read_bytes().split(b"---\n", 2)[2] == original_body
    text = concept.read_text()
    assert "custom: keep # comment" in text
    assert text.index("custom:") < text.index("generated:")
    meta = json_output("get", "notes/example", cwd=bundle)["items"][0]["meta"]
    assert meta["generated"]["at"] == "2026-08-06"
    assert meta["enabled"] is True
    assert meta["tags"] == ["two"]
    run_okf("update", "notes/example", "--unset", "type", cwd=bundle, expected=2)


def json_output(*arguments: str, cwd: Path) -> Any:
    return json.loads(run_okf(*arguments, "--format", "json", cwd=cwd).stdout)


def test_mutations_report_id_and_changed_in_json(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    planned_concept = json_output("create", "notes/a", "--type", "Note", "--dry-run", cwd=bundle)
    assert planned_concept["id"] == "notes/a"
    assert planned_concept["path"] == "notes/a.md"
    assert planned_concept["changed"] is True
    assert "type: Note" in planned_concept["content"]
    assert not (bundle / "notes/a.md").exists()

    run_okf("create", "notes/a", "--type", "Note", cwd=bundle)
    concept = bundle / "notes/a.md"
    planned_tag = json_output("update", "notes/a", "--add-tag", "x", "--dry-run", cwd=bundle)
    assert planned_tag["changed"] and planned_tag["id"] == "notes/a"
    assert b"tags" not in concept.read_bytes()

    added = json_output("update", "notes/a", "--add-tag", "x", cwd=bundle)
    assert added["changed"] and added["id"] == "notes/a"
    inode = concept.stat().st_ino
    repeated = json_output("update", "notes/a", "--add-tag", "x", cwd=bundle)
    assert repeated["changed"] is False
    assert concept.stat().st_ino == inode

    lifecycle = json_output("update", "notes/a", "--set", "status=draft", cwd=bundle)
    assert lifecycle["changed"] and lifecycle["id"] == "notes/a"
    cleared = json_output("update", "notes/a", "--unset", "status", cwd=bundle)
    assert cleared["changed"] and cleared["id"] == "notes/a"

    moved = json_output("move", "notes/a", "notes/b", cwd=bundle)
    assert (moved["source"], moved["destination"], moved["changed"]) == (
        "notes/a",
        "notes/b",
        True,
    )


def frontmatter_bytes(path: Path) -> bytes:
    raw = path.read_bytes()
    return raw[: raw.index(b"\n---\n") + len(b"\n---\n")]


def body_text(path: Path) -> str:
    return path.read_bytes()[len(frontmatter_bytes(path)) :].decode("utf-8")


def test_body_update_round_trips_get_output_and_keeps_frontmatter_bytes(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    concept = write_concept(
        bundle,
        "worklog/okf.md",
        "type: Worklog\ntitle: 'OKF work'  # quoted on purpose\ntags: [autosave-worklog]",
        "\n## 2026-11-03\n\n- earlier\n",
    )
    original = concept.read_bytes()
    original_frontmatter = frontmatter_bytes(concept)
    draft = tmp_path / "draft.md"
    draft.write_text(
        run_okf("get", "worklog/okf", "--fields", "body", cwd=bundle).stdout, encoding="utf-8"
    )

    unchanged = json.loads(
        run_okf(
            "update",
            "worklog/okf",
            "--body-file",
            str(draft),
            "--format",
            "json",
            cwd=bundle,
        ).stdout
    )
    assert unchanged["changed"] is False
    assert concept.read_bytes() == original

    draft.write_text(
        draft.read_text(encoding="utf-8") + "- 같은 날 추가한 항목\n", encoding="utf-8"
    )
    run_okf("update", "worklog/okf", "--body-file", str(draft), cwd=bundle)
    assert frontmatter_bytes(concept) == original_frontmatter
    assert body_text(concept) == "\n## 2026-11-03\n\n- earlier\n- 같은 날 추가한 항목\n"

    run_okf(
        "update", "worklog/okf", "--body-file", "-", cwd=bundle, stdin="# Replaced\n\nOnly this."
    )
    assert frontmatter_bytes(concept) == original_frontmatter
    assert body_text(concept) == "# Replaced\n\nOnly this."

    missing = tmp_path / "missing.md"
    run_okf("update", "worklog/okf", "--body-file", str(missing), cwd=bundle, expected=3)


def test_body_guards_identity_new_warnings_dry_run_and_reserved_files(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    concept = write_concept(bundle, "notes/links.md", "type: Note", "See [missing](missing.md).\n")
    original = concept.read_bytes()
    shown = json.loads(run_okf("get", "notes/links", "--format", "json", cwd=bundle).stdout)
    read_body = json.loads(
        run_okf(
            "get", "notes/links", "--fields", "body,identity", "--format", "json", cwd=bundle
        ).stdout
    )
    shown = shown["items"][0]
    read_body = read_body["items"][0]
    assert shown["identity"] == read_body["identity"] == hashlib.sha256(original).hexdigest()
    assert read_body["body"] == "See [missing](missing.md).\n"

    run_okf(
        "update",
        "notes/links",
        "--body-file",
        "-",
        "--if-match",
        "0" * 64,
        cwd=bundle,
        stdin="Changed.\n",
        expected=3,
    )
    dry_run = run_okf(
        "update",
        "notes/links",
        "--body-file",
        "-",
        "--dry-run",
        cwd=bundle,
        stdin="Proposed line.\n",
    )
    assert "+Proposed line." in dry_run.stdout
    blocked = run_okf(
        "update",
        "notes/links",
        "--body-file",
        "-",
        "--warnings-as-errors",
        cwd=bundle,
        stdin="See [missing](missing.md).\nAlso [gone](gone.md).\n",
        expected=1,
    )
    assert "gone.md" in blocked.stderr
    assert concept.read_bytes() == original

    run_okf(
        "update",
        "notes/links",
        "--body-file",
        "-",
        "--warnings-as-errors",
        cwd=bundle,
        stdin="See [missing](missing.md).\nStill fine.\n",
    )
    assert body_text(concept) == "See [missing](missing.md).\nStill fine.\n"

    written = json.loads(
        run_okf(
            "update",
            "notes/links",
            "--body-file",
            "-",
            "--if-match",
            hashlib.sha256(concept.read_bytes()).hexdigest(),
            "--format",
            "json",
            cwd=bundle,
            stdin="See [missing](missing.md) and [gone](gone.md).\n",
        ).stdout
    )
    assert written["changed"] is True
    assert written["identity"] == hashlib.sha256(concept.read_bytes()).hexdigest()
    assert [item["message"] for item in written["warnings"]] == [
        "internal link target does not exist: gone.md"
    ]

    run_okf("update", "index", "--body-file", "-", cwd=bundle, stdin="# Concepts\n", expected=2)


def search_ids(bundle: Path, *arguments: str) -> list[str]:
    results = json.loads(run_okf("search", *arguments, "--format", "json", cwd=bundle).stdout)
    items = results["items"]
    return [result["id"] for result in items]


def test_search_orders_concepts_by_where_the_query_matches(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    write_concept(bundle, "a.md", "type: Note", "A needle in the body.\n")
    write_concept(bundle, "b.md", "type: Note\ndescription: A needle summary.", "Body.\n")
    write_concept(bundle, "c.md", "type: Note\ntags:\n  - needle", "Body.\n")
    write_concept(bundle, "d.md", "type: Note\ntitle: A needle title", "Body.\n")
    write_concept(bundle, "e.md", "type: Note\ntitle: Needle", "Body.\n")

    assert search_ids(bundle, "needle") == ["e", "d", "c", "b", "a"]
    assert search_ids(bundle, "needle", "--limit", "1") == ["e"]


def test_search_ranks_concepts_covering_more_query_words_first(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    write_concept(bundle, "a.md", "type: Note\ntitle: Alpha", "Body.\n")
    write_concept(bundle, "b.md", "type: Note", "Beta comes before alpha.\n")
    write_concept(bundle, "c.md", "type: Note", "The alpha beta phrase.\n")
    write_concept(bundle, "d.md", "type: Note", "Unrelated.\n")

    assert search_ids(bundle, "alpha beta") == ["c", "b", "a"]


def test_search_returns_one_record_per_concept_and_lists_matches_on_request(
    tmp_path: Path,
) -> None:
    bundle = init_bundle(tmp_path)
    write_concept(
        bundle, "a.md", "type: Note\ntitle: A needle", "First needle.\n\nSecond needle.\n"
    )
    write_concept(bundle, "b.md", "type: Note", "A needle.\n")

    arguments = ("search", "needle", "--limit", "1")
    summary = json.loads(run_okf(*arguments, "--format", "json", cwd=bundle).stdout)
    assert summary == {
        "items": [{"id": "a", "meta": {"title": "A needle"}, "match_count": 3}],
        "has_more": True,
        "next_offset": 1,
    }
    untitled = json.loads(run_okf("search", "needle", "--format", "json", cwd=bundle).stdout)[
        "items"
    ][1]
    assert untitled == {"id": "b", "match_count": 1}

    detailed = json.loads(
        run_okf(
            *arguments, "--fields", "id,match_count,matches", "--format", "json", cwd=bundle
        ).stdout
    )["items"]
    assert detailed[0]["match_count"] == 3
    assert [match["field"] for match in detailed[0]["matches"]] == ["title", "body", "body"]
    assert detailed[0]["matches"][2]["excerpt"] == "Second needle."

    table = run_okf(*arguments, cwd=bundle).stdout
    assert "+2 more" in table
    assert "Second needle" not in table
    assert (
        "Second needle"
        in run_okf(*arguments, "--fields", "id,match_count,matches", cwd=bundle).stdout
    )


def test_search_limit_keeps_the_top_concepts_and_notes_the_rest(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    for name in ("a", "b", "c"):
        write_concept(bundle, f"notes/{name}.md", "type: Note", "A needle here.\n")

    limited = run_okf("search", "needle", "--limit", "2", "--format", "json", cwd=bundle)
    page = json.loads(limited.stdout)
    assert [result["id"] for result in page["items"]] == ["notes/a", "notes/b"]
    assert page["has_more"] is True
    assert page["next_offset"] == 2
    assert limited.stderr == ""

    text_page = run_okf("search", "needle", "--limit", "2", cwd=bundle)
    assert "--limit 2 --offset 2" in text_page.stderr
    assert "notes/c" not in text_page.stdout

    complete = run_okf("search", "needle", "--limit", "3", "--format", "json", cwd=bundle)
    final_page = json.loads(complete.stdout)
    assert len(final_page["items"]) == 3
    assert final_page["has_more"] is False
    assert final_page["next_offset"] is None
    assert complete.stderr == ""

    run_okf("search", "needle", "--limit", "0", cwd=bundle, expected=2)


PAGINATED_COMMANDS = (
    ("list",),
    ("search", "needle"),
    ("tags",),
    ("links", "notes/a"),
    ("links", "notes/b", "--direction", "incoming"),
)


@pytest.fixture
def pagination_bundle(tmp_path: Path) -> Path:
    bundle = init_bundle(tmp_path)
    write_concept(
        bundle,
        "notes/c.md",
        "type: Note\ntags: [gamma, shared]",
        "Third needle.\n\n[B](b.md)\n",
    )
    write_concept(
        bundle,
        "notes/a.md",
        "type: Note\ntags: [alpha, shared, shared]\nsources:\n"
        "  - resource: https://example.test/z\n"
        "  - resource: https://example.test/x\n"
        "  - resource: https://example.test/y",
        "First needle.\n\nSecond needle.\n\n[B](b.md)\n\n[B again](b.md)\n\n[C](c.md)\n",
    )
    write_concept(bundle, "notes/b.md", "type: Note\ntags: [beta, shared]", "Other needle.\n")
    return bundle


@pytest.mark.parametrize("command", PAGINATED_COMMANDS)
def test_listing_pages_preserve_items_in_envelope(
    pagination_bundle: Path, command: tuple[str, ...]
) -> None:
    def fetch(*options: str) -> Any:
        result = run_okf(*command, *options, "--format", "json", cwd=pagination_bundle)
        assert result.stderr == ""
        return json.loads(result.stdout)

    complete = fetch()["items"]
    assert fetch() == {"items": complete, "has_more": False, "next_offset": None}
    assert len(complete) == (4 if command == ("tags",) else 3)

    first = fetch("--limit", "2")
    assert first == {"items": complete[:2], "has_more": True, "next_offset": 2}
    last = fetch("--limit", "2", "--offset", str(first["next_offset"]))
    assert last == {"items": complete[2:], "has_more": False, "next_offset": None}
    assert first["items"] + last["items"] == complete

    for options, expected in (
        (("--offset", "0"), complete),
        (("--offset", "1"), complete[1:]),
        (("--limit", "10"), complete),
        (("--limit", "2", "--offset", str(len(complete))), []),
        (("--offset", str(len(complete) + 1)), []),
    ):
        assert fetch(*options) == {"items": expected, "has_more": False, "next_offset": None}


@pytest.mark.parametrize("command", PAGINATED_COMMANDS)
def test_listing_pages_handle_empty_results(tmp_path: Path, command: tuple[str, ...]) -> None:
    bundle = init_bundle(tmp_path)
    if command[0] == "links":
        write_concept(bundle, "notes/a.md", "type: Note")
        write_concept(bundle, "notes/b.md", "type: Note")
    assert json.loads(run_okf(*command, "--format", "json", cwd=bundle).stdout)["items"] == []
    result = run_okf(*command, "--limit", "1", "--format", "json", cwd=bundle)
    assert json.loads(result.stdout) == {"items": [], "has_more": False, "next_offset": None}
    assert result.stderr == ""


@pytest.mark.parametrize("command", PAGINATED_COMMANDS)
@pytest.mark.parametrize(
    "option,value",
    (
        ("--limit", "0"),
        ("--limit", "-1"),
        ("--limit", "x"),
        ("--offset", "-1"),
        ("--offset", "1.5"),
    ),
)
def test_listing_pages_reject_invalid_options(
    tmp_path: Path, command: tuple[str, ...], option: str, value: str
) -> None:
    result = run_okf(*command, option, value, cwd=tmp_path, expected=2)
    assert result.stdout == ""
    assert option in result.stderr
    assert "integer" in result.stderr


@pytest.mark.parametrize(
    "command,offset,included,excluded",
    (
        (("list",), 1, "notes/b", "notes/c"),
        (("search", "needle"), 1, "notes/b", "notes/c"),
        (("tags",), 1, "beta", "gamma"),
        (("tags", "--counts"), 1, "beta", "gamma"),
        (("links", "notes/a"), 1, "b.md", "c.md"),
        (("links", "notes/b", "--direction", "incoming"), 1, "notes/a", "notes/c"),
    ),
)
def test_listing_text_pages_include_continuation(
    pagination_bundle: Path,
    command: tuple[str, ...],
    offset: int,
    included: str,
    excluded: str,
) -> None:
    result = run_okf(*command, "--limit", "1", "--offset", str(offset), cwd=pagination_bundle)
    assert included in result.stdout
    assert excluded not in result.stdout
    assert f"--limit 1 --offset {offset + 1}" in result.stderr
    final = run_okf(*command, "--offset", str(offset + 1), cwd=pagination_bundle)
    assert excluded in final.stdout
    assert final.stderr == ""


def test_listing_pages_apply_filters_before_offsets_and_preserve_tag_counts(
    pagination_bundle: Path,
) -> None:
    write_concept(pagination_bundle, "outside.md", "type: Note\ntags: [shared]", "Another needle.")
    write_concept(pagination_bundle, "notes/aa.md", "type: Other", "needle")
    listed = run_okf(
        "list",
        "notes",
        "--type",
        "Note",
        "--limit",
        "1",
        "--offset",
        "1",
        "--format",
        "json",
        cwd=pagination_bundle,
    )
    assert [item["id"] for item in json.loads(listed.stdout)["items"]] == ["notes/b"]
    searched = run_okf(
        "search",
        "needle",
        "--tag",
        "shared",
        "--limit",
        "1",
        "--offset",
        "1",
        "--format",
        "json",
        cwd=pagination_bundle,
    )
    assert [item["id"] for item in json.loads(searched.stdout)["items"]] == ["notes/b"]
    tags = run_okf(
        "tags",
        "notes",
        "--counts",
        "--limit",
        "1",
        "--offset",
        "3",
        "--format",
        "json",
        cwd=pagination_bundle,
    )
    assert json.loads(tags.stdout) == {
        "items": [{"tag": "shared", "count": 3}],
        "has_more": False,
        "next_offset": None,
    }


def test_search_pages_keep_all_matches_of_each_selected_concept(pagination_bundle: Path) -> None:
    result = run_okf(
        "search",
        "needle",
        "--fields",
        "id,match_count,matches",
        "--limit",
        "1",
        "--format",
        "json",
        cwd=pagination_bundle,
    )
    page = json.loads(result.stdout)
    assert len(page["items"]) == 1
    assert page["items"][0]["id"] == "notes/a"
    assert [match["excerpt"] for match in page["items"][0]["matches"]] == [
        "First needle.",
        "Second needle.",
    ]
    text_page = run_okf(
        "search",
        "needle",
        "--fields",
        "id,match_count,matches",
        "--limit",
        "1",
        cwd=pagination_bundle,
    )
    assert "First needle." in text_page.stdout
    assert "Second needle." in text_page.stdout
    assert "Other needle." not in text_page.stdout


def test_tag_list_supports_paths_counts_and_json(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    write_concept(
        bundle,
        "teams/sales.md",
        "type: Note\ntags:\n- sales\n- shared\n- shared",
    )
    write_concept(
        bundle,
        "teams/analytics.md",
        "type: Note\ntags:\n- analytics\n- shared",
    )
    write_concept(bundle, "overview.md", "type: Note\ntags:\n- global")
    write_concept(bundle, "untagged.md", "type: Note")

    listed = run_okf("tags", cwd=bundle)
    assert listed.stdout == "analytics\nglobal\nsales\nshared\n"

    scoped = run_okf("tags", "teams", "--format", "json", cwd=bundle)
    assert json.loads(scoped.stdout)["items"] == ["analytics", "sales", "shared"]

    counted = run_okf("tags", "--counts", "--format", "json", cwd=bundle)
    assert json.loads(counted.stdout)["items"] == [
        {"tag": "analytics", "count": 1},
        {"tag": "global", "count": 1},
        {"tag": "sales", "count": 1},
        {"tag": "shared", "count": 2},
    ]

    counted_text = run_okf("tags", "--counts", cwd=bundle).stdout
    for value in ("Tag", "Count", "analytics", "global", "sales", "shared", "2"):
        assert value in counted_text

    empty_parent = tmp_path / "empty"
    empty_parent.mkdir()
    empty_bundle = init_bundle(empty_parent)
    assert run_okf("tags", cwd=empty_bundle).stdout == ""
    assert json.loads(run_okf("tags", "--format", "json", cwd=empty_bundle).stdout)["items"] == []


def test_provenance_verification_lifecycle_and_filters(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    run_okf(
        "create",
        "metric",
        "--type",
        "Metric",
        "--title",
        "Revenue",
        "--description",
        "Revenue metric.",
        cwd=bundle,
    )
    run_okf(
        "source",
        "add",
        "metric",
        "--resource",
        "https://example.test/policy",
        "--id",
        "policy",
        "--usage-count",
        "12",
        "--usage-from",
        "2026-01-01",
        "--usage-to",
        "2026-06-30",
        cwd=bundle,
    )
    run_okf(
        "verify",
        "metric",
        "--by",
        "process:nightly",
        "--at",
        "2026-07-01T00:00:00Z",
        cwd=bundle,
    )
    run_okf(
        "verify",
        "metric",
        "--by",
        "human:reviewer",
        "--at",
        "2026-07-02T00:00:00Z",
        cwd=bundle,
    )
    run_okf("update", "metric", "--set", "status=stable", cwd=bundle)
    run_okf("update", "metric", "--set", "stale_after=2026-08-01", cwd=bundle)
    run_okf("update", "metric", "--set", "status=archived", cwd=bundle, expected=2)
    run_okf("update", "metric", "--set", "stale_after=next week", cwd=bundle, expected=2)

    records = json.loads(
        run_okf(
            "list",
            "--trust",
            "human-reviewed",
            "--stale",
            "--today",
            "2026-08-06",
            "--format",
            "json",
            cwd=bundle,
        ).stdout
    )
    records = records["items"]
    assert [record["id"] for record in records] == ["metric"]
    assert records[0]["meta"]["stale_after"] == "2026-08-01"
    assert records[0]["latest_verification"].startswith("2026-07-02")

    run_okf("update", "metric", "--unset", "stale_after", cwd=bundle)
    metadata = json_output("get", "metric", "--fields", "meta", cwd=bundle)["items"][0]["meta"]
    assert "stale_after" not in metadata
    assert metadata["status"] == "stable"
    sources = json_output("get", "metric", "--fields", "meta.sources", cwd=bundle)["items"][0][
        "meta"
    ]["sources"]
    assert sources[0]["usage_window"] == {"from": "2026-01-01", "to": "2026-06-30"}


def test_trust_counts_only_verification_records(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    for name, verified in (
        ("null", "verified: null"),
        ("empty", "verified: []"),
        ("machine", "verified:\n  by: process:nightly\n  at: 2026-07-01T00:00:00Z"),
        ("human", "verified:\n  - by: human:reviewer\n    at: 2026-07-02T00:00:00Z"),
    ):
        write_concept(bundle, f"{name}.md", f"type: Note\n{verified}", "\n# Note\n")
    records = json.loads(run_okf("list", "--format", "json", cwd=bundle).stdout)
    assert {record["id"]: record["trust"] for record in records["items"]} == {
        "empty": "unverified",
        "human": "human-reviewed",
        "machine": "machine-confirmed",
        "null": "unverified",
    }


def test_scoped_validation_reports_links_to_deprecated_concepts_outside_scope(
    tmp_path: Path,
) -> None:
    bundle = init_bundle(tmp_path)
    write_concept(bundle, "old.md", "type: Note\nstatus: deprecated", "\n# Old\n")
    write_concept(bundle, "sub/new.md", "type: Note", "\n# New\n\n[old](../old.md)\n")
    for scope in ((), ("sub",), ("sub/new",)):
        validation = json.loads(run_okf("check", *scope, "--format", "json", cwd=bundle).stdout)
        assert [
            item["file"]
            for item in validation["diagnostics"]
            if item["code"] == "stable-links-deprecated"
        ] == ["sub/new"], scope


def test_search_links_citations_and_validation_exit_codes(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    write_concept(
        bundle,
        "target.md",
        "type: Reference\ntitle: Target\ndescription: Link target.",
        "\n# Target\n",
    )
    write_concept(
        bundle,
        "source.md",
        "type: Note\ntitle: Source\ndescription: Searchable note.\n"
        "sources:\n  - id: used\n    resource: https://example.test\n"
        "  - id: unused\n    resource: https://example.test/unused",
        "\nA literal Needle links to [target](target.md).[^used]\n\n"
        "```md\n[ignored](missing.md)\n```\n\n"
        "[broken](missing.md)\n\n[^used]: Evidence\n",
    )
    results = json.loads(
        run_okf(
            "search", "needle", "--fields", "id,match_count,matches", "--format", "json", cwd=bundle
        ).stdout
    )
    body_match = next(match for match in results["items"][0]["matches"] if match["field"] == "body")
    assert body_match["line"] == 12
    search_table = run_okf("search", "needle", cwd=bundle).stdout
    for value in ("Location", "Field", "Match", "Needle"):
        assert value in search_table

    outgoing = json.loads(run_okf("links", "source", "--format", "json", cwd=bundle).stdout)
    assert [record["destination"] for record in outgoing["items"]] == ["target.md", "missing.md"]
    assert outgoing["items"][0]["line"] == 12
    for action, concept in (("outgoing", "source"), ("incoming", "target")):
        links_table = run_okf("links", concept, "--direction", action, cwd=bundle).stdout
        for value in ("Source", "Destination", "Resolved", "target.md"):
            assert value in links_table
    diagnostics = json.loads(
        run_okf("check", "--only", "links", "--format", "json", cwd=bundle).stdout
    )["diagnostics"]
    assert [item["code"] for item in diagnostics] == ["broken-link"]
    run_okf("check", "--only", "links", "--warnings-as-errors", cwd=bundle, expected=1)

    citations = json.loads(
        run_okf("check", "--only", "citations", "--format", "json", cwd=bundle).stdout
    )["diagnostics"]
    assert any(item["code"] == "unused-source" for item in citations)
    validation = json.loads(
        run_okf("check", "--format", "json", "--today", "2026-08-06", cwd=bundle).stdout
    )
    assert validation["valid"] is True
    assert validation["warnings"] >= 2
    one_concept = json.loads(run_okf("check", "target", "--format", "json", cwd=bundle).stdout)
    assert one_concept["valid"] is True

    (bundle / "invalid.md").write_text("No frontmatter.\n", encoding="utf-8")
    invalid = json.loads(run_okf("check", "--format", "json", cwd=bundle, expected=1).stdout)
    assert invalid["valid"] is False
    assert any(item["code"] == "invalid-frontmatter" for item in invalid["diagnostics"])


def test_move_dry_run_and_transactional_rewrites(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    write_concept(
        bundle,
        "a/other.md",
        "type: Note\ntitle: Other\ndescription: Other concept.",
        "\nOther.\n",
    )
    moved = write_concept(
        bundle,
        "a/item.md",
        "type: Note\ntitle: Item\ndescription: Item concept.\n"
        "resource: other.md\ncustom: untouched",
        "\n[Other](other.md?view=1#top) and [absolute](/a/other.md).\n\n"
        '[Self reference][self]\n\n[self]: <item.md#section> "title"\n\n'
        "```md\n[code](item.md)\n```\n",
    )
    incoming = write_concept(
        bundle,
        "refs/from.md",
        "type: Note\ntitle: Incoming\ndescription: Incoming link.\nresource: ../a/item.md",
        "\nSee [item](../a/item.md?raw=1#section).\n",
    )
    (bundle / "index.md").write_text(
        '---\nokf_version: "0.2"\n---\n\n# Concepts\n\n[Item](/a/item.md)\n', encoding="utf-8"
    )

    dry = json.loads(
        run_okf(
            "move",
            "a/item",
            "new/item",
            "--dry-run",
            "--format",
            "json",
            cwd=bundle,
        ).stdout
    )
    assert dry["source"] == "a/item"
    assert any(change["kind"] == "frontmatter" for change in dry["changes"])
    assert moved.exists()
    assert not (bundle / "new").exists()

    run_okf("move", "a/item", "new/item", cwd=bundle)
    destination = bundle / "new/item.md"
    assert destination.exists()
    assert not moved.exists()
    destination_text = destination.read_text()
    assert "resource: ../a/other.md" in destination_text
    assert "[Other](../a/other.md?view=1#top)" in destination_text
    assert "[absolute](/a/other.md)" in destination_text
    assert '[self]: <item.md#section> "title"' in destination_text
    assert "[code](item.md)" in destination_text
    assert "custom: untouched" in destination_text
    incoming_text = incoming.read_text()
    assert "resource: ../new/item.md" in incoming_text
    assert "[item](../new/item.md?raw=1#section)" in incoming_text
    assert "[Item](/new/item.md)" in (bundle / "index.md").read_text()
    assert not list(bundle.glob(".okf-transaction-*"))
    run_okf("check", cwd=bundle)


def test_validate_and_move_agree_on_path_valued_fields(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    (bundle / "assets").mkdir()
    (bundle / "assets/my chart.png").write_bytes(b"")
    write_concept(
        bundle,
        "a/item.md",
        "type: Note\nresource: ../assets/my%20chart.png\n"
        "sources:\n  - resource: notes.v2-final\n  - resource: ../assets/missing.png",
        "\n# Item\n",
    )
    validation = json.loads(run_okf("check", "--format", "json", cwd=bundle).stdout)
    assert [
        item["field"] for item in validation["diagnostics"] if item["code"] == "missing-path-target"
    ] == ["sources[1].resource"]

    plan = json.loads(
        run_okf("move", "a/item", "item", "--dry-run", "--format", "json", cwd=bundle).stdout
    )
    assert [
        change["location"] for change in plan["changes"] if change["kind"] == "frontmatter"
    ] == ["resource", "sources[1].resource"]


def test_move_rewrites_existing_files_the_path_shape_rule_misses(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    for name in ("config.properties", "model.safetensors", "app.code-workspace"):
        (bundle / "a").mkdir(exist_ok=True)
        (bundle / "a" / name).write_bytes(b"")
    write_concept(
        bundle,
        "a/item.md",
        "type: Note\nresource: config.properties\nsources:\n"
        "  - resource: model.safetensors\n  - resource: app.code-workspace\n"
        "  - resource: notes.v2-final",
        "\n# Item\n",
    )

    run_okf("move", "a/item", "b/item", cwd=bundle)
    moved = (bundle / "b/item.md").read_text(encoding="utf-8")
    assert "resource: ../a/config.properties" in moved
    assert "- resource: ../a/model.safetensors" in moved
    assert "- resource: ../a/app.code-workspace" in moved
    assert "- resource: notes.v2-final" in moved
    validation = json.loads(run_okf("check", "--format", "json", cwd=bundle).stdout)
    assert not [item for item in validation["diagnostics"] if item["code"] == "missing-path-target"]


def test_move_keeps_rewritten_destinations_valid_markdown(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    (bundle / "assets").mkdir()
    (bundle / "assets/my chart.png").write_bytes(b"")
    write_concept(bundle, "한글.md", "type: Note", "\n# Korean\n")
    write_concept(bundle, "my dir/other.md", "type: Note", "\n# Other\n")
    write_concept(
        bundle,
        "a/item.md",
        "type: Note\nresource: ../assets/my%20chart.png",
        "\n[chart](../assets/my%20chart.png) [korean](../한글.md)\n",
    )
    write_concept(bundle, "my dir/spaced.md", "type: Note", "\n[other](other.md)\n")

    run_okf("move", "a/item", "b/c/item", cwd=bundle)
    moved = (bundle / "b/c/item.md").read_text(encoding="utf-8")
    assert "resource: ../../assets/my%20chart.png" in moved
    assert "[chart](../../assets/my%20chart.png) [korean](../../한글.md)" in moved

    run_okf("move", "my dir/spaced", "spaced", cwd=bundle)
    assert "[other](my%20dir/other.md)" in (bundle / "spaced.md").read_text(encoding="utf-8")
    run_okf("check", cwd=bundle)


def test_relationship_checks_report_the_validation_diagnostic_shape(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    write_concept(
        bundle,
        "note.md",
        "type: Note\nsources:\n  - id: unused\n    resource: https://example.test",
        "\n[broken](missing.md)\n",
    )
    keys = {"severity", "code", "file", "message", "field", "line"}
    for command in (("check", "--only", "links"), ("check", "--only", "citations")):
        diagnostics = json.loads(run_okf(*command, "--format", "json", cwd=bundle).stdout)[
            "diagnostics"
        ]
        assert diagnostics
        assert all(set(item) == keys for item in diagnostics)
    assert run_okf("check", "--only", "citations", cwd=bundle).stdout == (
        "warning: note: source ID is not referenced by a body footnote: unused\n"
    )


def test_next_mutation_recovers_interrupted_move(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    concept = write_concept(
        bundle,
        "item.md",
        "type: Note\ntitle: Original\ndescription: Original concept.",
        "\nOriginal body.\n",
    )
    original = concept.read_bytes()
    transaction = bundle / ".okf-transaction-test"
    backup = transaction / "backups/item.md"
    backup.parent.mkdir(parents=True)
    backup.write_bytes(original)
    (transaction / "manifest.json").write_text(
        json.dumps({"originals": ["item.md"], "created": ["new/item.md"], "created_dirs": ["new"]}),
        encoding="utf-8",
    )
    concept.write_text("partially replaced", encoding="utf-8")
    created = bundle / "new/item.md"
    created.parent.mkdir()
    created.write_text("partial destination", encoding="utf-8")

    result = run_okf("update", "item", "--add-tag", "recovered", cwd=bundle)
    assert "recovered interrupted transaction" in result.stderr
    assert "Original body." in concept.read_text()
    assert "- recovered" in concept.read_text()
    assert not created.exists()
    assert not transaction.exists()


def test_reserved_and_escape_paths_are_usage_errors(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    run_okf("create", "index", "--type", "Note", cwd=bundle, expected=2)
    run_okf("create", "../outside", "--type", "Note", cwd=bundle, expected=2)
    run_okf("get", "missing", cwd=bundle, expected=3)

    dotted = json.loads(
        run_okf(
            "create",
            "release.v1",
            "--type",
            "Note",
            "--format",
            "json",
            cwd=bundle,
        ).stdout
    )
    assert dotted["path"] == "release.v1.md"
    assert (bundle / "release.v1.md").is_file()

    dry_target = tmp_path / "dry-bundle"
    run_okf("init", str(dry_target), "--dry-run", cwd=tmp_path)
    assert not dry_target.exists()


def test_reserved_and_attested_computation_structure(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    write_concept(
        bundle,
        "compute.md",
        "type: Attested Computation\ntitle: Compute\ndescription: A sanctioned computation.\n"
        "runtime: python\nexecutor:\n  resource: runner.py\n  receipt: [result]\n"
        "attester:\n  resource: attest.py",
        "\n# Notes\n\nNo computation fence.\n",
    )
    (bundle / "log.md").write_text(
        "# Directory Update Log\n\n## August 6\n* Updated.\n", encoding="utf-8"
    )
    result = json.loads(run_okf("check", "--format", "json", cwd=bundle, expected=1).stdout)
    codes = {item["code"] for item in result["diagnostics"]}
    assert "invalid-inline-computation" in codes
    assert "invalid-log-date" in codes


def test_code_spans_are_not_links(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    write_concept(bundle, "a/other.md", "type: Note", "\n# Other\n")
    write_concept(
        bundle,
        "a/doc.md",
        "type: Note",
        "\nUse `[label](target.md)` syntax. See [other](other.md).\n",
    )
    assert (
        json.loads(run_okf("check", "--only", "links", "--format", "json", cwd=bundle).stdout)[
            "diagnostics"
        ]
        == []
    )
    plan = json.loads(
        run_okf("move", "a/doc", "b/doc", "--dry-run", "--format", "json", cwd=bundle).stdout
    )
    assert [change["before"] for change in plan["changes"] if change["kind"] == "link"] == [
        "other.md"
    ]


def test_move_rewrites_crlf_files_as_lf(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    write_concept(bundle, "a/other.md", "type: Note", "\n# Other\n")
    (bundle / "a/doc.md").write_bytes(
        b"---\r\ntype: Note\r\n---\r\nSee [inline](other.md) and [ref][r].\r\n\r\n[r]: other.md\r\n"
    )
    (bundle / "a/index.md").write_bytes(b"# A\r\n\r\n[doc](doc.md)\r\n")

    run_okf("move", "a/doc", "b/doc", cwd=bundle)
    assert (bundle / "b/doc.md").read_bytes() == (
        b"---\ntype: Note\n---\nSee [inline](../a/other.md) and [ref][r].\n\n[r]: ../a/other.md\n"
    )
    assert (bundle / "a/index.md").read_bytes() == b"# A\n\n[doc](../b/doc.md)\n"


def test_frontmatter_commands_write_lf_while_body_update_keeps_bytes(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    crlf = b"---\r\ntype: Note\r\n---\r\n# Note\r\n\r\nBody.\r\n"
    note = bundle / "note.md"
    note.write_bytes(crlf)
    run_okf("update", "note", "--add-tag", "draft", cwd=bundle)
    assert note.read_bytes() == b"---\ntype: Note\ntags:\n- draft\n---\n# Note\n\nBody.\n"

    note.write_bytes(crlf)
    run_okf("update", "note", "--body-file", "-", cwd=bundle, stdin="# Note\r\n\r\nNew body.\r\n")
    assert note.read_bytes() == b"---\r\ntype: Note\r\n---\r\n# Note\r\n\r\nNew body.\r\n"


def test_reference_definitions_follow_commonmark(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    write_concept(
        bundle,
        "doc.md",
        "type: Note",
        "\n> [q]\n>\n> [q]: quoted.md\n\n[x][d]\n\n[d]: first.md\n[d]: second.md\n",
    )
    outgoing = json.loads(run_okf("links", "doc", "--format", "json", cwd=bundle).stdout)
    assert [record["destination"] for record in outgoing["items"]] == ["quoted.md", "first.md"]


def test_footnotes_keep_label_case_and_ignore_code_spans(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    write_concept(
        bundle,
        "doc.md",
        "type: Note\nsources:\n  - id: Policy\n    resource: https://example.test/policy\n"
        "  - id: Other\n    resource: https://example.test/other",
        "\nDefined[^Policy] and undefined[^Other], not `[^Ghost]`.\n\n[^Policy]: Evidence\n",
    )
    assert (
        json.loads(run_okf("check", "--only", "citations", "--format", "json", cwd=bundle).stdout)[
            "diagnostics"
        ]
        == []
    )


def test_reserved_files_are_checked_by_markdown_structure(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    (bundle / "index.md").write_text(
        '---\nokf_version: "0.2"\n---\n\n```md\n# Not a heading\n```\n', encoding="utf-8"
    )
    (bundle / "log.md").write_text(
        "Directory Log\n=============\n\n## 2026-01-02\n", encoding="utf-8"
    )
    validation = json.loads(run_okf("check", "--format", "json", cwd=bundle, expected=1).stdout)
    assert [(item["file"], item["code"]) for item in validation["diagnostics"]] == [
        ("index.md", "invalid-index")
    ]


def test_adjacent_footnote_definitions_are_separate(tmp_path: Path) -> None:
    bundle = init_bundle(tmp_path)
    write_concept(
        bundle,
        "doc.md",
        "type: Note\nsources:\n  - id: a\n    resource: https://example.test/a\n"
        "  - id: b\n    resource: https://example.test/b",
        "\nText[^a] and[^b].\n\n[^a]: Source A\n[^b]: Source B\n[^a]: Again\n",
    )
    citations = json.loads(
        run_okf("check", "--only", "citations", "--format", "json", cwd=bundle).stdout
    )
    assert [item["code"] for item in citations["diagnostics"]] == ["duplicate-footnote-definition"]


def test_body_projection_preserves_boundaries_and_full_file_identity(tmp_path: Path) -> None:
    files = {
        "note": (b"---\r\ntype: Note\r\n---\r\n", b"first\r\n---\r\nlast"),
        "broken": (b"---\ntags: [\n---\n", b"still a body"),
        "undecodable": (b"---\ntitle: \xff\n---\n", b"text"),
        "unclosed": (b"", b"---\ntype: Note\n"),
        "log": (b"", b"no frontmatter\n"),
    }
    for name, (prefix, body) in files.items():
        (tmp_path / f"{name}.md").write_bytes(prefix + body)

    page = json_output("get", *files, "--fields", "id,identity,body", cwd=tmp_path)
    assert page["items"] == [
        {"id": name, "identity": hashlib.sha256(prefix + body).hexdigest(), "body": body.decode()}
        for name, (prefix, body) in files.items()
    ]


def test_read_projections_agree_on_yaml_values_and_skip_invalid_concepts(tmp_path: Path) -> None:
    write_concept(
        tmp_path,
        "note.md",
        "type: Note\ntitle: '0123'  # keep quotes\ntags: [yes, on]\n"
        "custom: {code: 0123, enabled: true, date: 2026-01-02}",
    )
    write_concept(tmp_path, "flow.md", "type: Note\ntags: [ref:one]")
    write_concept(tmp_path, "tagged.md", "type: Note\ncustom: !local value")
    write_concept(tmp_path, "broken.md", "type: Note\ntype: Duplicate")
    expected = [
        {"id": "flow", "meta": {"type": "Note", "tags": ["ref:one"]}},
        {
            "id": "note",
            "meta": {
                "type": "Note",
                "title": "0123",
                "tags": ["yes", "on"],
                "custom": {"code": 123, "enabled": True, "date": "2026-01-02"},
            },
        },
        {"id": "tagged", "meta": {"type": "Note", "custom": "value"}},
    ]
    for command in (
        ("list",),
        ("search", "Note", "--in", "meta.type"),
        ("get", "flow", "note", "tagged"),
    ):
        assert json_output(*command, "--fields", "id,meta", cwd=tmp_path)["items"] == expected
    text = run_okf("get", "note", "--fields", "meta", cwd=tmp_path).stdout
    assert "title: '0123'  # keep quotes" in text


def test_projected_batch_reads_are_ordered_and_guarded(tmp_path: Path) -> None:
    root = init_bundle(tmp_path)
    for name in ("a", "b"):
        run_okf(
            "create",
            name,
            "--type",
            "Note",
            "--input",
            "-",
            stdin=json.dumps(
                {"body": f"private {name}", "set": {"custom.owner": name, "custom.secret": True}}
            ),
            cwd=root,
        )
    page = json_output("list", "--fields", "id,identity,meta.custom.owner,meta.absent", cwd=root)
    assert [item["meta"] for item in page["items"]] == [
        {"custom": {"owner": i}} for i in ("a", "b")
    ]
    request = {
        "items": [{"id": i["id"], "identity": i["identity"]} for i in reversed(page["items"])]
    }
    args = ("get", "--input", "-", "--format", "json", "--fields", "id,body")
    result = run_okf(*args, stdin=json.dumps(request), cwd=root)
    expected = [{"id": name, "body": f"private {name}"} for name in ("b", "a")]
    assert json.loads(result.stdout)["items"] == expected
    assert json_output("get", "b", "a", "--fields", "id,body", cwd=root)["items"] == expected
    run_okf("update", "a", "--set", "custom.owner=changed", cwd=root)
    mismatch = run_okf(*args, stdin=json.dumps(request), cwd=root, expected=3)
    assert mismatch.stdout == ""
    assert json.loads(mismatch.stderr)["error"]["code"] == "IDENTITY_MISMATCH"
    assert "private" not in mismatch.stderr


def test_atomic_update_and_conflicts(tmp_path: Path) -> None:
    root = init_bundle(tmp_path)
    run_okf(
        "create",
        "a",
        "--type",
        "Note",
        "--tag",
        "first",
        "--body-file",
        "-",
        stdin="original",
        cwd=root,
    )
    original = (root / "a.md").read_bytes()
    args = (
        "update",
        "a",
        "--body-file",
        "-",
        "--set",
        "title=New",
        "--remove-tag",
        "first",
        "--add-tag",
        "next",
        "--if-match",
        hashlib.sha256(original).hexdigest(),
    )
    run_okf(*args, "--warnings-as-errors", stdin="[gone](gone.md)", cwd=root, expected=1)
    assert (root / "a.md").read_bytes() == original
    run_okf(*args, stdin="updated", cwd=root)
    run_okf(*args, stdin="overwrite", cwd=root, expected=3)
    item = json_output("get", "a", cwd=root)["items"][0]
    assert item["body"] == "updated"
    assert item["meta"] == {"type": "Note", "title": "New", "tags": ["next"]}
    for payload in (
        {"set": {"a": 1, "a.b": "x"}},
        {"set": {"status": "bad"}},
        {"body": None},
        {"unknown": "x"},
        {"unset": ["type"]},
        {"if_match": None, "body": "x"},
    ):
        result = run_okf(
            "update",
            "a",
            "--input",
            "-",
            "--format",
            "json",
            stdin=json.dumps(payload),
            cwd=root,
            expected=2,
        )
        assert json.loads(result.stderr)["error"]["code"] == "USAGE_ERROR"
    assert json_output("get", "a", cwd=root)["items"][0] == item


def test_search_scope_and_input_fields_are_independent_of_projection(tmp_path: Path) -> None:
    root = init_bundle(tmp_path)
    for name in ("project/a", "other/b"):
        write_concept(
            root, name + ".md", "type: Note\ntitle: Needle\ncustom: {code: ref}", "needle"
        )
    args = ("search", "needle", "--path", "project", "--in", "meta.title", "--fields", "id,matches")
    row = json_output(*args, cwd=root)["items"][0]
    assert set(row) == {"id", "matches"}
    assert row["id"] == "project/a"
    assert [hit["field"] for hit in row["matches"]] == ["title"]
    assert search_ids(root, "ref", "--in", "meta.custom.code") == ["other/b", "project/a"]
    assert search_ids(root, "needle", "--in", "meta.description") == []
    run_okf("search", "needle", "--path", "../outside", cwd=root, expected=2)
    run_okf("get", "project/a", "--fields", "matches", cwd=root, expected=2)


def test_both_directions_show_each_link_once_and_checks_share_a_scope(tmp_path: Path) -> None:
    root = init_bundle(tmp_path)
    write_concept(root, "a.md", "type: Note", "[a](a.md) [b](b.md) [missing](missing.md)")
    write_concept(root, "b.md", "type: Note", "[a](a.md)")
    links = json_output("links", "a", "--direction", "both", cwd=root)["items"]
    assert [(item["source"], item["destination"]) for item in links] == [
        ("a", "a.md"),
        ("a", "b.md"),
        ("a", "missing.md"),
        ("b", "a.md"),
    ]
    checks = json_output("check", "a", "--only", "links,citations", cwd=root)
    assert [item["code"] for item in checks["diagnostics"]] == ["broken-link"]
    assert not json_output("check", "b", "--only", "links,citations", cwd=root)["diagnostics"]
