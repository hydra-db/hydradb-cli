"""Integration tests for CLI commands against the mocked SDK wrapper.

Commands talk to the hand-owned :class:`hydradb_cli.hydra.HydraDB` wrapper via
``_impl.get_wrapper``; these tests patch that seam. Both the canonical commands
and the deprecated aliases are exercised, and every alias asserts its one-time
stderr deprecation warning.
"""

import json
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

import hydradb_cli.config
import hydradb_cli.output
import hydradb_cli.utils.common
from hydradb_cli.config import save_config
from hydradb_cli.main import app
from hydradb_cli.utils.common import mask_api_key

runner = CliRunner()

# Every canonical + deprecated-alias HydraDB env var, cleared so the developer's
# own shell (which exports HYDRADB_TENANT_ID etc.) never leaks into tests.
_HYDRA_ENV_VARS = (
    "HYDRADB_API_KEY",
    "HYDRADB_DATABASE",
    "HYDRADB_COLLECTION",
    "HYDRADB_ACL",
    "HYDRADB_BASE_URL",
    "HYDRADB_ALLOW_INSECURE_HTTP",
    "HYDRADB_OUTPUT",
    "HYDRADB_TENANT_ID",
    "HYDRADB_SUB_TENANT_ID",
    "HYDRADB_API_URL",
    "HYDRA_DB_API_KEY",
    "HYDRA_DB_TENANT_ID",
    "HYDRA_DB_SUB_TENANT_ID",
    "HYDRA_DB_BASE_URL",
    "HYDRA_OPENCLAW_API_KEY",
    "HYDRA_OPENCLAW_TENANT_ID",
)


@pytest.fixture(autouse=True)
def clean_config(tmp_path, monkeypatch):
    """Use temp config and a clean environment for all tests.

    Also resets the one-warning-per-process dedupe sets. Without this, two tests that
    exercise the *same* deprecated name in one pytest session would see the warning only
    in whichever ran first.
    """
    config_dir = tmp_path / ".hydradb"
    monkeypatch.setattr("hydradb_cli.config.CONFIG_DIR", config_dir)
    monkeypatch.setattr("hydradb_cli.config.CONFIG_FILE", config_dir / "config.json")
    for var in _HYDRA_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    hydradb_cli.output._warned_deprecations.clear()
    hydradb_cli.config._warned_env_aliases.clear()
    hydradb_cli.config._warned_insecure_http = False
    hydradb_cli.output.set_output_format("human")
    yield


def _auth():
    """Configure credentials + default database so data commands have scope."""
    save_config(api_key="test-key-abcdef1234567890", tenant_id="t1")


def _wrapper(**returns):
    """Build a MagicMock wrapper; ``returns`` maps 'context.query' -> value etc."""
    w = MagicMock()
    for dotted, value in returns.items():
        resource, method = dotted.split(".")
        getattr(getattr(w, resource), method).return_value = value
    return w


def _patch_wrapper(w):
    return patch("hydradb_cli.commands._impl.get_wrapper", return_value=w)


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _help_text(*argv: str) -> str:
    """`--help` output as flat, colourless text.

    Rich wraps to the terminal width and injects ANSI codes, so a bare substring check
    against ``result.output`` passes on a wide dev terminal and fails on CI's 80 columns.
    Force a wide, colourless render and strip what is left.
    """
    result = runner.invoke(
        app,
        [*argv, "--help"],
        env={"COLUMNS": "200", "TERM": "dumb", "NO_COLOR": "1"},
    )
    assert result.exit_code == 0
    # Rich may still break a long line; collapse whitespace so flags stay contiguous.
    return re.sub(r"\s+", " ", _ANSI_RE.sub("", result.output))


# Render at a pinned width so panel/table layout assertions do not depend on the
# terminal the suite happens to run in.
_WIDE = {"COLUMNS": "200", "TERM": "dumb", "NO_COLOR": "1"}


def _lines(result) -> list[str]:
    """Output split into colourless lines, for "this stayed on one line" assertions."""
    return [_ANSI_RE.sub("", line) for line in result.output.splitlines()]


def _flat(text: str) -> str:
    """Panel text with colour, box borders and line wraps removed, for phrase checks."""
    return " ".join(re.sub(r"[│╭╮╰╯─┃┏┓┗┛━]", " ", _ANSI_RE.sub("", text)).split())


def _kv_labels(result) -> list[str]:
    """The left-hand column of a rendered key/value table (which sits inside a panel)."""
    labels = []
    for line in _lines(result):
        cells = [cell.strip() for cell in line.split("│")]
        non_empty = [cell for cell in cells if cell]
        if len(non_empty) >= 2:
            labels.append(non_empty[0])
    return labels


class TestVersionHelp:
    def test_version(self):
        result = runner.invoke(app, ["--version"])
        assert result.exit_code == 0
        assert "hydradb-cli" in result.output

    def test_main_help_lists_canonical_and_aliases(self):
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        for name in ("query", "ingest", "list", "inspect", "delete", "relations", "subgraph", "database", "doctor"):
            assert name in result.output
        for alias in ("tenant", "memories", "recall", "knowledge", "fetch"):
            assert alias in result.output


class TestQuery:
    def test_query_human(self):
        _auth()
        w = _wrapper(**{"context.query": {"chunks": [{"chunk_content": "Pricing is $29", "relevancy_score": 0.9}]}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["query", "pricing", "--kind", "knowledge"])
        assert result.exit_code == 0
        assert "1 result" in result.output
        assert "Pricing" in result.output
        assert w.context.query.call_args.kwargs["kind"] == "knowledge"

    def test_query_prints_bracketed_title_and_preview_literally(self):
        """A chunk title or preview that looks like Rich markup stays visible."""
        _auth()
        title = "notes[draft]"
        body = "see [red]not markup[/red]"
        w = _wrapper(
            **{"context.query": {"chunks": [{"chunk_content": body, "source_title": title, "relevancy_score": 0.5}]}}
        )
        with _patch_wrapper(w):
            result = runner.invoke(app, ["query", "q", "--kind", "knowledge"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert title in result.output
        assert body in result.output

    def test_query_json_shape(self):
        _auth()
        w = _wrapper(**{"context.query": {"chunks": []}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["--output", "json", "query", "q"])
        assert result.exit_code == 0
        assert "chunks" in json.loads(result.output)

    def test_query_forwards_repeatable_exact_titles(self):
        _auth()
        w = _wrapper(**{"context.query": {"chunks": []}})
        with _patch_wrapper(w):
            result = runner.invoke(
                app,
                ["query", "ownership", "--title", "Smith, John", "--title", "Q3 Roadmap.md"],
            )
        assert result.exit_code == 0
        assert w.context.query.call_args.kwargs["titles"] == ["Smith, John", "Q3 Roadmap.md"]

    def test_query_normalizes_and_deduplicates_titles(self):
        _auth()
        w = _wrapper(**{"context.query": {"chunks": []}})
        with _patch_wrapper(w):
            result = runner.invoke(
                app,
                ["query", "ownership", "--title", "  Q3 Roadmap.md  ", "--title", "q3 roadmap.MD"],
            )
        assert result.exit_code == 0
        assert w.context.query.call_args.kwargs["titles"] == ["Q3 Roadmap.md"]

    def test_query_rejects_blank_title(self):
        _auth()
        w = _wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["query", "ownership", "--title", "   "])
        assert result.exit_code != 0
        assert "--title cannot be empty or whitespace-only" in result.output
        w.context.query.assert_not_called()

    def test_query_empty_fails(self):
        _auth()
        with _patch_wrapper(_wrapper()):
            result = runner.invoke(app, ["query", ""])
        assert result.exit_code != 0

    def test_query_invalid_alpha_fails(self):
        _auth()
        with _patch_wrapper(_wrapper()):
            result = runner.invoke(app, ["query", "x", "--alpha", "1.5"])
        assert result.exit_code != 0

    def test_query_invalid_mode_fails(self):
        _auth()
        with _patch_wrapper(_wrapper()):
            result = runner.invoke(app, ["query", "x", "--mode", "bogus"])
        assert result.exit_code != 0


class TestIngest:
    def test_ingest_memory(self):
        _auth()
        w = _wrapper(
            **{"context.ingest": {"success_count": 1, "failed_count": 0, "results": [{"id": "src_1", "status": "ok"}]}}
        )
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "--text", "User prefers dark mode"])
        assert result.exit_code == 0
        assert "Memory added" in result.output
        # v2 returns `id`, not `source_id`: must not render "unknown".
        assert "src_1" in result.output
        assert "unknown" not in result.output
        assert w.context.ingest.call_args.kwargs["kind"] == "memory"

    def test_ingest_memory_prints_bracketed_preview_and_id_literally(self):
        _auth()
        text = "see [red]not markup[/red]"
        w = _wrapper(
            **{
                "context.ingest": {
                    "success_count": 1,
                    "failed_count": 0,
                    "results": [{"id": "notes[draft]", "status": "ok"}],
                }
            }
        )
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "--text", text], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert text in result.output
        assert "notes[draft]" in result.output
        assert "notes\\[draft]" not in result.output

    def test_ingest_memory_json_keeps_bracketed_id(self):
        _auth()
        w = _wrapper(
            **{
                "context.ingest": {
                    "success_count": 1,
                    "failed_count": 0,
                    "results": [{"id": "notes[draft]", "status": "ok"}],
                }
            }
        )
        with _patch_wrapper(w):
            result = runner.invoke(app, ["--output", "json", "ingest", "--text", "see [red]x[/red]"])
        assert result.exit_code == 0
        assert json.loads(result.stdout)["results"][0]["id"] == "notes[draft]"

    def test_ingest_memory_json(self):
        _auth()
        w = _wrapper(**{"context.ingest": {"success_count": 1, "failed_count": 0}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["--output", "json", "ingest", "--text", "hi"])
        assert result.exit_code == 0
        assert json.loads(result.output)["success_count"] == 1

    def test_ingest_knowledge_text(self):
        _auth()
        w = _wrapper(**{"context.ingest": {"results": [{"id": "k1"}]}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "--kind", "knowledge", "--text", "notes"])
        assert result.exit_code == 0
        assert "uploaded" in result.output.lower()
        assert w.context.ingest.call_args.kwargs["kind"] == "knowledge"

    def test_ingest_unknown_kind_fails(self):
        # Anything but "knowledge" used to fall through to the memory path, so
        # a typo stored the text in the wrong corpus and reported success.
        _auth()
        w = _wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "--kind", "knowlegde", "--text", "notes"])
        assert result.exit_code != 0
        assert "--kind must be one of" in result.output
        w.context.ingest.assert_not_called()

    def test_ingest_empty_kind_fails(self):
        # An explicit empty value (an unset shell variable) is not the same as
        # omitting the flag; it must not default to memory.
        _auth()
        w = _wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "--kind", "", "--text", "notes"])
        assert result.exit_code != 0
        assert "--kind must be one of" in result.output
        w.context.ingest.assert_not_called()

    def test_ingest_files_with_unknown_kind_fails(self, tmp_path):
        _auth()
        f = tmp_path / "a.txt"
        f.write_text("aaa")
        w = _wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", str(f), "--kind", "knowlegde"])
        assert result.exit_code != 0
        assert "--kind must be one of" in result.output
        w.context.ingest.assert_not_called()

    def test_ingest_memory_failed_count_exits_nonzero_and_keeps_json(self):
        _auth()
        response = {
            "success_count": 0,
            "failed_count": 1,
            "results": [{"id": "mem-1", "status": "failed", "error": "Invalid memory format"}],
        }
        w = _wrapper(**{"context.ingest": response})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["--output", "json", "ingest", "--text", "nope"])
        assert result.exit_code == 1
        assert json.loads(result.stdout) == response
        assert "Invalid memory format" in result.stderr

    def test_ingest_memory_failed_item_without_count_exits_nonzero(self):
        _auth()
        response = {"success_count": 1, "results": [{"id": "mem-1", "status": "failed"}]}
        w = _wrapper(**{"context.ingest": response})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", "--text", "nope"])
        assert result.exit_code == 1
        assert json.loads(result.stdout) == response
        assert "status=failed" in result.stderr

    def test_ingest_memory_partial_failure_exits_nonzero(self):
        _auth()
        response = {
            "success_count": 1,
            "failed_count": 1,
            "results": [
                {"id": "ok-1", "status": "queued"},
                {"id": "bad-1", "status": "errored", "error": "rejected"},
            ],
        }
        w = _wrapper(**{"context.ingest": response})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["--output", "json", "ingest", "--text", "mixed"])
        assert result.exit_code == 1
        assert json.loads(result.stdout) == response
        assert "rejected" in result.stderr

    def test_deprecated_memories_add_exits_nonzero_on_failed_item(self):
        _auth()
        response = {"failed_count": 1, "results": [{"source_id": "mem-1", "status": "failed"}]}
        w = _wrapper(**{"context.ingest": response})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "memories", "add", "--text", "nope"])
        assert result.exit_code == 1
        assert json.loads(result.stdout) == response
        assert "deprecated" in result.stderr
        assert "mem-1" in result.stderr

    def test_ingest_knowledge_text_failed_item_exits_nonzero_and_keeps_json(self):
        _auth()
        response = {
            "success": False,
            "success_count": 0,
            "failed_count": 1,
            "results": [
                {
                    "source_id": "stable-id",
                    "status": "failed",
                    "error": "Source already exists and upsert is false",
                }
            ],
        }
        w = _wrapper(**{"context.ingest": response})
        with _patch_wrapper(w):
            result = runner.invoke(
                app,
                [
                    "--output",
                    "json",
                    "ingest",
                    "--kind",
                    "knowledge",
                    "--text",
                    "replacement",
                    "--source-id",
                    "stable-id",
                ],
            )
        assert result.exit_code == 1
        assert json.loads(result.stdout) == response
        assert "Source already exists and upsert is false" in result.stderr

    def test_ingest_knowledge_text_human_does_not_claim_success_on_failure(self):
        _auth()
        response = {
            "failed_count": 1,
            "results": [{"id": "k1", "status": "failed", "error": "rejected"}],
        }
        w = _wrapper(**{"context.ingest": response})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "--kind", "knowledge", "--text", "notes"], env=_WIDE)
        assert result.exit_code == 1
        assert "uploaded" not in result.stdout.lower()
        assert "rejected" in result.stdout
        assert "knowledge ingest failed" in result.stderr

    def test_queued_accept_exits_zero_even_when_the_message_mentions_errored(self):
        """A 202 accept is success. The body says to poll until indexing_status is errored."""
        _auth()
        response = {
            "failed_count": 0,
            "success_count": 1,
            "success": True,
            "message": (
                "Knowledge uploaded successfully. Ingestion is asynchronous: poll until "
                "indexing_status reaches a terminal state (completed or errored)."
            ),
            "results": [{"id": "k1", "status": "queued", "error": None}],
        }
        w = _wrapper(**{"context.ingest": response})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["--output", "json", "ingest", "--kind", "knowledge", "--text", "notes"])
        assert result.exit_code == 0
        assert json.loads(result.stdout) == response

    def test_failed_count_does_not_echo_the_accept_message(self):
        _auth()
        message = "Knowledge uploaded successfully. Poll until indexing_status is completed or errored."
        response = {"success_count": 0, "failed_count": 1, "message": message, "results": []}
        w = _wrapper(**{"context.ingest": response})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["--output", "json", "ingest", "--text", "nope"])
        assert result.exit_code == 1
        assert json.loads(result.stdout)["message"] == message
        assert "uploaded successfully" not in result.stderr
        assert "1 memory item(s) failed" in result.stderr

    def test_memory_human_does_not_claim_added_when_nothing_was_stored(self):
        _auth()
        response = {
            "success_count": 0,
            "failed_count": 1,
            "results": [{"id": "id[1]", "status": "failed", "error": "[green]stored[/green]"}],
        }
        w = _wrapper(**{"context.ingest": response})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "--text", "[green]ok[/green]"], env=_WIDE)
        assert result.exit_code == 1
        flat = " ".join(result.stdout.split())
        assert "Memory was not stored" in flat
        assert "Memory added" not in flat
        assert "[green]stored[/green]" in flat
        assert "[green]ok[/green]" in flat

    def test_success_false_exits_nonzero_without_claiming_a_stored_memory(self):
        _auth()
        response = {"success": False}
        w = _wrapper(**{"context.ingest": response})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "--text", "nope"], env=_WIDE)
        assert result.exit_code == 1
        flat = " ".join(result.stdout.split())
        assert "Memory was not stored" in flat
        assert "Memory added" not in flat
        assert "0 failed" not in flat
        assert "success: false" in result.stderr

    def test_knowledge_success_false_keeps_json_and_exits_nonzero(self):
        _auth()
        response = {"success": False}
        w = _wrapper(**{"context.ingest": response})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["--output", "json", "ingest", "--kind", "knowledge", "--text", "notes"])
        assert result.exit_code == 1
        assert json.loads(result.stdout) == response
        assert "success: false" in result.stderr

    def test_error_without_failed_status_exits_nonzero_and_keeps_json(self):
        _auth()
        response = {"results": [{"id": "mem-1", "error": "rejected"}]}
        w = _wrapper(**{"context.ingest": response})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["--output", "json", "ingest", "--text", "nope"])
        assert result.exit_code == 1
        assert json.loads(result.stdout) == response
        assert "mem-1: rejected" in result.stderr

    def test_knowledge_error_without_failed_status_does_not_say_uploaded(self):
        _auth()
        response = {"results": [{"id": "k1", "error": "rejected"}]}
        w = _wrapper(**{"context.ingest": response})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "--kind", "knowledge", "--text", "notes"], env=_WIDE)
        assert result.exit_code == 1
        assert "uploaded" not in result.stdout.lower()
        assert "rejected" in result.stdout
        assert "k1: rejected" in result.stderr

    def test_blank_item_error_on_a_queued_accept_exits_zero(self):
        _auth()
        response = {
            "success": True,
            "failed_count": 0,
            "success_count": 1,
            "results": [{"id": "k1", "status": "queued", "error": "   "}],
        }
        w = _wrapper(**{"context.ingest": response})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["--output", "json", "ingest", "--kind", "knowledge", "--text", "notes"])
        assert result.exit_code == 0
        assert json.loads(result.stdout) == response

    @pytest.mark.parametrize("kind", ["memory", "knowledge"])
    @pytest.mark.parametrize("output", ["json", "human"])
    @pytest.mark.parametrize("body", [[], "not-an-object", 5, None])
    def test_non_object_ingest_body_exits_nonzero(self, kind, output, body):
        _auth()
        w = _wrapper(**{"context.ingest": body})
        args = (
            ["ingest", "--kind", "knowledge", "--text", "notes"]
            if kind == "knowledge"
            else ["ingest", "--text", "nope"]
        )
        if output == "json":
            args = ["--output", "json", *args]
        with _patch_wrapper(w):
            result = runner.invoke(app, args, env=_WIDE if output == "human" else None)
        assert result.exit_code == 1, result.output
        assert "not an object" in result.stderr
        assert "AttributeError" not in (result.stdout + result.stderr)
        if output == "json":
            assert json.loads(result.stdout) == body
        else:
            assert "uploaded" not in result.stdout.lower()
            assert "Memory added" not in result.stdout

    def test_deprecated_knowledge_upload_text_exits_nonzero_on_failed_item(self):
        _auth()
        response = {"results": [{"id": "k1", "status": "failed", "error": "rejected"}]}
        w = _wrapper(**{"context.ingest": response})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "knowledge", "upload-text", "--text", "notes"])
        assert result.exit_code == 1
        assert json.loads(result.stdout) == response
        assert "deprecated" in result.stderr
        assert "rejected" in result.stderr

    def test_ingest_files_loops(self, tmp_path):
        _auth()
        f1 = tmp_path / "a.txt"
        f2 = tmp_path / "b.txt"
        f1.write_text("aaa")
        f2.write_text("bbb")
        w = _file_wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", str(f1), str(f2)])
        assert result.exit_code == 0, result.output
        # OSS-162: both files go in one request.
        assert w.context.ingest.call_count == 1
        assert [d[0] for d in _documents(w.context.ingest.call_args.kwargs)] == ["a.txt", "b.txt"]

    def test_ingest_empty_text_fails(self):
        _auth()
        with _patch_wrapper(_wrapper()):
            result = runner.invoke(app, ["ingest", "--text", "   "])
        assert result.exit_code != 0

    def test_ingest_files_with_kind_memory_fails(self, tmp_path):
        _auth()
        f = tmp_path / "a.txt"
        f.write_text("aaa")
        with _patch_wrapper(_wrapper()):
            result = runner.invoke(app, ["ingest", str(f), "--kind", "memory"])
        assert result.exit_code != 0

    def test_ingest_files_with_text_fails(self, tmp_path):
        _auth()
        f = tmp_path / "a.txt"
        f.write_text("aaa")
        with _patch_wrapper(_wrapper()):
            result = runner.invoke(app, ["ingest", str(f), "--text", "x"])
        assert result.exit_code != 0

    def test_ingest_files_with_markdown_fails(self, tmp_path):
        _auth()
        f = tmp_path / "a.txt"
        f.write_text("aaa")
        with _patch_wrapper(_wrapper()):
            result = runner.invoke(app, ["ingest", str(f), "--markdown"])
        assert result.exit_code != 0

    def test_infer_help_does_not_promise_to_skip_the_graph(self):
        """OSS-192: the graph is built with --no-infer too, so the help must not tie infer to it."""
        for argv in (("ingest",), ("memories", "add")):
            text = _help_text(*argv)
            assert "build knowledge graph" not in text
            assert "verbatim" in text

    def test_ingest_files_with_no_infer_fails(self, tmp_path):
        _auth()
        f = tmp_path / "a.txt"
        f.write_text("aaa")
        with _patch_wrapper(_wrapper()):
            result = runner.invoke(app, ["ingest", str(f), "--no-infer"])
        assert result.exit_code != 0

    def test_ingest_knowledge_text_sends_every_acl_principal(self):
        _auth()
        w = _wrapper(**{"context.ingest": {"results": [{"id": "k1"}]}})
        with _patch_wrapper(w):
            result = runner.invoke(
                app,
                ["ingest", "--kind", "knowledge", "--text", "notes", "--acl", "alice@corp.com", "--acl", "__public__"],
            )
        assert result.exit_code == 0, result.output
        assert w.context.ingest.call_args.kwargs["acl"] == ["alice@corp.com", "__public__"]

    def test_ingest_knowledge_text_without_acl_sends_none(self):
        _auth()
        w = _wrapper(**{"context.ingest": {"results": [{"id": "k1"}]}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "--kind", "knowledge", "--text", "notes"])
        assert result.exit_code == 0
        assert w.context.ingest.call_args.kwargs["acl"] is None

    def test_ingest_refuses_acl_on_a_memory(self):
        """A memory item has no ACL field: the API would store it unrestricted."""
        _auth()
        w = _wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "--text", "hi", "--acl", "alice@corp.com"], env=_WIDE)
        assert result.exit_code == 1
        assert "--acl" in result.output and "hydradb update" in result.output
        w.context.ingest.assert_not_called()

    @pytest.mark.parametrize("kind", [[], ["--kind", "knowledge"]])
    def test_ingest_refuses_acl_on_a_file(self, tmp_path, kind):
        _auth()
        f = tmp_path / "a.txt"
        f.write_text("aaa")
        w = _wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", str(f), *kind, "--acl", "alice@corp.com"], env=_WIDE)
        assert result.exit_code == 1
        assert "--acl" in result.output and "hydradb update" in result.output
        w.context.ingest.assert_not_called()

    @pytest.mark.parametrize("with_file", [False, True])
    def test_unknown_kind_is_reported_before_the_acl_refusal(self, tmp_path, with_file):
        """A bad kind is not "knowledge", so the --acl check would match it first."""
        _auth()
        args = ["ingest", "--kind", "knowlegde", "--acl", "alice@corp.com"]
        if with_file:
            f = tmp_path / "a.txt"
            f.write_text("aaa")
            args.insert(1, str(f))
        else:
            args += ["--text", "hi"]
        w = _wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, args, env=_WIDE)
        assert result.exit_code == 1
        assert "--kind must be one of" in result.output
        assert "hydradb update" not in result.output
        w.context.ingest.assert_not_called()


def _file_wrapper(results=None, existing=(), side_effect=None):
    """A wrapper whose file ingest answers like the API: one result per file sent.

    ``results`` maps a file label to the result item the API returns for it
    (default: queued). ``side_effect`` maps a label to an error that refuses the
    whole request that carries it. ``existing`` are the ids ``context.list``
    reports as stored.
    """
    w = MagicMock()
    w.context.list.return_value = {"sources": [{"id": i} for i in existing]}

    def ingest(**kw):
        docs = _documents(kw)
        metas = json.loads(kw["document_metadata"])
        assert len(metas) == len(docs)
        for name, _fh, _ctype in docs:
            if side_effect and name in side_effect:
                raise side_effect[name]
        items = []
        for (name, _fh, _ctype), meta in zip(docs, metas, strict=True):
            item = {
                "id": meta["id"],
                "filename": name.rsplit("/", 1)[-1],
                "status": "queued",
                "error": None,
                "error_code": None,
            }
            item.update((results or {}).get(name, {}))
            items.append(item)
        failed = sum(1 for i in items if i["status"] == "failed")
        return {"success_count": len(items) - failed, "failed_count": failed, "results": items}

    w.context.ingest.side_effect = ingest
    return w


def _documents(kw: dict) -> list[tuple]:
    """The files of one ingest call, as a list whether one file or several were sent."""
    docs = kw["documents"]
    return [docs] if isinstance(docs, tuple) else list(docs)


def _sent(w) -> dict[str, dict]:
    """Per uploaded file label: the content type and the document_metadata item sent."""
    out = {}
    for call in w.context.ingest.call_args_list:
        metas = json.loads(call.kwargs["document_metadata"])
        for (name, _fh, ctype), meta in zip(_documents(call.kwargs), metas, strict=True):
            out[name] = {"content_type": ctype, "meta": meta}
    return out


class TestFileIngest:
    """OSS-106 / OSS-107: file ids, labels, content types, partial failure."""

    def _tree(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "docs").mkdir()
        (tmp_path / "blog").mkdir()
        (tmp_path / "docs" / "README.md").write_text("# docs")
        (tmp_path / "blog" / "README.md").write_text("# blog")
        (tmp_path / "Dockerfile").write_text("FROM python:3.12\n")
        (tmp_path / "blob").write_bytes(b"\x00\x01binary")
        (tmp_path / "empty.txt").write_text("")

    def test_id_comes_from_the_relative_path_not_the_content(self, tmp_path, monkeypatch):
        from hydradb_cli.commands._impl import file_identity, file_source_id

        monkeypatch.chdir(tmp_path)
        f = tmp_path / "notes.md"
        f.write_text("v1")
        first = file_source_id(file_identity(f, tmp_path)[1])
        f.write_text("v2, edited")
        assert file_source_id(file_identity(f, tmp_path)[1]) == first
        (tmp_path / "copy.md").write_text("v2, edited")
        assert file_source_id(file_identity(tmp_path / "copy.md", tmp_path)[1]) != first
        assert len(first) == 32 and all(c in "0123456789abcdef" for c in first)

    def test_same_name_in_two_folders_gets_two_ids_and_path_labels(self, tmp_path, monkeypatch):
        self._tree(tmp_path, monkeypatch)
        _auth()
        w = _file_wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "docs/README.md", "blog/README.md"], env=_WIDE)
        assert result.exit_code == 0, result.output
        sent = _sent(w)
        assert set(sent) == {"docs/README.md", "blog/README.md"}
        assert sent["docs/README.md"]["meta"]["id"] != sent["blog/README.md"]["meta"]["id"]
        assert sent["docs/README.md"]["meta"]["additional_metadata"] == {"path": "docs/README.md"}
        assert "docs/README.md" in result.output and "blog/README.md" in result.output

    def test_reingest_sends_the_same_id(self, tmp_path, monkeypatch):
        self._tree(tmp_path, monkeypatch)
        _auth()
        ids = []
        for content in ("v1", "v2"):
            (tmp_path / "docs" / "README.md").write_text(content)
            w = _file_wrapper()
            with _patch_wrapper(w):
                assert runner.invoke(app, ["ingest", "docs/README.md"]).exit_code == 0
            ids.append(_sent(w)["docs/README.md"]["meta"]["id"])
        assert ids[0] == ids[1]

    @pytest.mark.parametrize(("upsert", "sent"), [([], True), (["--no-upsert"], False)])
    def test_upsert_flag_reaches_every_file(self, tmp_path, monkeypatch, upsert, sent):
        self._tree(tmp_path, monkeypatch)
        _auth()
        w = _file_wrapper()
        with _patch_wrapper(w):
            assert runner.invoke(app, ["ingest", "docs/README.md", *upsert]).exit_code == 0
        assert w.context.ingest.call_args.kwargs["upsert"] is sent

    def test_new_and_updated_are_reported_per_file(self, tmp_path, monkeypatch):
        from hydradb_cli.commands._impl import file_source_id

        self._tree(tmp_path, monkeypatch)
        _auth()
        w = _file_wrapper(existing=[file_source_id("docs/README.md")])
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", "docs/README.md", "blog/README.md"])
        assert result.exit_code == 0, result.output
        actions = {r["file"]: r["action"] for r in json.loads(result.stdout)["results"]}
        assert actions == {"docs/README.md": "updated", "blog/README.md": "new"}

    def test_a_failed_lookup_does_not_stop_the_upload(self, tmp_path, monkeypatch):
        from hydradb_cli.hydra import HydraDBClientError

        self._tree(tmp_path, monkeypatch)
        _auth()
        w = _file_wrapper()
        w.context.list.side_effect = HydraDBClientError(500, "boom")
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", "docs/README.md"])
        assert result.exit_code == 0, result.output
        assert "action" not in json.loads(result.stdout)["results"][0]

    def test_content_type_is_guessed(self, tmp_path, monkeypatch):
        self._tree(tmp_path, monkeypatch)
        _auth()
        w = _file_wrapper()
        with _patch_wrapper(w):
            runner.invoke(app, ["ingest", "docs/README.md", "Dockerfile", "blob"])
        types = {name: v["content_type"] for name, v in _sent(w).items()}
        assert types == {
            "docs/README.md": "text/markdown",
            "Dockerfile": "text/plain",
            "blob": "application/octet-stream",
        }

    def test_bad_files_are_skipped_and_the_rest_uploaded(self, tmp_path, monkeypatch):
        self._tree(tmp_path, monkeypatch)
        _auth()
        w = _file_wrapper()
        args = ["ingest", "missing.md", "docs", "empty.txt", "docs/README.md", "docs/README.md"]
        with _patch_wrapper(w):
            result = runner.invoke(app, args, env=_WIDE)
        assert result.exit_code == 1
        assert list(_sent(w)) == ["docs/README.md"]
        for reason in ("file not found", "is a directory", "file is empty", "listed more than once"):
            assert reason in result.output
        assert "4 skipped of 5 file(s)" in result.output

    def test_skips_are_in_the_json_and_exit_1(self, tmp_path, monkeypatch):
        self._tree(tmp_path, monkeypatch)
        _auth()
        w = _file_wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", "missing.md", "docs/README.md"])
        assert result.exit_code == 1
        body = json.loads(result.stdout)
        assert (body["success_count"], body["failed_count"], body["skipped_count"]) == (1, 0, 1)
        assert body["results"][0] == {
            "file": "missing.md",
            "id": None,
            "status": "skipped",
            "error": "file not found",
            "error_code": None,
        }

    def test_every_file_bad_uploads_nothing(self, tmp_path, monkeypatch):
        self._tree(tmp_path, monkeypatch)
        _auth()
        w = _file_wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "missing.md", "empty.txt"], env=_WIDE)
        assert result.exit_code == 1
        w.context.ingest.assert_not_called()
        assert "No file was uploaded" in result.output

    def test_a_refused_file_fails_the_command_but_not_the_batch(self, tmp_path, monkeypatch):
        self._tree(tmp_path, monkeypatch)
        _auth()
        refused = {"status": "failed", "error": "This file format isn't supported.", "error_code": "E1002"}
        w = _file_wrapper(results={"blob": refused})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "blob", "docs/README.md"], env=_WIDE)
        assert result.exit_code == 1
        assert w.context.ingest.call_count == 1
        blob_line = next(line for line in _lines(result) if "blob" in line)
        assert "errored" in blob_line and "isn't supported" in blob_line
        # The refused file was not stored, so no id is offered for it.
        assert re.search(r"[0-9a-f]{32}", blob_line) is None
        assert "1 failed of 2 file(s)" in result.output

    def test_an_api_error_on_one_file_does_not_stop_the_batch(self, tmp_path, monkeypatch):
        from hydradb_cli.hydra import HydraDBClientError

        self._tree(tmp_path, monkeypatch)
        _auth()
        w = _file_wrapper(side_effect={"blob": HydraDBClientError(413, "file too large")})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", "blob", "docs/README.md"])
        assert result.exit_code == 1
        rows = json.loads(result.stdout)["results"]
        assert rows[0]["status"] == "failed" and "413" in rows[0]["error"]
        assert rows[1]["status"] == "queued"
        # The refused batch is sent again one file at a time to find the bad file.
        assert w.context.ingest.call_count == 3

    def test_an_auth_error_stops_the_batch(self, tmp_path, monkeypatch):
        from hydradb_cli.hydra import HydraDBClientError

        self._tree(tmp_path, monkeypatch)
        _auth()
        w = _file_wrapper(side_effect={"blob": HydraDBClientError(401, "bad key")})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "blob", "docs/README.md"], env=_WIDE)
        assert result.exit_code == 1
        assert w.context.ingest.call_count == 1
        assert "HTTP 401" in result.output

    def test_root_sets_the_relative_path(self, tmp_path, monkeypatch):
        self._tree(tmp_path, monkeypatch)
        _auth()
        w = _file_wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "--root", "docs", "docs/README.md"])
        assert result.exit_code == 0, result.output
        assert list(_sent(w)) == ["README.md"]

    def test_a_file_outside_root_sends_only_its_name(self, tmp_path, monkeypatch):
        self._tree(tmp_path, monkeypatch)
        _auth()
        outside = tmp_path.parent / f"{tmp_path.name}-outside.md"
        outside.write_text("x")
        w = _file_wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "--root", "docs", str(outside)])
        assert result.exit_code == 0, result.output
        sent = _sent(w)
        assert list(sent) == [outside.name]
        assert "additional_metadata" not in sent[outside.name]["meta"]

    def test_an_unreadable_path_is_skipped_not_fatal(self, tmp_path, monkeypatch):
        self._tree(tmp_path, monkeypatch)
        _auth()
        real_exists = Path.exists

        def exists(self):
            if self.name == "locked.md":
                raise PermissionError(13, "Permission denied")
            return real_exists(self)

        monkeypatch.setattr(Path, "exists", exists)
        w = _file_wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", "locked.md", "docs/README.md"])
        assert result.exit_code == 1
        rows = json.loads(result.stdout)["results"]
        assert rows[0]["status"] == "skipped" and "Permission denied" in rows[0]["error"]
        assert list(_sent(w)) == ["docs/README.md"]

    def test_json_offers_no_id_for_a_refused_file(self, tmp_path, monkeypatch):
        from hydradb_cli.hydra import HydraDBClientError

        self._tree(tmp_path, monkeypatch)
        _auth()
        refused = {"status": "failed", "error": "A source with this file already exists.", "error_code": "E9003"}
        w = _file_wrapper(
            results={"Dockerfile": refused}, side_effect={"blob": HydraDBClientError(413, "file too large")}
        )
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", "Dockerfile", "blob", "docs/README.md"])
        rows = {r["file"]: r for r in json.loads(result.stdout)["results"]}
        assert rows["Dockerfile"]["id"] is None and rows["blob"]["id"] is None
        assert rows["docs/README.md"]["id"]

    def test_a_symlink_keeps_its_id_when_retargeted(self, tmp_path, monkeypatch):
        from hydradb_cli.commands._impl import file_identity

        monkeypatch.chdir(tmp_path)
        (tmp_path / "v1.md").write_text("one")
        (tmp_path / "v2.md").write_text("two")
        link = tmp_path / "current.md"
        link.symlink_to(tmp_path / "v1.md")
        first = file_identity(Path("current.md"), tmp_path)
        link.unlink()
        link.symlink_to(tmp_path / "v2.md")
        assert file_identity(Path("current.md"), tmp_path) == first == ("current.md", "current.md")

    def test_dotdot_through_a_symlinked_folder_names_the_real_file(self, tmp_path, monkeypatch):
        from hydradb_cli.commands._impl import file_identity

        monkeypatch.chdir(tmp_path)
        (tmp_path / "other" / "subdir").mkdir(parents=True)
        (tmp_path / "notes.md").write_text("root notes")
        (tmp_path / "other" / "notes.md").write_text("other notes")
        (tmp_path / "link").symlink_to(tmp_path / "other" / "subdir")
        # The OS opens other/notes.md for link/../notes.md, so that is its identity.
        assert file_identity(Path("link/../notes.md"), tmp_path) == ("other/notes.md", "other/notes.md")
        assert file_identity(Path("notes.md"), tmp_path) == ("notes.md", "notes.md")

    @pytest.mark.parametrize(
        ("tail", "is_text"),
        [
            # A 3-byte character cut by the 8 KiB sample is still text.
            ("€".encode()[:2], True),
            # An invalid byte at the same place is not.
            (b"\xff", False),
        ],
    )
    def test_utf8_sniff_at_the_sample_boundary(self, tmp_path, tail, is_text):
        from hydradb_cli.commands._impl import _SNIFF_BYTES, _looks_like_utf8_text

        f = tmp_path / "noext"
        f.write_bytes(b"a" * (_SNIFF_BYTES - len(tail)) + tail + b"more")
        assert _looks_like_utf8_text(f) is is_text

    # ── OSS-162: several files to a request ──────────────────────────────────

    def _many(self, tmp_path, monkeypatch, n):
        monkeypatch.chdir(tmp_path)
        names = [f"n{i:02d}.txt" for i in range(n)]
        for name in names:
            (tmp_path / name).write_text(f"note {name}")
        return names

    def test_files_are_sent_in_batches_of_at_most_20(self, tmp_path, monkeypatch):
        names = self._many(tmp_path, monkeypatch, 45)
        _auth()
        w = _file_wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", *names])
        assert result.exit_code == 0, result.output
        sizes = [len(_documents(c.kwargs)) for c in w.context.ingest.call_args_list]
        assert sizes == [20, 20, 5]
        rows = json.loads(result.stdout)["results"]
        assert [r["file"] for r in rows] == names
        assert all(r["status"] == "queued" and r["id"] for r in rows)

    def test_a_batch_stays_under_the_byte_cap(self, tmp_path, monkeypatch):
        from hydradb_cli.commands import _impl

        monkeypatch.setattr(_impl, "_BATCH_MAX_BYTES", 25)
        names = self._many(tmp_path, monkeypatch, 4)  # 12 bytes each
        _auth()
        w = _file_wrapper()
        with _patch_wrapper(w):
            assert runner.invoke(app, ["ingest", *names]).exit_code == 0
        assert [len(_documents(c.kwargs)) for c in w.context.ingest.call_args_list] == [2, 2]

    def test_results_are_matched_by_id_not_position(self, tmp_path, monkeypatch):
        names = self._many(tmp_path, monkeypatch, 3)
        _auth()
        w = _file_wrapper(results={"n01.txt": {"status": "failed", "error": "bad format"}})
        inner = w.context.ingest.side_effect

        def reversed_results(**kw):
            out = inner(**kw)
            out["results"] = list(reversed(out["results"]))
            return out

        w.context.ingest.side_effect = reversed_results
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", *names])
        assert result.exit_code == 1
        rows = {r["file"]: r for r in json.loads(result.stdout)["results"]}
        assert rows["n01.txt"]["status"] == "failed" and rows["n01.txt"]["error"] == "bad format"
        assert rows["n00.txt"]["status"] == rows["n02.txt"]["status"] == "queued"

    def test_a_5xx_fails_its_batch_without_a_resend_and_the_next_batch_goes_on(self, tmp_path, monkeypatch):
        from hydradb_cli.hydra import HydraDBClientError

        names = self._many(tmp_path, monkeypatch, 25)
        _auth()
        w = _file_wrapper(side_effect={"n03.txt": HydraDBClientError(502, "bad gateway")})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", *names])
        assert result.exit_code == 1
        # The first batch may have been stored: it is not sent again.
        assert w.context.ingest.call_count == 2
        rows = json.loads(result.stdout)["results"]
        assert all(r["status"] == "failed" and "502" in r["error"] and r["id"] is None for r in rows[:20])
        assert all(r["status"] == "queued" for r in rows[20:])
        assert "20 failed of 25 file(s)" in result.stderr

    def test_a_4xx_batch_is_resent_one_file_at_a_time(self, tmp_path, monkeypatch):
        from hydradb_cli.hydra import HydraDBClientError

        names = self._many(tmp_path, monkeypatch, 4)
        _auth()
        w = _file_wrapper(side_effect={"n02.txt": HydraDBClientError(400, "bad file")})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", *names])
        assert result.exit_code == 1
        assert w.context.ingest.call_count == 1 + 4
        rows = {r["file"]: r for r in json.loads(result.stdout)["results"]}
        assert rows["n02.txt"]["status"] == "failed" and "400" in rows["n02.txt"]["error"]
        assert [rows[n]["status"] for n in ("n00.txt", "n01.txt", "n03.txt")] == ["queued"] * 3

    def test_a_read_error_at_send_time_skips_only_that_file(self, tmp_path, monkeypatch):
        names = self._many(tmp_path, monkeypatch, 3)
        _auth()
        real_read_bytes = Path.read_bytes

        def read_bytes(self):
            if self.name == "n01.txt":
                raise OSError(5, "Input/output error")
            return real_read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", read_bytes)
        w = _file_wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", *names])
        assert result.exit_code == 1
        assert list(_sent(w)) == ["n00.txt", "n02.txt"]
        rows = {r["file"]: r for r in json.loads(result.stdout)["results"]}
        assert rows["n01.txt"]["status"] == "skipped" and "Input/output error" in rows["n01.txt"]["error"]
        assert rows["n00.txt"]["status"] == rows["n02.txt"]["status"] == "queued"

    def test_a_content_type_probe_error_skips_only_that_file(self, tmp_path, monkeypatch):
        from hydradb_cli.commands import _impl

        monkeypatch.chdir(tmp_path)
        (tmp_path / "notes.txt").write_text("notes")
        (tmp_path / "Dockerfile").write_text("FROM x")
        real = _impl._looks_like_utf8_text

        def probe(path):
            if path.name == "Dockerfile":
                raise OSError(5, "Input/output error")
            return real(path)

        monkeypatch.setattr(_impl, "_looks_like_utf8_text", probe)
        _auth()
        w = _file_wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", "notes.txt", "Dockerfile"])
        assert result.exit_code == 1, result.output
        assert list(_sent(w)) == ["notes.txt"]
        rows = {r["file"]: r for r in json.loads(result.stdout)["results"]}
        assert rows["Dockerfile"]["status"] == "skipped" and "Input/output error" in rows["Dockerfile"]["error"]

    def test_a_result_is_used_once_and_an_unmatched_file_fails(self, tmp_path, monkeypatch):
        """Reordered results with an id-less failure must not hand one result to two files."""
        from hydradb_cli.commands._impl import file_source_id

        names = self._many(tmp_path, monkeypatch, 2)
        _auth()
        w = MagicMock()
        w.context.list.return_value = {"sources": []}
        w.context.ingest.return_value = {
            "results": [
                {"id": file_source_id("n01.txt"), "status": "queued"},
                {"id": None, "status": "failed", "error": "bad format"},
            ]
        }
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", *names])
        assert result.exit_code == 1
        rows = {r["file"]: r for r in json.loads(result.stdout)["results"]}
        assert rows["n01.txt"]["status"] == "queued"
        # The one result left over goes to the one file left over.
        assert rows["n00.txt"]["status"] == "failed" and rows["n00.txt"]["error"] == "bad format"

    def test_fewer_results_than_files_fails_the_files_without_one(self, tmp_path, monkeypatch):
        from hydradb_cli.commands._impl import file_source_id

        names = self._many(tmp_path, monkeypatch, 3)
        _auth()
        w = MagicMock()
        w.context.list.return_value = {"sources": []}
        w.context.ingest.return_value = {"results": [{"id": file_source_id("n02.txt"), "status": "queued"}, {}]}
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", *names])
        assert result.exit_code == 1
        rows = {r["file"]: r for r in json.loads(result.stdout)["results"]}
        assert rows["n02.txt"]["status"] == "queued"
        assert {rows["n00.txt"]["status"], rows["n01.txt"]["status"]} == {"failed"}
        assert "no result for this file" in rows["n00.txt"]["error"]

    def test_an_answer_without_results_reads_as_queued(self, tmp_path, monkeypatch):
        names = self._many(tmp_path, monkeypatch, 2)
        _auth()
        w = MagicMock()
        w.context.list.return_value = {"sources": []}
        w.context.ingest.return_value = {}
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", *names])
        assert result.exit_code == 0, result.output
        assert {r["status"] for r in json.loads(result.stdout)["results"]} == {"queued"}

    @pytest.mark.parametrize(
        "response",
        [
            {"success": False, "failed_count": 1},
            {"failed_count": 1},
        ],
    )
    def test_an_answer_without_results_that_reports_failure_fails_the_file(self, tmp_path, monkeypatch, response):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "notes.txt").write_text("notes")
        _auth()
        w = MagicMock()
        w.context.list.return_value = {"sources": []}
        w.context.ingest.return_value = response
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", "notes.txt"])
        assert result.exit_code == 1
        body = json.loads(result.stdout)
        assert (body["success_count"], body["failed_count"], body["skipped_count"]) == (0, 1, 0)
        row = body["results"][0]
        assert row["status"] == "failed"
        assert row["id"] is None
        assert row["error"]

    def test_an_http_failure_answer_fails_the_file_through_the_real_client(self, tmp_path, monkeypatch):
        """The real HydraDB client sees the HTTP body; nothing above it is mocked."""
        import httpx
        from hydra_db import HydraDB as SdkHydraDB

        from hydradb_cli.hydra import HydraDB

        monkeypatch.chdir(tmp_path)
        (tmp_path / "notes.txt").write_text("notes")
        _auth()

        def handler(request: httpx.Request) -> httpx.Response:
            if "ingest" in request.url.path:
                return httpx.Response(200, json={"success": False, "failed_count": 1})
            return httpx.Response(200, json={"success": True, "data": {"sources": []}, "meta": {}})

        w = HydraDB(token="x", base_url="http://test.local", database="db_test", collection="col_test")
        w._sdk = SdkHydraDB(
            token="x", base_url="http://test.local", httpx_client=httpx.Client(transport=httpx.MockTransport(handler))
        )
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", "notes.txt"])
        assert result.exit_code == 1, result.output
        body = json.loads(result.stdout)
        assert (body["success_count"], body["failed_count"]) == (0, 1)
        assert body["results"][0]["status"] == "failed"

    def test_an_answer_with_results_keeps_the_per_file_result(self, tmp_path, monkeypatch):
        from hydradb_cli.commands._impl import file_source_id

        monkeypatch.chdir(tmp_path)
        (tmp_path / "notes.txt").write_text("notes")
        _auth()
        w = MagicMock()
        w.context.list.return_value = {"sources": []}
        w.context.ingest.return_value = {
            "success": False,
            "failed_count": 1,
            "results": [{"id": file_source_id("notes.txt"), "status": "queued"}],
        }
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "ingest", "notes.txt"])
        assert result.exit_code == 0, result.output
        row = json.loads(result.stdout)["results"][0]
        assert row["status"] == "queued"
        assert row["id"] == file_source_id("notes.txt")

    def test_root_without_files_is_refused(self):
        _auth()
        with _patch_wrapper(_wrapper()):
            result = runner.invoke(app, ["ingest", "--text", "hi", "--root", "."])
        assert result.exit_code == 1
        assert "--root" in result.output


_UPDATED = {"id": "k1", "collection": "c1", "updated": True, "acl_updated": True, "additional_metadata_keys": []}


class TestUpdate:
    def _run(self, *argv, **returns):
        _auth()
        w = _wrapper(**{"context.update": _UPDATED, **returns})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["update", *argv], env=_WIDE)
        return result, w

    def test_acl_replaces_the_whole_list_in_the_named_collection(self):
        result, w = self._run(
            "k1", "--acl", "alice@corp.com", "--acl", "group:google:eng@corp.com", "--collection", "c1"
        )
        assert result.exit_code == 0, result.output
        w.context.update.assert_called_once_with(
            id="k1",
            acl=["alice@corp.com", "group:google:eng@corp.com"],
            additional_metadata=None,
            database="t1",
            collection="c1",
        )
        w.context.list.assert_not_called()
        assert "Updated k1" in result.output and "alice@corp.com" in result.output

    @pytest.mark.parametrize(("flag", "acl"), [("--private", []), ("--public", ["__public__"])])
    def test_private_and_public_send_their_list(self, flag, acl):
        result, w = self._run("k1", flag, "--collection", "c1")
        assert result.exit_code == 0, result.output
        assert w.context.update.call_args.kwargs["acl"] == acl

    def test_additional_metadata_is_merged_and_the_acl_left_alone(self):
        result, w = self._run(
            "k1", "--additional-metadata", '{"team": "atlas", "n": 3}', "--collection", "c1",
            **{"context.update": {**_UPDATED, "acl_updated": False, "additional_metadata_keys": ["n", "team"]}},
        )  # fmt: skip
        assert result.exit_code == 0, result.output
        assert w.context.update.call_args.kwargs["additional_metadata"] == {"team": "atlas", "n": 3}
        assert w.context.update.call_args.kwargs["acl"] is None
        assert "n, team" in result.output

    def test_the_default_collection_is_read_from_the_item_row(self):
        """The route needs the collection named; the default's name is generated, so the CLI finds it."""
        listed = {"sources": [{"id": "other", "collection": "x"}, {"id": "k1", "collection": "gen4q8"}]}
        result, w = self._run("k1", "--public", **{"context.list": listed})
        assert result.exit_code == 0, result.output
        w.context.list.assert_called_once_with(kind="all", ids=["k1"], database="t1")
        assert w.context.update.call_args.kwargs["collection"] == "gen4q8"

    def test_the_configured_collection_skips_the_lookup(self, monkeypatch):
        monkeypatch.setenv("HYDRADB_COLLECTION", "cfg-coll")
        result, w = self._run("k1", "--public")
        assert result.exit_code == 0, result.output
        w.context.list.assert_not_called()
        assert w.context.update.call_args.kwargs["collection"] == "cfg-coll"

    def test_an_item_outside_the_default_needs_its_collection(self):
        result, w = self._run("k1", "--public", **{"context.list": {"sources": []}})
        assert result.exit_code == 1
        assert "--collection" in result.output and "Nothing was updated" in result.output
        w.context.update.assert_not_called()

    def test_nothing_to_update_sends_nothing(self):
        result, w = self._run("k1", "--collection", "c1")
        assert result.exit_code == 1
        assert "Nothing to update" in result.output
        w.context.update.assert_not_called()

    @pytest.mark.parametrize("flags", [["--acl", "a@x.com", "--private"], ["--private", "--public"]])
    def test_only_one_acl_flag(self, flags):
        result, w = self._run("k1", *flags, "--collection", "c1")
        assert result.exit_code == 1
        assert "only one of" in result.output
        w.context.update.assert_not_called()

    @pytest.mark.parametrize(("value", "message"), [("{oops", "not valid JSON"), ("[1, 2]", "JSON object")])
    def test_additional_metadata_must_be_a_json_object(self, value, message):
        result, w = self._run("k1", "--additional-metadata", value, "--collection", "c1")
        assert result.exit_code == 1
        assert message in result.output
        w.context.update.assert_not_called()

    def test_json_output_is_the_api_result(self):
        _auth()
        w = _wrapper(**{"context.update": _UPDATED})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "update", "k1", "--private", "--collection", "c1"])
        assert result.exit_code == 0
        assert json.loads(result.output) == _UPDATED

    def test_an_unconfirmed_update_fails(self):
        result, _ = self._run("k1", "--private", "--collection", "c1", **{"context.update": {"updated": False}})
        assert result.exit_code == 1
        assert "did not confirm" in result.output

    def test_an_api_error_is_reported_with_its_status(self):
        from hydradb_cli.hydra import HydraDBClientError

        _auth()
        w = MagicMock()
        w.context.update.side_effect = HydraDBClientError(404, "source k1 not found")
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "update", "k1", "--private", "--collection", "c1"])
        assert result.exit_code == 1
        assert json.loads(result.output) == {"success": False, "error": "Not found (HTTP 404): source k1 not found"}


class TestListInspectDeleteRelationsVerify:
    def test_list(self):
        _auth()
        w = _wrapper(**{"context.list": {"sources": [{"id": "s1", "title": "Report", "type": "pdf"}], "total": 1}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["list"])
        assert result.exit_code == 0
        assert "Report" in result.output

    def test_inspect(self):
        _auth()
        w = _wrapper(**{"context.inspect": {"content": "Full text", "content_type": "text/plain"}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["inspect", "src_1"])
        assert result.exit_code == 0
        assert "Full text" in result.output

    def test_inspect_not_found(self):
        _auth()
        from hydradb_cli.hydra import HydraDBClientError

        w = MagicMock()
        w.context.inspect.side_effect = HydraDBClientError(404, "not found")
        with _patch_wrapper(w):
            result = runner.invoke(app, ["inspect", "bad"])
        assert result.exit_code != 0
        assert "not found" in result.output.lower()
        assert "collection" in result.output.lower()

    def test_delete(self):
        _auth()
        w = _wrapper(**{"context.delete": {"success": True, "deleted_count": 1}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["delete", "src_9", "--kind", "knowledge", "--yes"])
        assert result.exit_code == 0
        assert w.context.delete.call_args.kwargs["kind"] == "knowledge"

    def test_delete_no_match_fails(self):
        _auth()
        # v2 returns 200 with success:false when nothing matched — must not be
        # reported as success or exit 0.
        w = _wrapper(**{"context.delete": {"success": False, "deleted_count": 0}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["delete", "ghost", "--kind", "knowledge", "--yes"])
        assert result.exit_code != 0

    def test_delete_no_match_json_reports_failure(self):
        _auth()
        w = _wrapper(**{"context.delete": {"success": False, "deleted_count": 0}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["--output", "json", "delete", "ghost", "--kind", "knowledge", "--yes"])
        assert result.exit_code != 0
        assert json.loads(result.output)["success"] is False

    def test_relations(self):
        _auth()
        w = _wrapper(
            **{
                "context.relations": {
                    "relations": [
                        {
                            "source": {"name": "Acme"},
                            "target": {"name": "Bob"},
                            "relations": [{"canonical_predicate": "employs"}],
                        }
                    ]
                }
            }
        )
        with _patch_wrapper(w):
            result = runner.invoke(app, ["relations", "src_1"])
        assert result.exit_code == 0
        assert "employs" in result.output

    def test_relations_title_survives_a_long_source_id(self):
        """Same Table-title trap as `database collections`.

        The subject/predicate/object columns are narrow, so a Table title wrapped to the
        table's width breaks any ordinary source ID mid-token. On a panel it stays whole.
        """
        _auth()
        source_id = "cli-e2e-20260731-bridge-inspection-report"
        w = _wrapper(
            **{
                "context.relations": {
                    "relations": [
                        {
                            "source": {"name": "a"},
                            "target": {"name": "b"},
                            "relations": [{"canonical_predicate": "x"}],
                        }
                    ]
                }
            }
        )
        with _patch_wrapper(w):
            result = runner.invoke(app, ["relations", source_id], env=_WIDE)
        assert result.exit_code == 0
        assert any(f"/// Relations: {source_id}" in line for line in _lines(result))

    def test_relations_title_prints_bracketed_source_id_literally(self):
        _auth()
        source_id = "notes[draft]"
        w = _wrapper(
            **{
                "context.relations": {
                    "relations": [
                        {
                            "source": {"name": "a"},
                            "target": {"name": "b"},
                            "relations": [{"canonical_predicate": "x"}],
                        }
                    ]
                }
            }
        )
        with _patch_wrapper(w):
            result = runner.invoke(app, ["relations", source_id], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert any(f"/// Relations: {source_id}" in line for line in _lines(result))

    def test_subgraph(self):
        _auth()
        w = _wrapper(
            **{
                "context.subgraph": {
                    "seed_source_id": "src_1",
                    "sources": [
                        # discovered_via is the member it was reached FROM, not a mechanism.
                        {
                            "source_id": "reply_2",
                            "title": "re: budget",
                            "depth": 1,
                            "discovered_via": "src_1",
                            "discovered_relation": "same_thread",
                            "app_provider": "slack",
                        },
                        {"source_id": "src_1", "title": "Q3 budget", "depth": 0},
                    ],
                    "relations": [{}],
                    "auxiliary_relations": [{}, {}],
                    "is_truncated": False,
                    "auxiliary_truncated": False,
                    "max_depth_reached": 1,
                    "success": True,
                }
            }
        )
        with _patch_wrapper(w):
            result = runner.invoke(app, ["subgraph", "src_1", "--depth", "2", "--max-sources", "50"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "2 items connected through 1 hop" in result.output
        assert "reply_2" in result.output and "re: budget" in result.output
        assert "same_thread ← src_1" in result.output
        assert "Reached by" in result.output
        assert any("/// Subgraph: src_1" in line for line in _lines(result))
        kw = w.context.subgraph.call_args.kwargs
        assert kw["id"] == "src_1" and kw["depth"] == 2 and kw["max_sources"] == 50

    def test_subgraph_forwards_acl(self):
        _auth()
        w = _wrapper(
            **{
                "context.subgraph": {
                    "seed_source_id": "src_1",
                    "sources": [{"source_id": "src_1", "depth": 0}],
                    "success": True,
                }
            }
        )
        with _patch_wrapper(w):
            result = runner.invoke(
                app, ["subgraph", "src_1", "--acl", "alice@corp.com", "--acl", "bob@corp.com"], env=_WIDE
            )
        assert result.exit_code == 0, result.output
        kw = w.context.subgraph.call_args.kwargs
        assert kw["acl"] == ["alice@corp.com", "bob@corp.com"], kw

    def test_subgraph_json_is_the_payload(self):
        _auth()
        payload = {"seed_source_id": "src_1", "sources": [{"source_id": "src_1", "depth": 0}], "success": True}
        w = _wrapper(**{"context.subgraph": payload})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["--output", "json", "subgraph", "src_1"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == payload

    def test_subgraph_unknown_id_is_an_answer(self):
        _auth()
        w = _wrapper(**{"context.subgraph": {"seed_source_id": "nope", "sources": [], "success": True}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["subgraph", "nope"])
        assert result.exit_code == 0
        assert "no subgraph" in result.output.lower()

    def test_subgraph_reports_truncation(self):
        _auth()
        w = _wrapper(
            **{
                "context.subgraph": {
                    "sources": [{"source_id": "a", "depth": 0}, {"source_id": "b", "depth": 1}],
                    "is_truncated": True,
                    "max_depth_reached": 3,
                    "success": True,
                }
            }
        )
        with _patch_wrapper(w):
            result = runner.invoke(app, ["subgraph", "a"], env=_WIDE)
        assert result.exit_code == 0
        assert "clipped" in result.output

    def test_subgraph_clipped_single_member_is_not_isolated(self):
        """One member plus is_truncated is where the traversal stopped, not proof
        that the item is unconnected. Saying "stands alone" there is a wrong
        answer: --max-sources 1 would report every connected item as isolated."""
        _auth()
        w = _wrapper(
            **{
                "context.subgraph": {
                    "sources": [{"source_id": "a", "depth": 0}],
                    "is_truncated": True,
                    "max_depth_reached": 0,
                    "success": True,
                }
            }
        )
        with _patch_wrapper(w):
            result = runner.invoke(app, ["subgraph", "a", "--max-sources", "1"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "stands alone" not in result.output
        assert "clipped" in result.output
        assert "1 item connected" in result.output

    def test_subgraph_metadata_is_shown_not_parsed_as_markup(self):
        """Rich reads [square brackets] as style tags. A title like "[draft] Q3"
        would be styled away, so the reader would never see it."""
        _auth()
        w = _wrapper(
            **{
                "context.subgraph": {
                    "sources": [
                        {"source_id": "a", "title": "[draft] Q3 plan", "depth": 0},
                        {"source_id": "b", "title": "plain", "depth": 1},
                    ],
                    "is_truncated": False,
                    "max_depth_reached": 1,
                    "success": True,
                }
            }
        )
        with _patch_wrapper(w):
            result = runner.invoke(app, ["subgraph", "a"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "[draft]" in result.output

    def test_subgraph_validates_depth_before_the_network(self):
        _auth()
        w = _wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["subgraph", "a", "--depth", "0"])
        assert result.exit_code != 0
        assert "depth" in result.output
        w.context.subgraph.assert_not_called()

    def test_verify(self):
        _auth()
        w = _wrapper(
            **{
                "context.ingestion_status": {
                    "statuses": [
                        {"id": "f1", "indexing_status": "completed"},
                        {"id": "f2", "indexing_status": "failed", "error_code": "FILE_NOT_FOUND"},
                    ]
                }
            }
        )
        with _patch_wrapper(w):
            result = runner.invoke(app, ["verify", "f1", "f2"])
        assert result.exit_code == 0
        assert "indexed" in result.output
        assert "not found" in result.output


_ID_A = "7064a76da3f3708526b14e398c7d4be0"
_ID_B = "00000000000000000000000000000000"
_NARROW = {"COLUMNS": "80", "TERM": "dumb", "NO_COLOR": "1"}


class TestDeleteReportsTheRealCount:
    """OSS-108: count from the per-id results, not from the ids that were sent."""

    _PARTIAL = {
        "success": True,
        "deleted_count": 1,
        "results": [
            {"id": _ID_A, "deleted": True},
            {"id": _ID_B, "deleted": False, "error": "Source not found or deletion failed"},
        ],
    }

    def test_partial_delete_says_how_many_and_which_and_exits_1(self):
        _auth()
        with _patch_wrapper(_wrapper(**{"context.delete": self._PARTIAL})):
            result = runner.invoke(app, ["delete", _ID_A, _ID_B, "--kind", "knowledge", "--yes"], env=_WIDE)
        assert result.exit_code == 1
        assert "Deleted 1 of 2" in result.stdout
        assert "Deleted 2" not in result.output
        assert _ID_B in result.stderr and _ID_A not in result.stderr

    def test_partial_delete_json_keeps_the_api_answer_on_stdout(self):
        _auth()
        with _patch_wrapper(_wrapper(**{"context.delete": self._PARTIAL})):
            result = runner.invoke(app, ["-o", "json", "delete", _ID_A, _ID_B, "--kind", "knowledge", "--yes"])
        assert result.exit_code == 1
        assert json.loads(result.stdout) == self._PARTIAL

    def test_full_delete_counts_every_id(self):
        _auth()
        answer = {"success": True, "deleted_count": 2, "results": [{"id": i, "deleted": True} for i in (_ID_A, _ID_B)]}
        with _patch_wrapper(_wrapper(**{"context.delete": answer})):
            result = runner.invoke(app, ["delete", _ID_A, _ID_B, "--kind", "knowledge", "--yes"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "Deleted 2 knowledge source(s)" in result.stdout

    def test_a_short_count_without_results_is_still_partial(self):
        _auth()
        with _patch_wrapper(_wrapper(**{"context.delete": {"success": True, "deleted_count": 1}})):
            result = runner.invoke(app, ["delete", _ID_A, _ID_B, "--kind", "knowledge", "--yes"], env=_WIDE)
        assert result.exit_code == 1
        assert "Deleted 1 of 2" in result.stdout
        assert "did not say which" in result.stderr

    def test_an_answer_without_results_falls_back_to_deleted_count(self):
        _auth()
        with _patch_wrapper(_wrapper(**{"context.delete": {"success": True, "deleted_count": 1}})):
            result = runner.invoke(app, ["delete", _ID_A, "--kind", "knowledge", "--yes"], env=_WIDE)
        assert result.exit_code == 0
        assert "Deleted 1 knowledge source(s)" in result.stdout


class TestDeleteRequiresConfirmation:
    """An answer with no evidence of a deletion is not a success.

    The wrapper turns a null envelope into ``{}`` and passes an unparseable 2xx
    body through, so an empty or drifted answer is reachable. Counting the ids
    that were sent would report a deletion the API never confirmed.
    """

    def test_an_empty_answer_exits_1_and_claims_nothing(self):
        _auth()
        with _patch_wrapper(_wrapper(**{"context.delete": {}})):
            result = runner.invoke(app, ["delete", "k1", "--kind", "knowledge", "--yes"], env=_WIDE)
        assert result.exit_code == 1
        assert "Deleted" not in result.stdout
        assert "did not confirm" in result.stderr

    def test_success_without_a_count_confirms_without_inventing_one(self):
        _auth()
        with _patch_wrapper(_wrapper(**{"context.delete": {"success": True}})):
            result = runner.invoke(app, ["delete", "k1", "--kind", "knowledge", "--yes"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "did not report a count" in result.stdout
        assert "Deleted 1" not in result.stdout

    def test_a_message_alone_is_not_a_confirmation(self):
        _auth()
        with _patch_wrapper(_wrapper(**{"context.delete": {"message": "accepted"}})):
            result = runner.invoke(app, ["delete", "k1", "--kind", "knowledge", "--yes"], env=_WIDE)
        assert result.exit_code == 1
        assert "did not confirm" in result.stderr

    def test_a_non_dict_answer_is_not_a_confirmation(self):
        _auth()
        with _patch_wrapper(_wrapper(**{"context.delete": ["unexpected"]})):
            result = runner.invoke(app, ["delete", "k1", "--kind", "knowledge", "--yes"])
        assert result.exit_code == 1
        assert "did not confirm" in result.stderr

    @pytest.mark.parametrize("answer", [{}, {"message": "accepted"}])
    def test_json_mode_reports_an_unconfirmed_delete_on_stderr(self, answer):
        _auth()
        with _patch_wrapper(_wrapper(**{"context.delete": answer})):
            result = runner.invoke(app, ["-o", "json", "delete", "k1", "--kind", "knowledge", "--yes"])
        assert result.exit_code == 1
        assert result.stdout == ""
        payload = json.loads(result.stderr)
        assert payload["success"] is False and payload["error"]

    @pytest.mark.parametrize(
        "answer",
        [
            {"success": True, "deleted_count": True},
            {"success": True, "deleted_count": False},
            {"success": True, "deleted_count": -1},
            {"success": True, "deleted_count": 2},
            {"success": True, "deleted_count": "1"},
            {"success": True, "deleted_count": 1.0},
        ],
        ids=["true", "false", "negative", "out-of-range", "string", "float"],
    )
    def test_a_malformed_deleted_count_is_rejected(self, answer):
        # Python's bool is an int, so `deleted_count: true` would count as one
        # deletion and `false` as zero; a count over the ids sent is impossible.
        _auth()
        with _patch_wrapper(_wrapper(**{"context.delete": answer})):
            result = runner.invoke(app, ["delete", "k1", "--kind", "knowledge", "--yes"], env=_WIDE)
        assert result.exit_code == 1
        assert "did not confirm" in result.stderr
        assert "deleted_count" in result.stderr
        assert "Deleted" not in result.stdout

    def test_a_malformed_deleted_count_in_json_mode_keeps_stdout_empty(self):
        _auth()
        with _patch_wrapper(_wrapper(**{"context.delete": {"success": True, "deleted_count": True}})):
            result = runner.invoke(app, ["-o", "json", "delete", "k1", "--kind", "knowledge", "--yes"])
        assert result.exit_code == 1
        assert result.stdout == ""
        payload = json.loads(result.stderr)
        assert payload["success"] is False and "deleted_count" in payload["error"]


class TestDatabaseDeleteRequiresConfirmation:
    """A 2xx is not a deletion: the SDK can hand back an empty data payload.

    ``database delete`` (and the deprecated ``tenant delete`` that shares it)
    reports a deletion only on an explicit answer: the exact status
    ``deletion_scheduled`` for a scheduled cleanup, a known terminal status,
    or a bare ``success: true`` with no status. Anything else exits 1.
    """

    @pytest.mark.parametrize(
        "answer",
        [
            {},
            {"success": False},
            {"error": "database is locked"},
            {"message": "accepted"},
            {"status": "not_scheduled"},
            {"status": "unscheduled"},
            {"status": "pending"},
            {"success": True, "status": "pending"},
            {"success": True, "status": "pending", "message": "accepted"},
            {"success": True, "status": "not_scheduled"},
            {"status": "unknown"},
            {"status": "deletion_scheduled\n"},
            {"status": "Deletion_Scheduled"},
            ["unexpected"],
        ],
        ids=[
            "empty",
            "success-false",
            "error",
            "message-only",
            "not-scheduled",
            "unscheduled",
            "pending",
            "success-pending",
            "success-pending-message",
            "success-not-scheduled",
            "unknown-status",
            "status-trailing-newline",
            "status-wrong-case",
            "non-dict",
        ],
    )
    def test_an_answer_without_a_confirmation_exits_1(self, answer):
        _auth()
        with _patch_wrapper(_wrapper(**{"databases.delete": answer})):
            result = runner.invoke(app, ["database", "delete", "db1", "--yes"], env=_WIDE)
        assert result.exit_code == 1
        assert "did not confirm" in result.stderr
        assert "deleted" not in result.stdout.lower()
        assert "scheduled" not in result.stdout.lower()

    @pytest.mark.parametrize("status", ["not_scheduled", "unscheduled", "pending", "unknown"])
    def test_an_unconfirmed_status_is_surfaced_and_not_called_scheduled(self, status):
        _auth()
        with _patch_wrapper(_wrapper(**{"databases.delete": {"status": status}})):
            result = runner.invoke(app, ["database", "delete", "db1", "--yes"], env=_WIDE)
        assert result.exit_code == 1
        assert status in result.stderr
        assert "scheduled for deletion" not in result.stdout.lower()

    def test_the_recorded_scheduled_answer_is_reported_as_scheduled(self):
        _auth()
        # The recorded real shape (tests/e2e/sim/fixtures.json, databases.delete).
        # It has no `success` key; deletion is asynchronous.
        answer = {
            "database": "e2e-cli-recorded",
            "message": "Tenant deregistered. Background cleanup is in progress.",
            "status": "deletion_scheduled",
            "tenant_id": "e2e-cli-recorded",
        }
        with _patch_wrapper(_wrapper(**{"databases.delete": answer})):
            result = runner.invoke(app, ["database", "delete", "e2e-cli-recorded", "--yes"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "scheduled for deletion" in result.stdout
        assert "Cleanup runs in the background." in result.stdout
        assert "did not confirm" not in result.stderr

    def test_the_exact_scheduled_status_is_scheduled(self):
        _auth()
        answer = {"success": True, "status": "deletion_scheduled", "message": "Tenant deregistered."}
        with _patch_wrapper(_wrapper(**{"databases.delete": answer})):
            result = runner.invoke(app, ["database", "delete", "db1", "--yes"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "scheduled for deletion" in result.stdout
        assert "Tenant deregistered." in result.stdout
        assert "deleted" not in result.stdout.lower()

    def test_explicit_success_without_a_status_confirms_deletion(self):
        # A bare `success: true` (no status) is the maintainer's "success: true
        # means deleted" case.
        _auth()
        with _patch_wrapper(_wrapper(**{"databases.delete": {"success": True}})):
            result = runner.invoke(app, ["database", "delete", "db1", "--yes"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "Database db1 deleted." in result.stdout

    @pytest.mark.parametrize("status", ["deleted", "dropped", "done", "completed"])
    def test_a_done_status_is_reported_as_deleted(self, status):
        _auth()
        with _patch_wrapper(_wrapper(**{"databases.delete": {"status": status}})):
            result = runner.invoke(app, ["database", "delete", "db1", "--yes"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "Database db1 deleted." in result.stdout
        assert "did not confirm" not in result.stderr

    @pytest.mark.parametrize(
        "answer",
        [
            {"success": False},
            {"message": "accepted"},
            {"success": True, "status": "pending", "message": "accepted"},
            {"status": "not_scheduled"},
            {"status": "deletion_scheduled\n"},
            {"status": "Deletion_Scheduled"},
        ],
        ids=["success-false", "message-only", "success-pending", "not-scheduled", "trailing-newline", "wrong-case"],
    )
    def test_json_mode_keeps_an_unconfirmed_answer_off_stdout(self, answer):
        _auth()
        with _patch_wrapper(_wrapper(**{"databases.delete": answer})):
            result = runner.invoke(app, ["-o", "json", "database", "delete", "db1", "--yes"])
        assert result.exit_code == 1
        assert result.stdout == ""
        assert json.loads(result.stderr)["success"] is False

    def test_the_tenant_alias_shares_the_unconfirmed_check(self):
        _auth()
        with _patch_wrapper(_wrapper(**{"databases.delete": {"status": "not_scheduled"}})):
            result = runner.invoke(app, ["tenant", "delete", "t1", "--yes"], env=_WIDE)
        assert result.exit_code == 1
        assert "did not confirm" in result.stderr


class TestIdsAreNeverCut:
    """OSS-109: an id is copied into inspect/delete, so it must print whole at 80 columns."""

    def test_list_prints_the_whole_id_on_a_narrow_terminal(self):
        _auth()
        rows = [{"id": _ID_A, "title": "a very long title " * 6, "type": "document"}]
        with _patch_wrapper(_wrapper(**{"context.list": {"sources": rows, "total": 1}})):
            result = runner.invoke(app, ["list"], env=_NARROW)
        assert result.exit_code == 0
        assert any(_ID_A in line for line in _lines(result)), result.output
        assert max(len(line) for line in _lines(result)) <= 80

    def test_verify_prints_the_whole_id_on_a_narrow_terminal(self):
        _auth()
        answer = {"statuses": [{"id": _ID_A, "indexing_status": "completed"}]}
        with _patch_wrapper(_wrapper(**{"context.ingestion_status": answer})):
            result = runner.invoke(app, ["verify", _ID_A], env=_NARROW)
        assert result.exit_code == 0
        assert any(_ID_A in line for line in _lines(result)), result.output


class TestOutputFlagAnywhere:
    """OSS-110: -o/--output is accepted after the subcommand too."""

    @pytest.mark.parametrize(
        "args",
        [
            ["list", "-o", "json"],
            ["list", "--output", "json"],
            ["list", "--output=json"],
            ["list", "-ojson"],
            ["list", "--kind", "knowledge", "-o", "json"],
        ],
    )
    def test_output_after_the_subcommand(self, args):
        _auth()
        w = _wrapper(**{"context.list": {"sources": [{"id": "s1", "title": "T"}], "total": 1}})
        with _patch_wrapper(w):
            result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["sources"][0]["id"] == "s1"

    def test_output_after_a_nested_subcommand(self):
        _auth()
        w = _wrapper(**{"databases.readiness": {"infra": {"ready_for_ingestion": True}}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["database", "readiness", "t1", "-o", "json"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["infra"]["ready_for_ingestion"] is True

    @pytest.mark.parametrize(
        ("args", "expected"),
        [
            (["list", "-o", "json"], ["-o", "json", "list"]),
            (["-o", "json", "list"], ["-o", "json", "list"]),
            (["database", "readiness", "t1", "-o", "json"], ["-o", "json", "database", "readiness", "t1"]),
            # The value of another option is never taken, whatever it looks like.
            (["ingest", "--text", "-ojson", "--no-infer"], ["ingest", "--text", "-ojson", "--no-infer"]),
            (["ingest", "--text", "note", "--title", "-ojson"], ["ingest", "--text", "note", "--title", "-ojson"]),
            (["ingest", "--text", "--output=json"], ["ingest", "--text", "--output=json"]),
            (["ingest", "-t", "-o", "json"], ["ingest", "-t", "-o", "json"]),
            (["ingest", "--text=x", "-o", "json"], ["-o", "json", "ingest", "--text=x"]),
            # Nothing after "--" is touched.
            (["query", "--", "-o", "json"], ["query", "--", "-o", "json"]),
            (["list", "--output=human"], ["--output=human", "list"]),
        ],
    )
    def test_hoist_output_flag(self, args, expected):
        import typer

        from hydradb_cli.main import hoist_output_flag

        root = typer.main.get_command(app)
        assert hoist_output_flag(args, root, root.context_class(root)) == expected

    def test_a_text_that_looks_like_the_flag_is_stored_as_text(self):
        _auth()
        w = _wrapper(**{"context.ingest": {"success_count": 1, "failed_count": 0, "results": [{"id": "m1"}]}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "--text", "-ojson", "--no-infer"])
        assert result.exit_code == 0, result.output
        assert w.context.ingest.call_args.kwargs["text"] == "-ojson"
        assert w.context.ingest.call_args.kwargs["infer"] is False


class TestJsonErrorsGoToStderr:
    """OSS-110: in json mode, stdout carries only results."""

    def test_a_json_error_is_on_stderr_only(self):
        result = runner.invoke(app, ["-o", "json", "list"])  # no API key configured
        assert result.exit_code == 1
        assert result.stdout == ""
        assert json.loads(result.stderr)["success"] is False


class TestHelpShowsNoPythonTypes:
    """OSS-110: typer 0.27+ prints <bool>/<str> next to every flag; the pin keeps it out."""

    @pytest.mark.parametrize("args", [["--help"], ["ingest", "--help"], ["database", "readiness", "--help"]])
    def test_help(self, args):
        result = runner.invoke(app, args, env=_WIDE)
        assert result.exit_code == 0
        for label in ("<bool>", "<str>", "&lt;", "list[str]"):
            assert label not in result.output, result.output


class TestDatabase:
    def test_create(self):
        _auth()
        w = _wrapper(**{"databases.create": {"status": "accepted"}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["database", "create", "new-db"])
        assert result.exit_code == 0
        assert w.databases.create.call_args.kwargs["database"] == "new-db"

    def test_create_does_not_send_embeddings_fields(self):
        # is_embeddings_tenant provisions a raw-embeddings collection *instead of*
        # the knowledge and memory ones, leaving a database no other command can
        # use. Sending it at all is the bug, so assert the wire call stays clean.
        _auth()
        w = _wrapper(**{"databases.create": {"status": "accepted"}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["database", "create", "new-db"])
        assert result.exit_code == 0
        kwargs = w.databases.create.call_args.kwargs
        assert "is_embeddings_tenant" not in kwargs
        assert "embeddings_dimension" not in kwargs

    def test_create_rejects_removed_embeddings_flags(self):
        _auth()
        for flag in (["--embeddings"], ["--embeddings-dimension", "384"]):
            with _patch_wrapper(_wrapper()):
                result = runner.invoke(app, ["database", "create", "new-db", *flag])
            assert result.exit_code != 0, f"{flag} should no longer be accepted"

    def test_delete_requires_confirm(self):
        _auth()
        with _patch_wrapper(_wrapper()):
            result = runner.invoke(app, ["database", "delete", "db1"], input="n\n")
        assert result.exit_code != 0 or "Aborted" in result.output

    def test_list(self):
        _auth()
        w = _wrapper(**{"databases.list": {"databases": ["a", "b"]}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["database", "list"])
        assert result.exit_code == 0
        assert "Database ID" in result.output
        assert "a" in result.output and "b" in result.output

    def test_collections(self):
        _auth()
        w = _wrapper(**{"databases.collections": {"collections": ["c1", "c2"]}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["database", "collections", "t1"])
        assert result.exit_code == 0
        assert "c1" in result.output

    def test_collections_title_is_a_panel_title_like_its_siblings(self):
        """A Table title wraps to the *table's* width, mangling longer database names.

        The title belongs on the surrounding panel, the way `stats`/`readiness`/`monitor`
        render theirs, so it stays on one line whatever the database is called.
        """
        _auth()
        db = "cli-e2e-20260731"
        w = _wrapper(**{"databases.collections": {"collections": ["c1", "c2"]}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["database", "collections", db], env=_WIDE)
        assert result.exit_code == 0
        assert any(f"/// Collections: {db}" in line for line in _lines(result))

    def test_collections_title_prints_bracketed_database_literally(self):
        _auth()
        db = "notes[draft]"
        w = _wrapper(**{"databases.collections": {"collections": ["c1"]}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["database", "collections", db], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert any(f"/// Collections: {db}" in line for line in _lines(result))

    def test_readiness(self):
        _auth()
        w = _wrapper(**{"databases.readiness": {"infra": {"ready_for_ingestion": True}}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["database", "readiness", "t1"])
        assert result.exit_code == 0
        assert "ready" in result.output.lower()

    def test_readiness_not_ready_exits_3(self):
        _auth()
        w = _wrapper(**{"databases.readiness": {"infra": {"ready_for_ingestion": False}}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "database", "readiness", "t1"])
        assert result.exit_code == 3
        assert json.loads(result.stdout)["infra"]["ready_for_ingestion"] is False
        assert "--wait" in result.stderr

    def test_readiness_wait_polls_until_ready(self, monkeypatch):
        _auth()
        monkeypatch.setattr("hydradb_cli.commands._impl.time.sleep", lambda s: None)
        w = MagicMock()
        w.databases.readiness.side_effect = [
            {"infra": {"ready_for_ingestion": False}},
            {"infra": {"ready_for_ingestion": False}},
            {"infra": {"ready_for_ingestion": True}},
        ]
        with _patch_wrapper(w):
            result = runner.invoke(app, ["database", "readiness", "t1", "--wait"])
        assert result.exit_code == 0, result.output
        assert w.databases.readiness.call_count == 3

    def test_readiness_wait_gives_up_after_the_timeout(self, monkeypatch):
        _auth()
        clock = iter(range(0, 10_000, 5))
        monkeypatch.setattr("hydradb_cli.commands._impl.time.monotonic", lambda: next(clock))
        monkeypatch.setattr("hydradb_cli.commands._impl.time.sleep", lambda s: None)
        w = _wrapper(**{"databases.readiness": {"infra": {"ready_for_ingestion": False}}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["database", "readiness", "t1", "--wait", "--timeout", "20"])
        assert result.exit_code == 3
        assert "within the 20s --timeout" in result.stderr
        assert 2 <= w.databases.readiness.call_count <= 6

    @pytest.mark.parametrize("timeout", ["0", "-5", "nan", "inf"])
    def test_readiness_refuses_a_bad_timeout(self, timeout):
        _auth()
        w = _wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["database", "readiness", "t1", "--wait", "--timeout", timeout])
        assert result.exit_code == 1
        w.databases.readiness.assert_not_called()

    def _fake_clock(self, monkeypatch, ready_at=None):
        now = [0.0]
        starts = []
        monkeypatch.setattr("hydradb_cli.commands._impl.time.monotonic", lambda: now[0])

        def sleep(seconds):
            assert seconds >= 0
            now[0] += seconds

        monkeypatch.setattr("hydradb_cli.commands._impl.time.sleep", sleep)
        w = MagicMock()

        def readiness(**_kw):
            starts.append(now[0])
            now[0] += 0.5  # each request takes half a second
            return {"infra": {"ready_for_ingestion": ready_at is not None and starts[-1] >= ready_at}}

        w.databases.readiness.side_effect = readiness
        return w, starts

    def test_readiness_starts_no_request_after_the_budget(self, monkeypatch):
        _auth()
        w, starts = self._fake_clock(monkeypatch)
        with _patch_wrapper(w):
            result = runner.invoke(app, ["database", "readiness", "t1", "--wait", "--timeout", "12"])
        assert result.exit_code == 3
        assert starts and all(t < 12 for t in starts), starts
        # Polls every 5 s, then once more before the deadline instead of sleeping it away.
        assert starts[-1] > 10, starts

    def test_readiness_starts_no_request_when_a_sleep_overruns_the_deadline(self, monkeypatch):
        _auth()
        w, starts = self._fake_clock(monkeypatch)

        def late_sleep(seconds):
            # The process is descheduled: every sleep ends 10 s late.
            import hydradb_cli.commands._impl as impl

            impl_now = impl.time.monotonic()
            monkeypatch.setattr("hydradb_cli.commands._impl.time.monotonic", lambda: impl_now + seconds + 10)

        monkeypatch.setattr("hydradb_cli.commands._impl.time.sleep", late_sleep)
        with _patch_wrapper(w):
            result = runner.invoke(app, ["database", "readiness", "t1", "--wait", "--timeout", "3"])
        assert result.exit_code == 3
        assert len(starts) == 1, starts

    def test_readiness_sees_a_database_that_gets_ready_late_in_the_budget(self, monkeypatch):
        _auth()
        w, starts = self._fake_clock(monkeypatch, ready_at=2.0)
        with _patch_wrapper(w):
            result = runner.invoke(app, ["database", "readiness", "t1", "--wait", "--timeout", "5"])
        assert result.exit_code == 0, (result.output, starts)
        assert all(t < 5 for t in starts), starts

    def test_monitor_merges_stats_and_readiness(self):
        _auth()
        w = MagicMock()
        w.databases.stats.return_value = {"knowledge_collection": {"row_count": 5}}
        w.databases.readiness.return_value = {"infra": {"ready_for_ingestion": True}}
        with _patch_wrapper(w):
            result = runner.invoke(app, ["database", "monitor", "t1"])
        assert result.exit_code == 0
        assert w.databases.stats.called
        assert w.databases.readiness.called


class TestNoApiKeyChoice:
    """No API key: print hosted first, then local dev mode, with exact commands."""

    HOSTED = "1. Hosted HydraDB (recommended):"
    CLAIMABLE = "No account: npx -y @hydradb/setup@latest init -y --agent generic --claimable --email <address>"
    THREE_DAYS = "Use the person's own email: only they can claim the database. Unclaimed, it is deleted after 3 days."
    KEY_URL = "With an account: get an API key at https://dashboard.hydradb.com/keys"
    LOGIN = (
        "Then run: hydradb login --api-key <key> --database <database>"
        " (no account: copy both from the env file that setup wrote)"
    )
    PROMPT = "In a terminal, leave out --api-key to type the key at a hidden prompt."
    LOCAL = "2. Local dev mode (free, no account):"
    SELFGRAPH = 'pip install "selfgraph[mcp,kuzu]" && selfgraph install'

    def _assert_choice(self, text: str) -> None:
        lines = [line.strip() for line in _ANSI_RE.sub("", text).splitlines()]
        order = [
            self.HOSTED,
            self.CLAIMABLE,
            self.THREE_DAYS,
            self.KEY_URL,
            self.LOGIN,
            self.PROMPT,
            self.LOCAL,
            self.SELFGRAPH,
        ]
        for want in order:
            assert want in lines, f"missing line {want!r} in:\n{text}"
        assert [lines.index(want) for want in order] == sorted(lines.index(want) for want in order)

    def test_a_command_without_a_key_prints_both_options(self):
        result = runner.invoke(app, ["database", "list"], env=_WIDE)
        assert result.exit_code == 1
        assert "No API key configured" in result.stderr
        self._assert_choice(result.stderr)

    def test_json_error_carries_both_options(self):
        result = runner.invoke(app, ["-o", "json", "database", "list"])
        assert result.exit_code == 1
        self._assert_choice(json.loads(result.stderr)["error"])

    @pytest.mark.parametrize("argv", [["query", "hello"], ["list"], ["ingest", "--text", "hi"], ["verify", "abc"]])
    def test_a_scoped_command_on_a_fresh_install_prints_both_options(self, argv):
        human = runner.invoke(app, argv, env=_WIDE)
        machine = runner.invoke(app, ["-o", "json", *argv])
        assert human.exit_code == 1 and machine.exit_code == 1
        self._assert_choice(human.stderr)
        self._assert_choice(json.loads(machine.stderr)["error"])

    def test_a_key_without_a_database_still_reports_the_database(self):
        save_config(api_key="test-key-abcdef1234567890")
        result = runner.invoke(app, ["list"], env=_WIDE)
        assert result.exit_code == 1
        assert "No database specified" in result.stderr
        assert self.HOSTED not in result.stderr

    def test_doctor_without_a_key_prints_both_options_and_exits_zero(self):
        human = runner.invoke(app, ["doctor"], env=_WIDE)
        machine = runner.invoke(app, ["-o", "json", "doctor"])
        assert human.exit_code == 0 and machine.exit_code == 0
        self._assert_choice(human.stdout)
        self._assert_choice(json.loads(machine.stdout)["next_steps"])

    def test_doctor_with_a_key_does_not_print_the_choice(self):
        _auth()
        with _patch_wrapper(_wrapper(**{"databases.readiness": {}})):
            human = runner.invoke(app, ["doctor"], env=_WIDE)
            machine = runner.invoke(app, ["-o", "json", "doctor"])
        assert self.HOSTED not in human.output
        assert "next_steps" not in json.loads(machine.stdout)

    def test_the_message_names_no_later_migration_command(self):
        text = hydradb_cli.utils.common.no_api_key_message()
        assert "A later release" not in text


class TestDoctor:
    def test_doctor_no_config(self):
        result = runner.invoke(app, ["doctor"])
        assert result.exit_code == 0
        assert "Not configured" in result.output

    def test_doctor_reachable(self):
        _auth()
        w = _wrapper(**{"databases.readiness": {"infra": {"ready_for_ingestion": True}}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["doctor"])
        assert result.exit_code == 0
        assert "yes" in result.output.lower()

    def test_doctor_unreachable_exits_nonzero(self):
        """OSS-203: a failed reachability check must not exit 0."""
        _auth()
        w = _wrapper()
        w.databases.readiness.side_effect = RuntimeError("HTTP 404: database t1 does not exist")
        with _patch_wrapper(w):
            human = runner.invoke(app, ["doctor"])
            machine = runner.invoke(app, ["--output", "json", "doctor"])
        assert human.exit_code == 1
        assert "does not exist" in human.stdout
        assert "Health check failed" in human.stderr
        assert machine.exit_code == 1
        assert json.loads(machine.stdout)["reachable"] is False
        error = json.loads(machine.stderr)
        assert error["success"] is False and "does not exist" in error["error"]

    def test_doctor_invalid_timeout_shows_the_config_error_once(self, monkeypatch):
        """A bad HYDRADB_TIMEOUT_SECONDS exits with that error alone, in both output modes.

        Building the wrapper validates the timeout through ``print_error``,
        which prints the config error and raises its exit. Doctor must let
        that exit propagate: catching it as a failed reachability check would
        print a second, bogus health-check error (and, in json mode, a result
        on stdout claiming the API was checked and found unreachable).
        """
        _auth()
        monkeypatch.setenv("HYDRADB_TIMEOUT_SECONDS", "0")
        human = runner.invoke(app, ["doctor"], env=_WIDE)
        machine = runner.invoke(app, ["-o", "json", "doctor"])
        assert human.exit_code == 1
        assert human.stderr.count("HYDRADB_TIMEOUT_SECONDS must be a positive number of seconds") == 1
        assert "Health check failed" not in human.stderr
        assert "Health check failed" not in human.stdout
        assert "command_error" not in human.output
        assert "Reachable" not in human.output
        assert machine.exit_code == 1
        assert machine.stdout.strip() == ""
        assert machine.stderr.count("HYDRADB_TIMEOUT_SECONDS must be a positive number of seconds") == 1
        assert "Health check failed" not in machine.stderr
        error = json.loads(machine.stderr)
        assert error["success"] is False
        assert "HYDRADB_TIMEOUT_SECONDS must be a positive number of seconds, got '0'" in error["error"]

    # OSS-189: doctor names where the database comes from, like it does for the key.
    def test_doctor_names_env_var_that_sets_database(self, monkeypatch):
        save_config(api_key="k-abcdef1234567890", database="sg-financialsdb")
        monkeypatch.setenv("HYDRADB_DATABASE", "sg-db")
        with _patch_wrapper(_wrapper(**{"databases.readiness": {}})):
            result = runner.invoke(app, ["doctor"], env=_WIDE)
        assert result.exit_code == 0
        assert "sg-db (env: HYDRADB_DATABASE)" in _flat(result.output)

    def test_doctor_names_deprecated_alias(self, monkeypatch):
        save_config(api_key="k-abcdef1234567890", database="sg-financialsdb")
        monkeypatch.setenv("HYDRA_DB_TENANT_ID", "sg-db")
        with _patch_wrapper(_wrapper(**{"databases.readiness": {}})):
            result = runner.invoke(app, ["doctor"], env=_WIDE)
        assert result.exit_code == 0
        assert "sg-db (env: HYDRA_DB_TENANT_ID)" in _flat(result.stdout)

    def test_doctor_shows_file_source(self):
        save_config(api_key="k-abcdef1234567890", database="sg-financialsdb")
        with _patch_wrapper(_wrapper(**{"databases.readiness": {}})):
            result = runner.invoke(app, ["doctor"], env=_WIDE)
        assert result.exit_code == 0
        assert "sg-financialsdb (file)" in _flat(result.output)

    def test_doctor_shows_markup_like_database_as_text(self, monkeypatch):
        """An env value is free text; Rich must not parse it (it raised MarkupError)."""
        save_config(api_key="k-abcdef1234567890")
        monkeypatch.setenv("HYDRADB_DATABASE", "x[/red]")
        with _patch_wrapper(_wrapper(**{"databases.readiness": {}})):
            result = runner.invoke(app, ["doctor"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "x[/red] (env: HYDRADB_DATABASE)" in _flat(result.output)

    def test_doctor_json_has_database_source(self, monkeypatch):
        save_config(api_key="k-abcdef1234567890", database="sg-financialsdb")
        monkeypatch.setenv("HYDRADB_DATABASE", "sg-db")
        with _patch_wrapper(_wrapper(**{"databases.readiness": {}})):
            result = runner.invoke(app, ["--output", "json", "doctor"])
        assert result.exit_code == 0
        data = json.loads(result.stdout)
        assert data["tenant_id"] == "sg-db"
        assert data["database_source"] == "env: HYDRADB_DATABASE"
        assert data["tenant_id_source"] == "env"


class TestDeprecatedAliases:
    """Every legacy command still works and warns once, naming its replacement."""

    def test_recall_full(self):
        _auth()
        w = _wrapper(**{"context.query": {"chunks": []}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["recall", "full", "pricing"])
        assert result.exit_code == 0
        assert "deprecated" in result.stderr
        assert w.context.query.call_args.kwargs["kind"] == "knowledge"

    def test_recall_preferences(self):
        _auth()
        w = _wrapper(**{"context.query": {"chunks": []}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["recall", "preferences", "prefs"])
        assert result.exit_code == 0
        assert w.context.query.call_args.kwargs["kind"] == "memory"

    def test_recall_keyword(self):
        _auth()
        w = _wrapper(**{"context.query": {"chunks": []}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["recall", "keyword", "a AND b", "--operator", "and"])
        assert result.exit_code == 0
        assert w.context.query.call_args.kwargs["operator"] == "and"

    def test_tenant_create(self):
        _auth()
        w = _wrapper(**{"databases.create": {"status": "accepted"}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["tenant", "create", "new-t"])
        assert result.exit_code == 0
        assert "deprecated" in result.stderr
        assert w.databases.create.called

    def test_tenant_monitor(self):
        _auth()
        w = MagicMock()
        w.databases.stats.return_value = {"knowledge_collection": {"row_count": 1}}
        w.databases.readiness.return_value = {"infra": {"ready_for_ingestion": True}}
        with _patch_wrapper(w):
            result = runner.invoke(app, ["tenant", "monitor"])
        assert result.exit_code == 0

    def test_tenant_list_sub_tenants(self):
        _auth()
        w = _wrapper(**{"databases.collections": {"collections": ["c1"]}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["tenant", "list-sub-tenants"])
        assert result.exit_code == 0
        assert w.databases.collections.called

    def test_tenant_delete_with_yes(self):
        _auth()
        w = _wrapper(**{"databases.delete": {"status": "deleted"}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["tenant", "delete", "t1", "--yes"])
        assert result.exit_code == 0

    def test_memories_add(self):
        _auth()
        w = _wrapper(**{"context.ingest": {"success_count": 1, "failed_count": 0, "results": [{"id": "m1"}]}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["memories", "add", "--text", "dark mode"])
        assert result.exit_code == 0
        assert "deprecated" in result.stderr
        assert w.context.ingest.call_args.kwargs["kind"] == "memory"

    def test_memories_list(self):
        _auth()
        w = _wrapper(**{"context.list": {"sources": [{"id": "m1", "content": "likes dark mode"}]}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["memories", "list"])
        assert result.exit_code == 0
        assert "m1" in result.output

    def test_memories_delete(self):
        _auth()
        w = _wrapper(**{"context.delete": {"success": True, "user_memory_deleted": 1}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["memories", "delete", "m1", "--yes"])
        assert result.exit_code == 0
        assert w.context.delete.call_args.kwargs["kind"] == "memory"

    def test_knowledge_upload_text(self):
        _auth()
        w = _wrapper(**{"context.ingest": {"results": [{"id": "k1"}]}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["knowledge", "upload-text", "--text", "notes"])
        assert result.exit_code == 0
        assert "deprecated" in result.stderr
        assert w.context.ingest.call_args.kwargs["kind"] == "knowledge"

    def test_knowledge_verify(self):
        _auth()
        w = _wrapper(**{"context.ingestion_status": {"statuses": [{"id": "f1", "indexing_status": "completed"}]}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["knowledge", "verify", "f1"])
        assert result.exit_code == 0
        assert "indexed" in result.output

    def test_knowledge_delete(self):
        _auth()
        w = _wrapper(**{"context.delete": {"success": True, "deleted_count": 2}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["knowledge", "delete", "d1", "d2", "--yes"])
        assert result.exit_code == 0
        assert w.context.delete.call_args.kwargs["kind"] == "knowledge"

    def test_fetch_content(self):
        _auth()
        w = _wrapper(**{"context.inspect": {"content": "text here"}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["fetch", "content", "src_1"])
        assert result.exit_code == 0
        assert "text here" in result.output

    def test_fetch_sources(self):
        _auth()
        w = _wrapper(**{"context.list": {"sources": [{"id": "s1", "title": "Report", "type": "pdf"}], "total": 1}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["fetch", "sources"])
        assert result.exit_code == 0
        assert "Report" in result.output

    def test_fetch_sources_legacy_kind_memories(self):
        _auth()
        # The deprecated `--kind memories` must still work (maps to canonical `memory`).
        w = _wrapper(**{"context.list": {"sources": [{"id": "m1", "content": "hi"}]}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["fetch", "sources", "--kind", "memories"])
        assert result.exit_code == 0
        assert w.context.list.call_args.kwargs["kind"] == "memory"

    def test_fetch_relations(self):
        _auth()
        w = _wrapper(**{"context.relations": {"relations": []}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["fetch", "relations", "src_1"])
        assert result.exit_code == 0
        assert w.context.relations.called


class TestNoAuth:
    def test_query_no_scope_fails(self):
        result = runner.invoke(app, ["query", "test"])
        assert result.exit_code != 0

    def test_ingest_no_scope_fails(self):
        result = runner.invoke(app, ["ingest", "--text", "test"])
        assert result.exit_code != 0


class TestAuthAndConfig:
    def test_login_saves_config(self):
        w = _wrapper(**{"databases.readiness": {"infra": {"ready_for_ingestion": True}}})
        with patch("hydradb_cli.commands.auth.build_wrapper", return_value=w):
            result = runner.invoke(app, ["login", "--api-key", "test-key-abcdef1234567890", "--tenant-id", "t1"])
        assert result.exit_code == 0
        assert "Logged in" in result.output
        result2 = runner.invoke(app, ["whoami"])
        assert "test-key" in result2.output
        assert "t1" in result2.output

    def test_login_json(self):
        w = _wrapper(**{"databases.readiness": {}})
        with patch("hydradb_cli.commands.auth.build_wrapper", return_value=w):
            result = runner.invoke(app, ["--output", "json", "login", "--api-key", "k-abc", "--tenant-id", "t1"])
        assert result.exit_code == 0
        # `--tenant-id` warns on stderr; stdout must stay pure JSON.
        assert json.loads(result.stdout)["success"] is True

    def test_login_invalid_key_warns(self):
        from hydradb_cli.hydra import HydraDBClientError

        w = MagicMock()
        w.databases.readiness.side_effect = HydraDBClientError(403, "Forbidden")
        with patch("hydradb_cli.commands.auth.build_wrapper", return_value=w):
            result = runner.invoke(app, ["login", "--api-key", "bad-key", "--tenant-id", "t1"])
        assert result.exit_code == 0
        assert "rejected" in result.output

    def test_login_empty_key_fails(self):
        result = runner.invoke(app, ["login", "--api-key", ""])
        assert result.exit_code != 0

    # OSS-189: login must say when an env var overrides the database it saved.
    def _login(self, *args):
        w = _wrapper(**{"databases.readiness": {"infra": {"ready_for_ingestion": True}}})
        with patch("hydradb_cli.commands.auth.build_wrapper", return_value=w):
            return runner.invoke(
                app, [*args, "login", "--api-key", "k-abcdef1234567890", "--database", "sg-fin"], env=_WIDE
            )

    def test_login_warns_when_env_database_overrides(self, monkeypatch):
        monkeypatch.setenv("HYDRADB_DATABASE", "sg-db")
        result = self._login()
        assert result.exit_code == 0
        out = _flat(result.output)
        assert "HYDRADB_DATABASE=sg-db" in out
        assert "unset HYDRADB_DATABASE" in out
        # The saved value is still the one the user asked for.
        assert json.loads(hydradb_cli.config.CONFIG_FILE.read_text())["database"] == "sg-fin"

    def test_login_warns_for_deprecated_alias(self, monkeypatch):
        monkeypatch.setenv("HYDRA_DB_TENANT_ID", "sg-db")
        result = self._login()
        assert result.exit_code == 0
        assert "HYDRA_DB_TENANT_ID=sg-db" in _flat(result.stdout)

    def test_login_warning_names_every_variable_to_unset(self, monkeypatch):
        """Unsetting only HYDRADB_DATABASE would let HYDRA_DB_TENANT_ID win next."""
        monkeypatch.setenv("HYDRADB_DATABASE", "prod")
        monkeypatch.setenv("HYDRA_DB_TENANT_ID", "prod")
        result = self._login("--output", "json")
        assert result.exit_code == 0
        warning = json.loads(result.stdout)["database_warning"]
        assert "HYDRADB_DATABASE=prod" in warning
        assert "unset HYDRADB_DATABASE and HYDRA_DB_TENANT_ID" in warning

    def test_login_warning_skips_alias_that_already_matches(self, monkeypatch):
        monkeypatch.setenv("HYDRADB_DATABASE", "prod")
        monkeypatch.setenv("HYDRA_DB_TENANT_ID", "sg-fin")
        result = self._login("--output", "json")
        assert result.exit_code == 0
        warning = json.loads(result.stdout)["database_warning"]
        assert "unset HYDRADB_DATABASE or pass --database" in warning
        assert "HYDRA_DB_TENANT_ID" not in warning

    def test_login_no_warning_when_winning_env_matches(self, monkeypatch):
        """The alias differs, but the canonical name wins and matches: nothing to warn."""
        monkeypatch.setenv("HYDRADB_DATABASE", "sg-fin")
        monkeypatch.setenv("HYDRA_DB_TENANT_ID", "prod")
        result = self._login("--output", "json")
        assert result.exit_code == 0
        assert "database_warning" not in json.loads(result.stdout)

    def test_login_shows_markup_like_values_as_text(self, monkeypatch):
        monkeypatch.setenv("HYDRADB_DATABASE", "y[/red]")
        result = self._login()
        assert result.exit_code == 0, result.output
        assert "HYDRADB_DATABASE=y[/red]" in _flat(result.output)

    def test_login_validation_warning_shows_markup_like_name_as_text(self):
        from hydradb_cli.hydra import HydraDBClientError

        w = MagicMock()
        w.databases.readiness.side_effect = HydraDBClientError(404, "Not found")
        with patch("hydradb_cli.commands.auth.build_wrapper", return_value=w):
            result = runner.invoke(
                app, ["login", "--api-key", "k-abcdef1234567890", "--database", "x[/red]"], env=_WIDE
            )
        assert result.exit_code == 0, result.output
        assert "Could not validate against database 'x[/red]' (HTTP 404)" in _flat(result.output)

    def test_login_json_carries_override_warning(self, monkeypatch):
        monkeypatch.setenv("HYDRADB_DATABASE", "sg-db")
        result = self._login("--output", "json")
        assert result.exit_code == 0
        data = json.loads(result.stdout)
        assert data["database"] == "sg-fin"
        assert "HYDRADB_DATABASE=sg-db" in data["database_warning"]
        assert "warning" not in data  # the validation warning slot stays separate

    def test_login_no_warning_when_env_matches(self, monkeypatch):
        monkeypatch.setenv("HYDRADB_DATABASE", "sg-fin")
        result = self._login("--output", "json")
        assert result.exit_code == 0
        assert "database_warning" not in json.loads(result.stdout)

    def test_login_no_warning_when_env_is_empty(self, monkeypatch):
        monkeypatch.setenv("HYDRADB_DATABASE", "")
        result = self._login("--output", "json")
        assert result.exit_code == 0
        assert "database_warning" not in json.loads(result.stdout)

    def test_login_no_warning_without_env(self):
        result = self._login()
        assert result.exit_code == 0
        assert "overrides" not in _flat(result.output)

    def test_logout(self):
        _auth()
        result = runner.invoke(app, ["logout"])
        assert result.exit_code == 0
        assert "Logged out" in result.output

    def test_config_set_and_show(self):
        result = runner.invoke(app, ["config", "set", "tenant_id", "my-t"])
        assert result.exit_code == 0
        result2 = runner.invoke(app, ["config", "show"])
        assert "my-t" in result2.output

    def test_config_set_canonical_database_key(self):
        result = runner.invoke(app, ["config", "set", "database", "canon-db"])
        assert result.exit_code == 0
        result2 = runner.invoke(app, ["config", "show"])
        assert "canon-db" in result2.output

    def test_config_set_invalid_key(self):
        result = runner.invoke(app, ["config", "set", "bogus", "v"])
        assert result.exit_code != 0

    def test_config_set_tenant_id_switches_scope_after_database_was_set(self):
        """Switching scope with the deprecated key must actually switch it.

        `config set` reports success either way, so a write that does not take
        effect leaves later commands — including `delete` — pointed at the
        previous database.
        """
        assert runner.invoke(app, ["config", "set", "database", "prod"]).exit_code == 0
        assert runner.invoke(app, ["config", "set", "tenant_id", "staging"]).exit_code == 0
        assert hydradb_cli.config.get_database() == "staging"
        assert "staging" in runner.invoke(app, ["config", "show"]).output

    def test_config_set_sub_tenant_id_switches_scope_after_collection_was_set(self):
        assert runner.invoke(app, ["config", "set", "collection", "col-a"]).exit_code == 0
        assert runner.invoke(app, ["config", "set", "sub_tenant_id", "col-b"]).exit_code == 0
        assert hydradb_cli.config.get_collection() == "col-b"
        assert "col-b" in runner.invoke(app, ["config", "show"]).output

    @pytest.mark.parametrize("value", ["", "   "], ids=["empty", "spaces"])
    @pytest.mark.parametrize(
        ("key", "scope"),
        [
            ("database", "Database"),
            ("tenant_id", "Database"),
            ("collection", "Collection"),
            ("sub_tenant_id", "Collection"),
        ],
    )
    def test_config_set_refuses_a_blank_scope_and_keeps_the_saved_one(self, key, scope, value):
        """`config set database "$DB"` with an unset variable must not erase the saved database."""
        save_config(database="prod", collection="docs")
        result = runner.invoke(app, ["config", "set", key, value], env=_WIDE)
        assert result.exit_code == 1
        assert f"{scope} cannot be empty" in _flat(result.output)
        assert hydradb_cli.config.get_database() == "prod"
        assert hydradb_cli.config.get_collection() == "docs"

    @pytest.mark.parametrize(
        "key",
        [
            "sk-abc12345",  # short: 11 chars, fully hidden by mask_api_key
            "sk-medium-key-12345",  # medium: 19 chars, 8 of 19 revealed
        ],
        ids=["short", "medium"],
    )
    def test_config_set_api_key_echoes_no_more_than_the_shared_mask(self, key):
        """`config set api_key` must mask with mask_api_key, not a command-local rule.

        Its own len>12 mask revealed 12 of a 13-char key, so short and medium
        keys came back in the terminal almost whole — more than `config show`
        shows for the same value.
        """
        result = runner.invoke(app, ["config", "set", "api_key", key], env=_WIDE)
        assert result.exit_code == 0, result.output
        out = _flat(result.output)
        assert mask_api_key(key) in out
        assert key not in out
        # Masking is display-only: the unmasked key is what gets saved.
        assert hydradb_cli.config.get_api_key() == key

    def test_config_set_api_key_long_key_shows_prefix_and_suffix(self):
        """A >=24-char key keeps its first 8 and last 4 characters visible."""
        key = "sk-live-abcdef1234567890abcd"
        result = runner.invoke(app, ["config", "set", "api_key", key], env=_WIDE)
        assert result.exit_code == 0, result.output
        out = _flat(result.output)
        assert "sk-live-...abcd" in out
        assert key not in out

    def test_login_database_overrides_stale_deprecated_key(self):
        """A config carrying only the old `tenant_id` must be re-scoped by login."""
        save_config(api_key="k", tenant_id="prod")
        w = _wrapper(**{"databases.readiness": {"infra": {"ready_for_ingestion": True}}})
        with patch("hydradb_cli.commands.auth.build_wrapper", return_value=w):
            result = runner.invoke(app, ["login", "--api-key", "k", "--database", "staging"])
        assert result.exit_code == 0
        assert hydradb_cli.config.get_database() == "staging"

    def test_config_show_json(self):
        result = runner.invoke(app, ["--output", "json", "config", "show"])
        assert result.exit_code == 0
        assert "base_url" in json.loads(result.output)

    def test_config_show_labels_are_canonical(self):
        """`config show` labels the scope rows with the canonical vocabulary (CONTRACT §1).

        Users set `database`/`collection`; showing them back as `tenant_id`/`sub_tenant_id`
        gives no hint the two are the same thing.
        """
        assert runner.invoke(app, ["config", "set", "database", "canon-db"]).exit_code == 0
        assert runner.invoke(app, ["config", "set", "collection", "canon-coll"]).exit_code == 0
        result = runner.invoke(app, ["config", "show"])
        assert result.exit_code == 0
        labels = _kv_labels(result)
        assert "database" in labels and "collection" in labels
        assert "tenant_id" not in labels and "sub_tenant_id" not in labels
        assert "canon-db" in result.output and "canon-coll" in result.output

    def test_config_show_reads_legacy_file_keys(self):
        """Config files still holding the old keys keep working, under the new labels."""
        save_config(tenant_id="legacy-db", sub_tenant_id="legacy-coll")
        result = runner.invoke(app, ["config", "show"])
        assert result.exit_code == 0
        labels = _kv_labels(result)
        assert "database" in labels and "collection" in labels
        assert "legacy-db" in result.output and "legacy-coll" in result.output

    def test_config_show_json_keys_unchanged(self):
        """`--output json` is a documented jq contract — only the human labels moved."""
        assert runner.invoke(app, ["config", "set", "database", "canon-db"]).exit_code == 0
        result = runner.invoke(app, ["--output", "json", "config", "show"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["tenant_id"] == "canon-db"
        assert "sub_tenant_id" in data


class TestBaseUrlValidationAtTheCli:
    """Every way of setting a base URL refuses one that would leak the API key.

    The key is sent to this host in an Authorization header, so a plain http://
    URL hands it to the network. The flag and the config-file key are separate
    entry points, and a value that slips in through either one is used by every
    later command.
    """

    def test_config_set_refuses_plain_http_and_writes_nothing(self):
        result = runner.invoke(app, ["config", "set", "base_url", "http://api.example.com"], env=_WIDE)
        assert result.exit_code == 1
        err = _flat(result.stderr)
        # The error names the source the user just typed and the way out.
        assert "config set base_url" in err
        assert "HYDRADB_ALLOW_INSECURE_HTTP=1" in err
        assert not hydradb_cli.config.CONFIG_FILE.exists()

    def test_config_set_accepts_https_and_strips_the_slash(self):
        result = runner.invoke(app, ["config", "set", "base_url", "https://api.example.com/"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert hydradb_cli.config.get_base_url() == "https://api.example.com"

    def test_config_set_accepts_loopback_http(self):
        result = runner.invoke(app, ["config", "set", "base_url", "http://127.0.0.1:8080"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert hydradb_cli.config.get_base_url() == "http://127.0.0.1:8080"

    def test_login_base_url_is_refused_before_anything_is_sent(self):
        """The credentials check would itself carry the key to that URL, so refuse first."""
        with patch("hydradb_cli.commands.auth.build_wrapper") as build:
            result = runner.invoke(
                app,
                [
                    "login",
                    "--api-key",
                    "k-abcdef1234567890",
                    "--database",
                    "t1",
                    "--base-url",
                    "http://api.example.com",
                ],
                env=_WIDE,
            )
        assert result.exit_code == 1
        assert "--base-url" in _flat(result.stderr)
        build.assert_not_called()
        assert not hydradb_cli.config.CONFIG_FILE.exists()

    def test_login_base_url_accepts_https(self):
        w = _wrapper(**{"databases.readiness": {"infra": {"ready_for_ingestion": True}}})
        with patch("hydradb_cli.commands.auth.build_wrapper", return_value=w):
            result = runner.invoke(
                app,
                [
                    "login",
                    "--api-key",
                    "k-abcdef1234567890",
                    "--database",
                    "t1",
                    "--base-url",
                    "https://api.example.com/",
                ],
                env=_WIDE,
            )
        assert result.exit_code == 0, result.output
        assert hydradb_cli.config.get_base_url() == "https://api.example.com"

    def test_env_var_is_validated_and_names_itself(self):
        """The env var is set outside the CLI, so every command has to check it."""
        _auth()
        result = runner.invoke(app, ["config", "show"], env={**_WIDE, "HYDRADB_BASE_URL": "http://api.example.com"})
        assert result.exit_code == 1
        assert "HYDRADB_BASE_URL" in _flat(result.stderr)

    def test_a_hand_edited_config_file_is_validated(self):
        """A file written by hand (or by an older CLI) still has to pass."""
        _auth()
        hydradb_cli.config.CONFIG_FILE.write_text(
            json.dumps({"api_key": "k-abcdef1234567890", "base_url": "http://api.example.com"})
        )
        result = runner.invoke(app, ["config", "show"], env=_WIDE)
        assert result.exit_code == 1
        # Rich wraps the long path; compare without whitespace.
        err = "".join(_ANSI_RE.sub("", result.stderr).split())
        assert "config.json" in err
        assert "HYDRADB_ALLOW_INSECURE_HTTP=1" in err

    def test_the_escape_hatch_allows_http_and_warns_once(self, monkeypatch):
        _auth()
        monkeypatch.setenv("HYDRADB_ALLOW_INSECURE_HTTP", "1")
        first = runner.invoke(app, ["config", "set", "base_url", "http://internal.example.com"], env=_WIDE)
        assert first.exit_code == 0, first.output
        assert "cleartext" in first.stderr
        assert hydradb_cli.config.get_base_url() == "http://internal.example.com"

        # Once per process: the warning does not repeat on every later command.
        second = runner.invoke(app, ["config", "show"], env=_WIDE)
        assert second.exit_code == 0, second.output
        assert "cleartext" not in second.stderr

    def test_the_escape_hatch_is_not_written_to_the_config_file(self, monkeypatch):
        monkeypatch.setenv("HYDRADB_ALLOW_INSECURE_HTTP", "1")
        result = runner.invoke(app, ["config", "set", "base_url", "http://internal.example.com"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert set(json.loads(hydradb_cli.config.CONFIG_FILE.read_text())) == {"base_url"}

    @pytest.mark.parametrize("command", [["config", "show"], ["doctor"], ["whoami"]])
    def test_the_insecure_override_is_flagged_in_the_output(self, command, monkeypatch):
        monkeypatch.setenv("HYDRADB_ALLOW_INSECURE_HTTP", "1")
        # No default database, so `doctor` does not make a reachability request.
        save_config(api_key="k-abcdef1234567890", base_url="http://internal.example.com")

        human = runner.invoke(app, command, env=_WIDE)
        assert human.exit_code == 0, human.output
        assert "insecure http" in _flat(human.output)

        data = json.loads(runner.invoke(app, ["--output", "json", *command], env=_WIDE).output)
        assert data["base_url_insecure"] is True

    def test_https_alone_is_never_flagged(self):
        _auth()
        result = runner.invoke(app, ["--output", "json", "config", "show"], env=_WIDE)
        assert json.loads(result.output)["base_url_insecure"] is False
        assert "insecure" not in _flat(runner.invoke(app, ["config", "show"], env=_WIDE).output)


class TestBaseUrlErrorsReachNoLog:
    """A rejected base URL reaches neither stdout nor stderr, in either mode.

    Both streams get captured — ``-o json`` output by a wrapper script, stderr by
    CI logs and by whoever the user pastes the failure to — so quoting the value
    would publish the credential the check exists to keep out of those logs. The
    value reaches the check by three routes and each is exercised here.
    """

    LEAKY = [
        pytest.param("https://user:SECRET@api.hydradb.com", id="userinfo"),
        pytest.param("https://user:SECRET@api.hydradb.com＃x", id="nfkc-fullwidth-hash"),
        pytest.param("http://api.example.com/SECRET", id="cleartext-path"),
    ]
    MODES = [pytest.param(["--output", "json"], id="json"), pytest.param([], id="text")]

    @pytest.mark.parametrize("flags", MODES)
    @pytest.mark.parametrize("url", LEAKY)
    def test_config_set_still_names_the_source(self, url, flags):
        result = runner.invoke(app, [*flags, "config", "set", "base_url", url], env=_WIDE)
        assert result.exit_code == 1
        assert "SECRET" not in result.output
        assert "SECRET" not in result.stderr
        assert "config set base_url" in _flat(result.stderr)

    @pytest.mark.parametrize("flags", MODES)
    @pytest.mark.parametrize("url", LEAKY)
    def test_login_refuses_before_anything_is_sent(self, url, flags):
        with patch("hydradb_cli.commands.auth.build_wrapper") as build:
            result = runner.invoke(
                app,
                [*flags, "login", "--api-key", "k-abcdef1234567890", "--database", "t1", "--base-url", url],
                env=_WIDE,
            )
        assert result.exit_code == 1
        assert "SECRET" not in result.output
        assert "SECRET" not in result.stderr
        assert "--base-url" in _flat(result.stderr)
        build.assert_not_called()

    @pytest.mark.parametrize("flags", MODES)
    @pytest.mark.parametrize("url", LEAKY)
    def test_the_reader_commands_leak_neither_stream(self, url, flags, monkeypatch):
        """doctor, config show and whoami all resolve the URL through the same check."""
        _auth()
        monkeypatch.setenv("HYDRADB_BASE_URL", url)
        for command in (["config", "show"], ["doctor"], ["whoami"]):
            result = runner.invoke(app, [*flags, *command], env=_WIDE)
            assert result.exit_code == 1, command
            assert "SECRET" not in result.output, command
            assert "SECRET" not in result.stderr, command

    @pytest.mark.parametrize("flags", MODES)
    @pytest.mark.parametrize("url", LEAKY)
    def test_a_hand_edited_config_file_leaks_neither_stream(self, url, flags):
        _auth()
        hydradb_cli.config.CONFIG_FILE.write_text(json.dumps({"api_key": "k-abcdef1234567890", "base_url": url}))
        for command in (["config", "show"], ["doctor"], ["whoami"]):
            result = runner.invoke(app, [*flags, *command], env=_WIDE)
            assert result.exit_code == 1, command
            assert "SECRET" not in result.output, command
            assert "SECRET" not in result.stderr, command


class TestWhoamiAndConfigShowNameTheDatabaseVariable:
    """OSS-199: `whoami` and `config show` name the variable that set the database.

    Both printed only "(env)". With HYDRADB_DATABASE and its old name
    HYDRA_DB_TENANT_ID both set, the user could not tell which one to unset.
    """

    COMMANDS = {"whoami": ["whoami"], "config_show": ["config", "show"]}

    @pytest.fixture(params=list(COMMANDS.values()), ids=list(COMMANDS))
    def command(self, request):
        return request.param

    # (env, the database row's value as printed). The config file holds "file-db".
    HUMAN_CASES = {
        "canonical_only": ({"HYDRADB_DATABASE": "new-db"}, "new-db (env: HYDRADB_DATABASE)"),
        "alias_only": ({"HYDRA_DB_TENANT_ID": "old-db"}, "old-db (env: HYDRA_DB_TENANT_ID)"),
        "both_canonical_wins": (
            {"HYDRADB_DATABASE": "new-db", "HYDRA_DB_TENANT_ID": "old-db"},
            "new-db (env: HYDRADB_DATABASE)",
        ),
        "empty_canonical_falls_to_alias": (
            {"HYDRADB_DATABASE": "", "HYDRA_DB_TENANT_ID": "old-db"},
            "old-db (env: HYDRA_DB_TENANT_ID)",
        ),
        "file_only": ({}, "file-db (file)"),
    }

    @pytest.mark.parametrize(("env", "expected"), list(HUMAN_CASES.values()), ids=list(HUMAN_CASES))
    def test_human_output_names_the_source(self, monkeypatch, command, env, expected):
        save_config(api_key="k-abcdef1234567890", database="file-db")
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        result = runner.invoke(app, command, env=_WIDE)
        assert result.exit_code == 0, result.output
        out = _flat(result.stdout)
        assert expected in out
        assert "(env)" not in out
        # The losing variable's value is never shown as the database.
        if expected.startswith("new-db"):
            assert "old-db" not in out

    def test_nothing_set_says_not_configured(self, command):
        result = runner.invoke(app, command, env=_WIDE)
        assert result.exit_code == 0, result.output
        out = _flat(result.stdout)
        assert ("Database Not configured" if command == ["whoami"] else "database (not set)") in out

    # (env, database in the file, database_source, tenant_id_source)
    JSON_CASES = {
        "canonical_only": ({"HYDRADB_DATABASE": "new-db"}, "file-db", "env: HYDRADB_DATABASE", "env"),
        "alias_only": ({"HYDRA_DB_TENANT_ID": "old-db"}, "file-db", "env: HYDRA_DB_TENANT_ID", "env"),
        "both_canonical_wins": (
            {"HYDRADB_DATABASE": "new-db", "HYDRA_DB_TENANT_ID": "old-db"},
            "file-db",
            "env: HYDRADB_DATABASE",
            "env",
        ),
        "file_only": ({}, "file-db", "file", "file"),
        "nothing_set": ({}, None, "none", "none"),
    }

    @pytest.mark.parametrize(
        ("env", "file_db", "database_source", "tenant_id_source"), list(JSON_CASES.values()), ids=list(JSON_CASES)
    )
    def test_json_adds_database_source_and_keeps_old_keys(
        self, monkeypatch, command, env, file_db, database_source, tenant_id_source
    ):
        if file_db:
            save_config(database=file_db)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        result = runner.invoke(app, ["--output", "json", *command])
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["database_source"] == database_source
        assert data["tenant_id_source"] == tenant_id_source
        old_keys = {"api_key", "tenant_id", "sub_tenant_id", "base_url", "config_file", "api_key_source"}
        assert old_keys <= set(data)


class TestScopeFlags:
    """Canonical --database/--collection (CONTRACT §1); --tenant-id/--sub-tenant-id warn.

    The scope flags are declared identically on every canonical command and collapsed by
    one helper, so these cover the helper's behaviour once and its wiring per command.
    """

    # (argv, wrapper mock spec, resource, method) for every command taking scope flags.
    SCOPED = [
        (["query", "q"], {"context.query": {"chunks": []}}, "context", "query"),
        (["ingest", "--text", "t"], {"context.ingest": {"success_count": 1}}, "context", "ingest"),
        (["list"], {"context.list": {"sources": []}}, "context", "list"),
        (["inspect", "s1"], {"context.inspect": {"content": {}}}, "context", "inspect"),
        (["delete", "s1", "--kind", "knowledge", "--yes"], {"context.delete": {"success": True}}, "context", "delete"),
        (["relations", "s1"], {"context.relations": {"relations": []}}, "context", "relations"),
        (["verify", "s1"], {"context.ingestion_status": {"statuses": []}}, "context", "ingestion_status"),
    ]

    @pytest.mark.parametrize("argv,spec,resource,method", SCOPED, ids=[a[0] for a, _, _, _ in SCOPED])
    def test_canonical_database_flag_reaches_wrapper(self, argv, spec, resource, method):
        _auth()
        w = _wrapper(**spec)
        with _patch_wrapper(w):
            result = runner.invoke(app, [*argv, "--database", "canon-db"])
        assert result.exit_code == 0, result.output
        assert getattr(getattr(w, resource), method).call_args.kwargs["database"] == "canon-db"
        assert "deprecated" not in result.stderr

    @pytest.mark.parametrize("argv,spec,resource,method", SCOPED, ids=[a[0] for a, _, _, _ in SCOPED])
    def test_legacy_tenant_id_flag_still_works_and_warns(self, argv, spec, resource, method):
        _auth()
        w = _wrapper(**spec)
        with _patch_wrapper(w):
            result = runner.invoke(app, [*argv, "--tenant-id", "legacy-db"])
        assert result.exit_code == 0, result.output
        assert getattr(getattr(w, resource), method).call_args.kwargs["database"] == "legacy-db"
        assert "'--tenant-id' is deprecated; use '--database'" in result.stderr

    def test_canonical_collection_flag(self):
        _auth()
        w = _wrapper(**{"context.query": {"chunks": []}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["query", "q", "--database", "d", "--collection", "c1"])
        assert result.exit_code == 0
        assert w.context.query.call_args.kwargs["collection"] == "c1"
        assert "deprecated" not in result.stderr

    def test_legacy_sub_tenant_id_warns(self):
        _auth()
        w = _wrapper(**{"context.query": {"chunks": []}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["query", "q", "--sub-tenant-id", "c1"])
        assert result.exit_code == 0
        assert w.context.query.call_args.kwargs["collection"] == "c1"
        assert "'--sub-tenant-id' is deprecated; use '--collection'" in result.stderr

    def test_canonical_wins_when_both_given_without_warning(self):
        _auth()
        w = _wrapper(**{"context.query": {"chunks": []}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["query", "q", "--database", "canon", "--tenant-id", "legacy"])
        assert result.exit_code == 0
        assert w.context.query.call_args.kwargs["database"] == "canon"
        # No warning: the caller already uses the canonical spelling.
        assert "deprecated" not in result.stderr

    def test_deprecation_warning_keeps_json_stdout_parseable(self):
        """The warning must go to stderr only, or it corrupts the documented jq contract."""
        _auth()
        w = _wrapper(**{"context.query": {"chunks": [{"chunk_content": "hit"}]}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["--output", "json", "query", "q", "--tenant-id", "legacy-db"])
        assert result.exit_code == 0
        # `.output` merges both streams; `.stdout` is what a `jq` pipeline actually reads.
        assert json.loads(result.stdout)["chunks"][0]["chunk_content"] == "hit"
        assert "deprecated" in result.stderr

    def test_short_d_flag(self):
        _auth()
        w = _wrapper(**{"context.list": {"sources": []}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["list", "-d", "short-db"])
        assert result.exit_code == 0
        assert w.context.list.call_args.kwargs["database"] == "short-db"

    def test_legacy_flags_hidden_from_help(self):
        help_text = _help_text("query")
        assert "--database" in help_text
        assert "--collection" in help_text
        assert "--tenant-id" not in help_text
        assert "--sub-tenant-id" not in help_text

    def test_database_group_canonical_flag_warns_on_legacy(self):
        _auth()
        w = _wrapper(**{"databases.collections": {"collections": ["c1"]}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["database", "collections", "--tenant-id", "legacy-db"])
        assert result.exit_code == 0
        assert "'--tenant-id' is deprecated; use '--database'" in result.stderr

    def test_login_canonical_database_flag(self):
        w = _wrapper(**{"databases.readiness": {"infra": {"ready_for_ingestion": True}}})
        with patch("hydradb_cli.commands.auth.build_wrapper", return_value=w):
            result = runner.invoke(app, ["login", "--api-key", "k-abcdef1234567890", "--database", "canon-db"])
        assert result.exit_code == 0
        assert "deprecated" not in result.stderr
        # Saved under the canonical config key and readable back.
        assert "canon-db" in runner.invoke(app, ["doctor"]).output


class TestOutputFormat:
    def test_invalid_output_format(self):
        result = runner.invoke(app, ["--output", "xml", "doctor"])
        assert result.exit_code != 0

    def test_whoami_json_is_valid(self):
        result = runner.invoke(app, ["--output", "json", "whoami"])
        assert result.exit_code == 0
        # `whoami` itself is deprecated and warns on stderr; stdout must stay pure JSON.
        assert isinstance(json.loads(result.stdout), dict)
        assert "deprecated" in result.stderr


# --- database delete-collection -------------------------------------------
# Deleting a collection is irreversible and, unlike a database delete, it is
# easy to confuse with deleting the database itself. These pin the three things
# that keep that safe: it asks first, it targets the collection the user named,
# and it never falls through to a database-level delete.


def test_delete_collection_requires_confirmation():
    _auth()
    w = _wrapper()
    with _patch_wrapper(w):
        # Empty stdin declines the prompt.
        result = runner.invoke(app, ["database", "delete-collection", "team_docs"], input="\n")

    assert result.exit_code != 0
    w.databases.delete_collection.assert_not_called()
    w.databases.delete.assert_not_called()


def test_delete_collection_proceeds_with_yes():
    _auth()
    w = _wrapper(**{"databases.delete_collection": {"status": "deletion_scheduled"}})
    with _patch_wrapper(w):
        result = runner.invoke(app, ["database", "delete-collection", "team_docs", "--yes"])

    assert result.exit_code == 0, result.output
    w.databases.delete_collection.assert_called_once_with(database="t1", collection="team_docs")
    # The parent database must never be touched by a collection delete.
    w.databases.delete.assert_not_called()


def test_delete_collection_accepts_explicit_database_and_collection_flags():
    _auth()
    w = _wrapper(**{"databases.delete_collection": {"status": "deletion_scheduled"}})
    with _patch_wrapper(w):
        result = runner.invoke(
            app,
            ["database", "delete-collection", "-d", "acme", "-c", "engineering", "--yes"],
        )

    assert result.exit_code == 0, result.output
    w.databases.delete_collection.assert_called_once_with(database="acme", collection="engineering")


def test_delete_collection_without_a_collection_is_rejected():
    """No collection means no safe default: a delete must not guess one."""
    _auth()
    w = _wrapper()
    with _patch_wrapper(w):
        result = runner.invoke(app, ["database", "delete-collection", "--yes"])

    assert result.exit_code != 0
    w.databases.delete_collection.assert_not_called()


def test_delete_collection_reports_async_cleanup():
    """The API accepts and purges in the background, so do not claim it is done."""
    _auth()
    w = _wrapper(**{"databases.delete_collection": {"status": "deletion_scheduled"}})
    with _patch_wrapper(w):
        result = runner.invoke(app, ["database", "delete-collection", "team_docs", "--yes"])

    out = _ANSI_RE.sub("", result.output).lower()
    assert "scheduled for deletion" in out
    assert "background" in out


class TestDeleteCollectionRequiresConfirmation:
    """A 2xx is not a deletion: the API can answer with an empty data payload.

    ``database delete-collection`` reports a deletion only on an explicit
    answer, using the same check as ``database delete``: the exact status
    ``deletion_scheduled`` for a scheduled cleanup, a known terminal status, or
    a bare ``success: true`` with no status. Anything else exits 1.
    """

    @pytest.mark.parametrize(
        "answer",
        [
            {},
            {"success": False},
            {"error": "failed"},
            {"status": "pending"},
            ["unexpected"],
            {"message": "accepted"},
            {"status": "not_scheduled"},
            {"status": "unscheduled"},
            {"status": "unknown"},
            {"success": True, "status": "pending"},
            {"success": True, "status": "pending", "message": "accepted"},
            {"success": False, "status": "deletion_scheduled"},
            {"status": "deletion_scheduled\n"},
            {"status": "Deletion_Scheduled"},
        ],
        ids=[
            "empty",
            "success-false",
            "error",
            "pending",
            "non-dict",
            "message-only",
            "not-scheduled",
            "unscheduled",
            "unknown-status",
            "success-pending",
            "success-pending-message",
            "success-false-scheduled",
            "status-trailing-newline",
            "status-wrong-case",
        ],
    )
    def test_an_answer_without_a_confirmation_exits_1(self, answer):
        _auth()
        with _patch_wrapper(_wrapper(**{"databases.delete_collection": answer})):
            result = runner.invoke(app, ["database", "delete-collection", "team_docs", "--yes"], env=_WIDE)
        assert result.exit_code == 1
        assert "did not confirm" in result.stderr
        assert "scheduled" not in result.stdout.lower()
        assert "deleted" not in result.stdout.lower()

    @pytest.mark.parametrize("status", ["pending", "not_scheduled", "unscheduled", "unknown"])
    def test_an_unconfirmed_status_is_surfaced_and_not_called_scheduled(self, status):
        _auth()
        with _patch_wrapper(_wrapper(**{"databases.delete_collection": {"status": status}})):
            result = runner.invoke(app, ["database", "delete-collection", "team_docs", "--yes"], env=_WIDE)
        assert result.exit_code == 1
        assert status in result.stderr
        assert "scheduled for deletion" not in result.stdout.lower()

    def test_the_error_names_the_collection_and_database(self):
        _auth()
        with _patch_wrapper(_wrapper(**{"databases.delete_collection": {"status": "pending"}})):
            result = runner.invoke(app, ["database", "delete-collection", "team_docs", "--yes"], env=_WIDE)
        assert result.exit_code == 1
        assert "team_docs" in result.stderr
        assert "t1" in result.stderr

    def test_the_recorded_scheduled_answer_is_reported_as_scheduled(self):
        _auth()
        # The shape the API answers a collection delete with: asynchronous
        # cleanup, so say that rather than claiming a completion we cannot see.
        answer = {"status": "deletion_scheduled"}
        with _patch_wrapper(_wrapper(**{"databases.delete_collection": answer})):
            result = runner.invoke(app, ["database", "delete-collection", "team_docs", "--yes"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "scheduled for deletion" in result.stdout
        assert "Cleanup runs in the background." in result.stdout
        assert "did not confirm" not in result.stderr

    def test_the_exact_scheduled_status_with_success_is_scheduled(self):
        _auth()
        answer = {"success": True, "status": "deletion_scheduled", "message": "Collection deregistered."}
        with _patch_wrapper(_wrapper(**{"databases.delete_collection": answer})):
            result = runner.invoke(app, ["database", "delete-collection", "team_docs", "--yes"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "scheduled for deletion" in result.stdout
        assert "deleted" not in result.stdout.lower()

    def test_explicit_success_without_a_status_confirms_deletion(self):
        _auth()
        with _patch_wrapper(_wrapper(**{"databases.delete_collection": {"success": True}})):
            result = runner.invoke(app, ["database", "delete-collection", "team_docs", "--yes"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "deleted." in result.stdout
        assert "scheduled" not in result.stdout.lower()

    @pytest.mark.parametrize(
        ("answer", "message"),
        [
            ({"success": True}, "deleted."),
            ({"status": "deletion_scheduled"}, "scheduled for deletion"),
        ],
    )
    def test_success_message_escapes_collection_and_database_names(self, answer, message):
        _auth()
        collection = "a[/bold]b"
        database = "db[/bold]x"
        with _patch_wrapper(_wrapper(**{"databases.delete_collection": answer})):
            result = runner.invoke(
                app,
                ["database", "delete-collection", collection, "--database", database, "--yes"],
                env=_WIDE,
            )

        assert result.exit_code == 0, result.output
        output = _ANSI_RE.sub("", result.stdout)
        assert collection in output
        assert database in output
        assert message in output

    @pytest.mark.parametrize("status", ["deleted", "dropped", "done", "completed"])
    def test_a_done_status_is_reported_as_deleted(self, status):
        _auth()
        with _patch_wrapper(_wrapper(**{"databases.delete_collection": {"status": status}})):
            result = runner.invoke(app, ["database", "delete-collection", "team_docs", "--yes"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "Collection team_docs in database t1 deleted." in result.stdout
        assert "did not confirm" not in result.stderr

    @pytest.mark.parametrize(
        "answer",
        [
            {},
            {"success": False},
            {"error": "failed"},
            {"status": "pending"},
            ["unexpected"],
        ],
        ids=["empty", "success-false", "error", "pending", "non-dict"],
    )
    def test_json_mode_keeps_an_unconfirmed_answer_off_stdout(self, answer):
        _auth()
        with _patch_wrapper(_wrapper(**{"databases.delete_collection": answer})):
            result = runner.invoke(app, ["-o", "json", "database", "delete-collection", "team_docs", "--yes"])
        assert result.exit_code == 1
        assert result.stdout == ""
        payload = json.loads(result.stderr)
        assert payload["success"] is False and "did not confirm" in payload["error"]


class TestFeedbackCommand:
    """The public ``hydradb feedback`` surface.

    The wrapper tests call ``feedback.submit`` directly, which leaves the
    command itself unproven: registration, option-to-wrapper mapping, local
    validation, both renderings and the exit code can all regress while those
    stay green.
    """

    def test_registered_with_its_flags(self):
        text = _help_text("feedback")
        for flag in ("--feedback", "--rating", "--ground-truth-answer", "--ground-truth-source-id", "--source"):
            assert flag in text, flag

    def test_maps_every_option_onto_the_wrapper(self):
        _auth()
        w = _wrapper(**{"feedback.submit": {"recorded": True, "feedback_id": "fb_1", "request_id": "r1"}})
        with _patch_wrapper(w):
            result = runner.invoke(
                app,
                [
                    "feedback",
                    "r1",
                    "--feedback",
                    "not the current policy",
                    "--rating",
                    "negative",
                    "--ground-truth-answer",
                    "Net 30",
                    "--ground-truth-source-id",
                    "src_a",
                    "--ground-truth-source-id",
                    "src_b",
                    "--source",
                    "agent",
                ],
            )
        assert result.exit_code == 0
        kwargs = w.feedback.submit.call_args.kwargs
        assert kwargs["request_id"] == "r1"
        assert kwargs["feedback"] == "not the current policy"
        assert kwargs["rating"] == "negative"
        assert kwargs["ground_truth_answer"] == "Net 30"
        assert kwargs["ground_truth_source_ids"] == ["src_a", "src_b"]
        assert kwargs["source"] == "agent"

    def test_human_output_shows_the_feedback_id(self):
        _auth()
        w = _wrapper(**{"feedback.submit": {"recorded": True, "feedback_id": "fb_42", "request_id": "r1"}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["feedback", "r1", "--feedback", "good"])
        assert result.exit_code == 0
        assert "fb_42" in result.output

    def test_json_output_is_the_payload(self):
        _auth()
        w = _wrapper(**{"feedback.submit": {"recorded": True, "feedback_id": "fb_1", "request_id": "r1"}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["--output", "json", "feedback", "r1", "--feedback", "good"])
        assert result.exit_code == 0
        assert json.loads(result.output)["feedback_id"] == "fb_1"

    # `recorded: false` means accepted but not durably stored. Rendering that as
    # success would tell an evaluation run it was captured when it was not.
    def test_not_durably_stored_is_not_reported_as_success(self):
        _auth()
        w = _wrapper(**{"feedback.submit": {"recorded": False, "request_id": "r1"}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["feedback", "r1", "--feedback", "good"])
        assert "NOT durably stored" in result.output
        assert "✓" not in result.output

    def test_rejects_an_invalid_rating_before_calling_out(self):
        _auth()
        w = _wrapper(**{"feedback.submit": {}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["feedback", "r1", "--feedback", "x", "--rating", "great"])
        assert result.exit_code == 1
        assert "--rating must be one of" in result.output
        w.feedback.submit.assert_not_called()

    def test_rejects_an_invalid_source_before_calling_out(self):
        """A typo like 'agnet' should cost a message, not a round trip."""
        _auth()
        w = _wrapper(**{"feedback.submit": {}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["feedback", "r1", "--feedback", "x", "--source", "agnet"])
        assert result.exit_code == 1
        assert "--source must be one of" in result.output
        w.feedback.submit.assert_not_called()

    # Status 0 is this codebase's marker for a TRANSPORT failure, so a wrapper
    # refusal raised with it renders as "Connection error:". A local refusal
    # must not blame the network.
    def test_an_empty_submission_reads_as_a_local_refusal(self):
        _auth()
        w = _wrapper(**{"feedback.submit": {}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["feedback", "r1"])
        assert result.exit_code == 1
        assert "feedback needs something to record" in result.output
        assert "Connection error" not in result.output
        w.feedback.submit.assert_not_called()


# ── OSS-152: `--text -` reads stdin to EOF ───────────────────────────────────


class _SlowPipe:
    """A real OS pipe whose writer sends ``text`` only after ``delay`` seconds, then closes."""

    def __init__(self, text: str, delay: float):
        import os
        import threading

        read_fd, write_fd = os.pipe()
        self.reader = os.fdopen(read_fd, "r")

        def write() -> None:
            import time

            time.sleep(delay)
            with os.fdopen(write_fd, "w") as w:
                w.write(text)

        self.thread = threading.Thread(target=write, daemon=True)
        self.thread.start()


class TestStdinDashReadsToEof:
    def test_a_slow_pipe_is_read_in_full(self, monkeypatch):
        from hydradb_cli.commands import canonical

        pipe = _SlowPipe("slow pipe note\n", delay=0.5)
        monkeypatch.setattr("sys.stdin", pipe.reader)
        assert canonical._resolve_text_input("-") == "slow pipe note"

    def test_ingest_with_a_slow_pipe_sends_the_text(self, monkeypatch):
        from hydradb_cli.commands import canonical

        _auth()
        pipe = _SlowPipe("piped memory", delay=0.5)
        w = _wrapper(**{"context.ingest": {"success": True, "results": [{"source_id": "s1", "status": "queued"}]}})
        with _patch_wrapper(w):
            # CliRunner replaces sys.stdin; call the command function so the real pipe is read.
            monkeypatch.setattr("sys.stdin", pipe.reader)
            canonical.ingest(
                files=None, kind=None, text="-", title=None, source_id="s1", user_name=None, infer=False,
                markdown=False, upsert=True, root=None, acl=None, database=None, collection=None,
                tenant_id=None, sub_tenant_id=None,
            )  # fmt: skip
        assert w.context.ingest.call_args.kwargs["text"] == "piped memory"

    def test_a_terminal_is_an_error_without_waiting(self, monkeypatch, capsys):
        import typer

        from hydradb_cli.commands import canonical

        stdin = MagicMock()
        stdin.isatty.return_value = True
        monkeypatch.setattr("sys.stdin", stdin)
        with pytest.raises(typer.Exit) as exc:
            canonical._resolve_text_input("-")
        assert exc.value.exit_code == 1
        stdin.read.assert_not_called()
        assert "stdin is a terminal" in " ".join(capsys.readouterr().err.split())

    def test_an_empty_pipe_is_an_error(self):
        _auth()
        w = _wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "-t", "-"], input="")
        assert result.exit_code == 1
        assert "No input received from stdin" in result.output
        w.context.ingest.assert_not_called()

    def test_a_fast_pipe_still_works(self):
        _auth()
        w = _wrapper(**{"context.ingest": {"success": True}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["ingest", "-t", "-", "--source-id", "s1"], input="fast note\n")
        assert result.exit_code == 0, result.output
        assert w.context.ingest.call_args.kwargs["text"] == "fast note"


# ── OSS-168: reads cover both kinds when --kind is omitted ───────────────────


class TestReadsDefaultToBothKinds:
    @pytest.mark.parametrize(
        ("argv", "method", "returns"),
        [
            (["list"], "list", {"sources": []}),
            (["query", "lunch"], "query", {"chunks": []}),
        ],
    )
    def test_no_kind_sends_all(self, argv, method, returns):
        _auth()
        w = _wrapper(**{f"context.{method}": returns})
        with _patch_wrapper(w):
            result = runner.invoke(app, argv)
        assert result.exit_code == 0, result.output
        assert getattr(w.context, method).call_args.kwargs["kind"] == "all"

    @pytest.mark.parametrize("kind", ["all", "memory", "knowledge"])
    @pytest.mark.parametrize(
        ("argv", "method", "returns"),
        [
            (["list"], "list", {"sources": []}),
            (["query", "lunch"], "query", {"chunks": []}),
        ],
    )
    def test_explicit_kind_is_sent_as_given(self, argv, method, returns, kind):
        _auth()
        w = _wrapper(**{f"context.{method}": returns})
        with _patch_wrapper(w):
            result = runner.invoke(app, [*argv, "--kind", kind])
        assert result.exit_code == 0, result.output
        assert getattr(w.context, method).call_args.kwargs["kind"] == kind

    @pytest.mark.parametrize("argv", [["list"], ["query", "lunch"], ["relations", "s1"]])
    def test_unknown_kind_names_all_three(self, argv):
        _auth()
        w = _wrapper()
        with _patch_wrapper(w):
            result = runner.invoke(app, [*argv, "--kind", "both"])
        assert result.exit_code == 1
        assert "all, knowledge, memory" in result.output

    def test_list_shows_knowledge_and_memories_together(self):
        _auth()
        answer = {
            "sources": [
                {"id": "kn-zephyr", "title": "kn-zephyr.json", "type": "knowledge_base"},
                {"id": "mem-lunch", "title": "mem-lunch", "type": "memory"},
            ],
            "total": 2,
        }
        with _patch_wrapper(_wrapper(**{"context.list": answer})):
            result = runner.invoke(app, ["list"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "kn-zephyr" in result.stdout and "mem-lunch" in result.stdout

    @pytest.mark.parametrize("argv", [[], ["--kind", "all"]])
    def test_relations_fall_back_to_memory_when_knowledge_has_none(self, argv):
        _auth()
        w = _wrapper()
        mem_rel = {"source": {"name": "Priya"}, "target": {"name": "lunch"}, "relations": []}
        w.context.relations.side_effect = lambda **kw: (
            {"relations": [mem_rel]} if kw["kind"] == "memory" else {"relations": []}
        )
        with _patch_wrapper(w):
            result = runner.invoke(app, ["relations", "mem-lunch", *argv], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert [c.kwargs["kind"] for c in w.context.relations.call_args_list] == ["knowledge", "memory"]
        assert "Priya" in result.stdout

    def test_relations_keep_knowledge_structural_links(self):
        # A source with only `auxiliary_relations` (source -> comment links) has relations.
        _auth()
        answer = {"relations": [], "auxiliary_relations": [{"source": {"name": "doc"}, "target": {"name": "c1"}}]}
        w = _wrapper(**{"context.relations": answer})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "relations", "kn-doc"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == answer
        assert [c.kwargs["kind"] for c in w.context.relations.call_args_list] == ["knowledge"]

    def test_relations_stop_at_knowledge_when_it_has_relations(self):
        _auth()
        rel = {"source": {"name": "Zephyr"}, "target": {"name": "billing"}, "relations": []}
        w = _wrapper(**{"context.relations": {"relations": [rel]}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["relations", "kn-zephyr"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert [c.kwargs["kind"] for c in w.context.relations.call_args_list] == ["knowledge"]

    def test_relations_with_one_kind_makes_one_call(self):
        _auth()
        w = _wrapper(**{"context.relations": {"relations": []}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["relations", "m1", "--kind", "memory"])
        assert result.exit_code == 0, result.output
        assert [c.kwargs["kind"] for c in w.context.relations.call_args_list] == ["memory"]


# ── OSS-155: delete finds the kind; errors carry the request id ──────────────


class TestReadAcl:
    """Who a read answers as. A blank principal must never reach the API, which reads it as no filter."""

    # command line -> the wrapper method that it calls
    READS = {
        "query": (["query", "q"], "context.query"),
        "list": (["list"], "context.list"),
        "inspect": (["inspect", "s1"], "context.inspect"),
        "relations": (["relations", "s1", "--kind", "knowledge"], "context.relations"),
        "subgraph": (["subgraph", "s1"], "context.subgraph"),
        "recall full": (["recall", "full", "q"], "context.query"),
        "recall preferences": (["recall", "preferences", "q"], "context.query"),
        "recall keyword": (["recall", "keyword", "q"], "context.query"),
        "memories list": (["memories", "list"], "context.list"),
        "fetch content": (["fetch", "content", "s1"], "context.inspect"),
        "fetch sources": (["fetch", "sources"], "context.list"),
        "fetch relations": (["fetch", "relations", "s1", "--is-knowledge"], "context.relations"),
    }

    @staticmethod
    def _run(argv, method):
        """Run a read; returns the result and the wrapper method it should call."""
        _auth()
        w = _wrapper(**{method: {}})
        with _patch_wrapper(w):
            result = runner.invoke(app, argv, env=_WIDE)
        return result, getattr(w.context, method.split(".")[1])

    @pytest.mark.parametrize("env", [None, "alice@corp.com"])
    @pytest.mark.parametrize("values", [[""], ["  "], [","], [" , "], ["bob@corp.com", ""], ["", "bob@corp.com"]])
    @pytest.mark.parametrize("read", READS)
    def test_blank_flag_is_refused(self, monkeypatch, read, values, env):
        if env:
            monkeypatch.setenv("HYDRADB_ACL", env)
        argv, method = self.READS[read]
        result, call = self._run([*argv, *(arg for v in values for arg in ("--acl", v))], method)
        assert result.exit_code == 1
        assert "--acl cannot be blank" in _flat(result.output)
        call.assert_not_called()

    @pytest.mark.parametrize("raw", ["", "  ", " , "])
    @pytest.mark.parametrize("read", READS)
    def test_blank_env_is_refused(self, monkeypatch, read, raw):
        monkeypatch.setenv("HYDRADB_ACL", raw)
        result, call = self._run(*self.READS[read])
        assert result.exit_code == 1
        assert "HYDRADB_ACL is set but blank" in _flat(result.output)
        call.assert_not_called()

    @pytest.mark.parametrize(
        ("env", "flags", "sent"),
        [
            (None, [], None),
            ("alice@corp.com, eng@corp.com", [], ["alice@corp.com", "eng@corp.com"]),
            ("alice@corp.com", ["--acl", "bob@corp.com"], ["bob@corp.com"]),
            ("", ["--acl", "bob@corp.com"], ["bob@corp.com"]),
        ],
        ids=["unset_is_no_filter", "env_is_the_default", "flag_wins", "flag_wins_over_blank_env"],
    )
    @pytest.mark.parametrize("read", READS)
    def test_principals_sent(self, monkeypatch, read, env, flags, sent):
        if env is not None:
            monkeypatch.setenv("HYDRADB_ACL", env)
        argv, method = self.READS[read]
        result, call = self._run([*argv, *flags], method)
        assert result.exit_code == 0, result.output
        assert call.call_args.kwargs["acl"] == sent

    @pytest.mark.parametrize("read", READS)
    def test_help_names_the_variable(self, read):
        assert "HYDRADB_ACL" in _help_text(*read.split())

    @pytest.mark.parametrize(
        ("raw", "shown"),
        [(None, "(not set)"), ("alice@corp.com", "alice@corp.com (env)"), ("", "HYDRADB_ACL is set but blank")],
    )
    @pytest.mark.parametrize("command", [["doctor"], ["whoami"], ["config", "show"]])
    def test_config_displays_show_the_default(self, monkeypatch, command, raw, shown):
        if raw is not None:
            monkeypatch.setenv("HYDRADB_ACL", raw)
        result, _ = self._run(command, "databases.readiness")
        assert result.exit_code == 0, result.output
        row = next(line for line in _lines(result) if line.strip("│ ").lower().startswith("acl"))
        assert shown in row


def _listing(knowledge=(), memory=()):
    """A wrapper whose ``context.list`` answers per kind, the way the API does."""

    def answer(**kw):
        if kw["kind"] == "knowledge":
            return {"sources": [{"id": i} for i in knowledge if i in kw["ids"]]}
        return {"user_memories": [{"memory_id": i} for i in memory if i in kw["ids"]]}

    w = _wrapper(**{"context.delete": {"success": True, "deleted_count": 1}})
    w.context.list.side_effect = answer
    return w


class TestDeleteFindsTheKind:
    @pytest.mark.parametrize(("knowledge", "memory", "kind"), [((), ("m1",), "memory"), (("m1",), (), "knowledge")])
    def test_one_kind_holds_the_id(self, knowledge, memory, kind):
        _auth()
        w = _listing(knowledge, memory)
        with _patch_wrapper(w):
            result = runner.invoke(app, ["delete", "m1", "-y"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert w.context.delete.call_args.kwargs["kind"] == kind

    def test_ingest_then_delete_pair_works(self):
        # The pair from the ticket: `ingest -t` stores a memory, `delete` must find it.
        _auth()
        w = _listing(memory=("kindtest1",))
        w.context.ingest.return_value = {"success": True}
        with _patch_wrapper(w):
            assert runner.invoke(app, ["ingest", "-t", "kind test", "--source-id", "kindtest1"]).exit_code == 0
            result = runner.invoke(app, ["delete", "kindtest1", "-y"], env=_WIDE)
        assert w.context.ingest.call_args.kwargs["kind"] == "memory"
        assert result.exit_code == 0, result.output
        assert w.context.delete.call_args.kwargs["kind"] == "memory"

    def test_an_id_stored_as_both_kinds_deletes_nothing(self):
        _auth()
        w = _listing(knowledge=("dup1",), memory=("dup1",))
        with _patch_wrapper(w):
            result = runner.invoke(app, ["delete", "dup1", "-y"], env=_WIDE)
        assert result.exit_code == 1
        assert "stored both as a knowledge source and as a memory" in result.output
        w.context.delete.assert_not_called()

    def test_ids_split_across_kinds_delete_nothing(self):
        _auth()
        w = _listing(knowledge=("k1",), memory=("m1",))
        with _patch_wrapper(w):
            result = runner.invoke(app, ["delete", "k1", "m1", "-y"], env=_WIDE)
        assert result.exit_code == 1
        assert "Delete each kind with its own --kind" in result.output
        w.context.delete.assert_not_called()

    def test_an_unknown_id_deletes_nothing(self):
        _auth()
        w = _listing()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "delete", "ghost", "-y"])
        assert result.exit_code == 1
        error = json.loads(result.stderr)["error"]
        assert "no knowledge source or memory has the id ghost" in error and "pass --kind" in error
        w.context.delete.assert_not_called()

    def test_unlisted_ids_send_no_delete(self):
        # Ids not listed yet (not indexed) may be one kind, both kinds, or split
        # across kinds. Nothing can tell which, so no DELETE is sent for them.
        _auth()
        w = _listing()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["delete", "k-new", "m-new", "-y"], env=_WIDE)
        assert result.exit_code == 1
        assert "pass --kind" in result.output
        w.context.delete.assert_not_called()

    def test_more_than_100_ids_are_looked_up_in_pages(self):
        _auth()
        ids = [f"m{i}" for i in range(150)]
        w = _listing(memory=ids)
        w.context.delete.return_value = {"success": True, "deleted_count": 150}
        with _patch_wrapper(w):
            result = runner.invoke(app, ["delete", *ids, "-y"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert [len(c.kwargs["ids"]) for c in w.context.list.call_args_list] == [100, 50, 100, 50]
        assert w.context.delete.call_args.kwargs["kind"] == "memory"

    def test_explicit_kind_skips_the_lookup(self):
        _auth()
        w = _listing()
        with _patch_wrapper(w):
            result = runner.invoke(app, ["delete", "m1", "--kind", "memory", "-y"], env=_WIDE)
        assert result.exit_code == 0, result.output
        w.context.list.assert_not_called()
        assert w.context.delete.call_args.kwargs["kind"] == "memory"

    def test_explicit_kind_miss_names_the_other_kind(self):
        _auth()
        w = _wrapper(**{"context.delete": {"success": False, "deleted_count": 0}})
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "delete", "k", "--kind", "knowledge", "-y"])
        assert result.exit_code == 1
        assert "pass --kind memory" in json.loads(result.stderr)["error"]


class TestErrorsCarryTheRequestId:
    def test_noop_delete_prints_the_request_id(self):
        # The API answers a delete that removed nothing with HTTP 200, so the id
        # comes from the envelope the wrapper kept, not from an error.
        _auth()
        w = _wrapper(**{"context.delete": {"success": False, "deleted_count": 0}})
        w.last_request_id = "rid-del"
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "delete", "k", "--kind", "knowledge", "-y"])
        assert result.exit_code == 1
        assert json.loads(result.stderr)["request_id"] == "rid-del"

    def test_partial_delete_json_error_has_the_request_id(self):
        _auth()
        answer = {"success": True, "deleted_count": 1, "results": [{"id": "a", "deleted": True}, {"id": "b"}]}
        w = _wrapper(**{"context.delete": answer})
        w.last_request_id = "rid-part"
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "delete", "a", "b", "--kind", "knowledge", "-y"])
        assert result.exit_code == 1
        assert json.loads(result.stdout) == answer
        assert json.loads(result.stderr) == {
            "success": False,
            "error": "Not found or not deleted: b",
            "request_id": "rid-part",
        }

    @pytest.mark.parametrize("mode", ["json", "human"])
    def test_ids_with_brackets_reach_the_error_unchanged(self, mode):
        _auth()
        answer = {
            "success": True,
            "deleted_count": 1,
            "results": [{"id": "a", "deleted": True}, {"id": "notes[draft]"}],
        }
        w = _wrapper(**{"context.delete": answer})
        argv = ["delete", "a", "notes[draft]", "--kind", "knowledge", "-y"]
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", *argv] if mode == "json" else argv, env=_WIDE)
        assert result.exit_code == 1
        err = json.loads(result.stderr)["error"] if mode == "json" else result.stderr
        assert "notes[draft]" in err and "notes\\[draft]" not in err

    def test_failed_file_row_keeps_the_request_id(self, tmp_path, monkeypatch):
        from hydradb_cli.hydra import HydraDBClientError

        _auth()
        monkeypatch.chdir(tmp_path)
        (tmp_path / "blob").write_text("x")
        w = _file_wrapper(side_effect={"blob": HydraDBClientError(413, "file too large", request_id="rid-up")})
        with _patch_wrapper(w):
            js = runner.invoke(app, ["-o", "json", "ingest", "blob"])
            human = runner.invoke(app, ["ingest", "blob"], env=_WIDE)
        assert json.loads(js.stdout)["results"][0]["request_id"] == "rid-up"
        assert "request id: rid-up" in human.stdout

    def _failing(self):
        from hydradb_cli.hydra import HydraDBClientError

        w = _wrapper()
        w.context.list.side_effect = HydraDBClientError(401, "malformed API key", request_id="rid-1234")
        return w

    def test_json_error_has_a_request_id_key(self):
        _auth()
        with _patch_wrapper(self._failing()):
            result = runner.invoke(app, ["-o", "json", "list"])
        assert result.exit_code == 1
        assert json.loads(result.stderr) == {
            "success": False,
            "error": "Authentication failed (HTTP 401): malformed API key Check your API key or run 'hydradb login'.",
            "request_id": "rid-1234",
        }

    def test_human_error_prints_the_request_id(self):
        _auth()
        with _patch_wrapper(self._failing()):
            result = runner.invoke(app, ["list"], env=_WIDE)
        assert result.exit_code == 1
        assert "request id: rid-1234" in result.stderr

    def test_an_error_without_an_id_adds_no_key(self):
        from hydradb_cli.hydra import HydraDBClientError

        _auth()
        w = _wrapper()
        w.context.list.side_effect = HydraDBClientError(0, "Could not connect")
        with _patch_wrapper(w):
            result = runner.invoke(app, ["-o", "json", "list"])
        assert "request_id" not in json.loads(result.stderr)

    @pytest.mark.parametrize(
        ("headers", "body", "expected"),
        [
            ({"X-Request-Id": "from-header"}, {"meta": {"request_id": "from-body"}}, "from-header"),
            ({}, {"meta": {"request_id": "from-body"}}, "from-body"),
            (None, {"error": {"message": "x"}}, None),
        ],
    )
    def test_sdk_errors_keep_the_request_id(self, headers, body, expected):
        from hydra_db.core.api_error import ApiError

        from hydradb_cli.hydra.errors import translate_sdk_error

        err = translate_sdk_error(ApiError(headers=headers, status_code=401, body=body))
        assert err.request_id == expected
