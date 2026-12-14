"""Tests for hydradb_cli.output module."""

import json
import re

import pytest
import typer

from hydradb_cli.output import (
    console,
    get_output_format,
    make_table,
    print_error,
    print_json,
    print_result,
    print_success,
    print_table,
    print_warning,
    set_output_format,
)


@pytest.fixture(autouse=True)
def reset_output_format():
    """Reset output format to human after each test."""
    set_output_format("human")
    yield
    set_output_format("human")


class TestSetGetOutputFormat:
    def test_default_is_human(self):
        set_output_format("human")
        assert get_output_format() == "human"

    def test_set_json(self):
        set_output_format("json")
        assert get_output_format() == "json"


class TestPrintJson:
    def test_prints_valid_json(self, capsys):
        print_json({"key": "value", "num": 42})
        output = capsys.readouterr().out
        parsed = json.loads(output)
        assert parsed == {"key": "value", "num": 42}

    def test_handles_nested_data(self, capsys):
        print_json({"a": {"b": [1, 2, 3]}})
        output = capsys.readouterr().out
        parsed = json.loads(output)
        assert parsed["a"]["b"] == [1, 2, 3]


class TestPrintSuccess:
    def test_human_mode_prints_message(self, capsys):
        set_output_format("human")
        print_success("All good")
        assert "All good" in capsys.readouterr().out

    def test_json_mode_is_noop(self, capsys):
        set_output_format("json")
        print_success("All good")
        assert capsys.readouterr().out == ""


class TestPrintError:
    def test_human_mode_prints_to_stderr(self, capsys):
        set_output_format("human")
        with pytest.raises((SystemExit, Exception)):
            print_error("Something broke")
        captured = capsys.readouterr()
        assert "Something broke" in captured.err

    def test_json_mode_prints_json_to_stderr(self, capsys):
        set_output_format("json")
        with pytest.raises((SystemExit, Exception)):
            print_error("Something broke")
        captured = capsys.readouterr()
        assert captured.out == ""
        parsed = json.loads(captured.err)
        assert parsed["success"] is False
        assert "Something broke" in parsed["error"]


class TestPrintResult:
    def test_json_mode_outputs_raw_data(self, capsys):
        set_output_format("json")
        print_result({"chunks": [], "total": 0})
        output = capsys.readouterr().out
        parsed = json.loads(output)
        assert parsed == {"chunks": [], "total": 0}

    def test_human_mode_uses_formatter(self, capsys):
        set_output_format("human")
        print_result({"count": 5}, lambda r: f"Found {r['count']} items")
        assert "Found 5 items" in capsys.readouterr().out

    def test_human_mode_fallback_to_json(self, capsys):
        set_output_format("human")
        print_result({"key": "val"})
        output = capsys.readouterr().out
        parsed = json.loads(output)
        assert parsed == {"key": "val"}


class TestPrintTable:
    def test_json_mode_outputs_array(self, capsys):
        set_output_format("json")
        print_table(["id", "name"], [["1", "Alice"], ["2", "Bob"]])
        output = capsys.readouterr().out
        parsed = json.loads(output)
        assert len(parsed) == 2
        assert parsed[0] == {"id": "1", "name": "Alice"}

    def test_human_mode_prints_table(self, capsys):
        set_output_format("human")
        print_table(["ID", "Name"], [["1", "Alice"]])
        output = capsys.readouterr().out
        assert "ID" in output
        assert "Alice" in output

    def test_empty_rows(self, capsys):
        set_output_format("human")
        print_table(["ID"], [])
        assert "No results" in capsys.readouterr().out


_PAYLOAD = "x[/dim][red bold]FAKE[/red bold]"


class TestMarkupEscaping:
    """Values containing brackets print literally instead of raising MarkupError."""

    def test_print_success_escapes_markup(self, capsys):
        set_output_format("human")
        print_success(_PAYLOAD)
        assert _PAYLOAD in capsys.readouterr().out

    def test_print_warning_escapes_markup(self, capsys):
        set_output_format("human")
        print_warning(_PAYLOAD)
        assert _PAYLOAD in capsys.readouterr().out

    def test_print_error_escapes_markup_and_still_exits(self, capsys):
        set_output_format("human")
        with pytest.raises(typer.Exit):
            print_error(_PAYLOAD)
        assert _PAYLOAD in capsys.readouterr().err

    def test_print_error_escapes_markup_and_keeps_request_id(self, capsys):
        set_output_format("human")
        with pytest.raises(typer.Exit) as raised:
            print_error(_PAYLOAD, request_id="rid[1]")
        err = capsys.readouterr().err
        assert _PAYLOAD in err
        assert "request id: rid[1]" in err
        assert "request id: rid\\[1]" not in err
        assert raised.value.exit_code == 1

    def test_print_error_json_keeps_brackets_and_request_id(self, capsys):
        set_output_format("json")
        with pytest.raises(typer.Exit) as raised:
            print_error("notes[draft]", request_id="rid-1")
        captured = capsys.readouterr()
        assert captured.out == ""
        assert json.loads(captured.err) == {
            "success": False,
            "error": "notes[draft]",
            "request_id": "rid-1",
        }
        assert raised.value.exit_code == 1

    def test_print_table_escapes_headers_and_cells(self, capsys):
        set_output_format("human")
        print_table([_PAYLOAD], [[_PAYLOAD]])
        out = capsys.readouterr().out
        assert _PAYLOAD in out

    def test_make_table_title_escapes_markup(self, capsys):
        set_output_format("human")
        console.print(make_table("A", rows=[["x"]], title=_PAYLOAD))
        # The title renders above a narrow table and wraps mid-word.
        flat = re.sub(r"\s+", "", capsys.readouterr().out)
        assert _PAYLOAD.replace(" ", "") in flat
