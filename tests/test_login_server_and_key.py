"""``login`` picks and saves one server, and an API key never reaches error output.

Real requests to local listeners: the HTTP client refuses a bad header only
after it connects, so a mocked client would not show these errors.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

import hydradb_cli.config
import hydradb_cli.output
from hydradb_cli import telemetry
from hydradb_cli.commands import _impl
from hydradb_cli.hydra import HydraDBClientError
from hydradb_cli.main import app

runner = CliRunner()
OLD_KEY = "FAKEKEY-old-aaaaBBBBccccDDDD"
KEY = "FAKEKEY-new-ABCDEFGHIJKLMNOP"
MIDDLE = "ABCDEFG"  # the masked form FAKEKEY-...MNOP does not have it
WIDE = {"COLUMNS": "400"}
AROUND = [pytest.param(KEY + "\r", id="cr"), pytest.param(KEY + "\n", id="lf"), pytest.param(f" {KEY} ", id="space")]
INSIDE = [
    pytest.param(f"FAKEKEY-new-ABCDEFGH{bad}IJKLMNOP", id=name)
    for name, bad in (
        ("space", " "),
        ("cr", "\r"),
        ("lf", "\n"),
        ("esc", "\x1b"),
        ("latin", "\u00e9"),
        ("zwsp", "\u200b"),
    )
]


class Listener:
    """A local API that records the Authorization header of each request."""

    def __init__(self):
        self.auth: list[str] = []
        self.echo = None  # a function of the header: answer 401 with its result as the message
        self.reply = None  # a function of the header: (HTTP status, body) for every request
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _answer(self):
                self.rfile.read(int(self.headers.get("content-length") or 0))
                auth = self.headers.get("Authorization", "")
                outer.auth.append(auth)
                body = {"success": True, "data": {"sources": [], "total": 0}}
                if outer.echo:
                    body = {"error": {"message": outer.echo(auth)}}
                status = 401 if outer.echo else 200
                if outer.reply:
                    status, body = outer.reply(auth)
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = _answer  # noqa: N815 - names http.server calls

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def listeners():
    made = [Listener(), Listener()]
    yield made
    for listener in made:
        listener.close()


@pytest.fixture(autouse=True)
def config_file(tmp_path, monkeypatch, listeners):
    """An empty config folder, no HydraDB variables, and the second listener as the default server."""
    path = tmp_path / ".hydradb" / "config.json"
    path.parent.mkdir()
    monkeypatch.setattr(hydradb_cli.config, "CONFIG_DIR", path.parent)
    monkeypatch.setattr(hydradb_cli.config, "CONFIG_FILE", path)
    monkeypatch.setattr(hydradb_cli.config, "DEFAULT_BASE_URL", listeners[1].url)
    for name in ("API_KEY", "DATABASE", "TENANT_ID", "COLLECTION", "SUB_TENANT_ID", "BASE_URL", "API_URL", "OUTPUT"):
        monkeypatch.delenv(f"HYDRADB_{name}", raising=False)
        monkeypatch.delenv(f"HYDRA_DB_{name}", raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(hydradb_cli.output, "_hidden", set(), raising=False)
    return path


def saved(config_file) -> dict:
    return json.loads(config_file.read_text())


def login(*args, key=KEY):
    return runner.invoke(app, ["login", "--api-key", key, "--database", "d", *args], env=WIDE)


class TestLoginServer:
    @pytest.fixture(autouse=True)
    def earlier_login(self, listeners):
        assert login("--base-url", listeners[0].url, key=OLD_KEY).exit_code == 0
        listeners[0].auth.clear()

    def test_without_the_flag_the_new_key_goes_to_the_default_only(self, listeners, config_file):
        old, default = listeners
        result = login()
        assert result.exit_code == 0
        assert runner.invoke(app, ["list"]).exit_code == 0
        assert old.auth == []
        assert set(default.auth) == {f"Bearer {KEY}"}
        assert saved(config_file)["base_url"] == default.url
        assert f"Server: {default.url}" in result.output
        assert f"--base-url {old.url}" in result.output  # how to keep the earlier server

    def test_json_names_the_server_and_the_change(self, listeners):
        old, default = listeners
        payload = json.loads(login("-o", "json").stdout)
        assert payload["base_url"] == default.url
        assert f"--base-url {old.url}" in payload["base_url_warning"]

    def test_without_a_database_the_server_is_still_replaced(self, listeners, config_file):
        assert runner.invoke(app, ["login", "--api-key", KEY]).exit_code == 0
        assert saved(config_file)["base_url"] == listeners[1].url

    def test_a_refused_key_names_the_server_and_keeps_the_earlier_login(self, listeners, config_file):
        old, default = listeners
        default.echo = lambda auth: "no"
        result = login()
        assert result.exit_code == 1
        assert default.url in result.output and f"--base-url {old.url}" in result.output
        assert saved(config_file)["api_key"] == OLD_KEY
        assert saved(config_file)["base_url"] == old.url

    def test_the_environment_beats_the_default(self, listeners, config_file, monkeypatch):
        old, default = listeners
        monkeypatch.setattr(hydradb_cli.config, "DEFAULT_BASE_URL", "http://127.0.0.1:1")
        monkeypatch.setenv("HYDRADB_BASE_URL", default.url + "/")
        assert login().exit_code == 0
        assert old.auth == [] and default.auth == [f"Bearer {KEY}"]
        assert saved(config_file)["base_url"] == default.url

    def test_the_flag_wins_and_an_overriding_variable_is_named(self, listeners, config_file, monkeypatch):
        old, default = listeners
        monkeypatch.setenv("HYDRADB_BASE_URL", default.url)
        payload = json.loads(login("--base-url", old.url, "-o", "json").stdout)
        assert old.auth == [f"Bearer {KEY}"] and default.auth == []
        assert saved(config_file)["base_url"] == payload["base_url"] == old.url
        assert "unset HYDRADB_BASE_URL" in payload["base_url_warning"]

    def test_the_same_server_gives_no_warning(self, listeners):
        assert "base_url_warning" not in json.loads(login("--base-url", listeners[0].url, "-o", "json").stdout)

    def test_an_empty_flag_is_refused_before_a_request(self, listeners, config_file):
        assert login("--base-url", "").exit_code == 1
        assert listeners[0].auth == listeners[1].auth == []
        assert saved(config_file)["api_key"] == OLD_KEY

    def test_config_set_api_key_keeps_the_server_and_shows_it(self, listeners, config_file):
        result = runner.invoke(app, ["config", "set", "api_key", KEY], env=WIDE)
        assert saved(config_file)["base_url"] == listeners[0].url
        assert listeners[0].url in result.output


COMMANDS = [["list"], ["list", "-o", "json"], ["doctor"], ["doctor", "-o", "json"]]


class TestKeyInput:
    @pytest.fixture(autouse=True)
    def scope(self, monkeypatch):
        monkeypatch.setenv("HYDRADB_DATABASE", "d")

    @pytest.mark.parametrize("bad", AROUND)
    @pytest.mark.parametrize("source", ["env", "alias", "file"])
    def test_whitespace_around_a_key_is_removed(self, bad, source, listeners, config_file, monkeypatch):
        if source == "file":
            config_file.write_text(json.dumps({"api_key": bad}))
        else:
            monkeypatch.setenv("HYDRADB_API_KEY" if source == "env" else "HYDRA_DB_API_KEY", bad)
        for command in COMMANDS:
            result = runner.invoke(app, command, env=WIDE)
            assert result.exit_code == 0, result.output
            assert MIDDLE not in result.output
        assert set(listeners[1].auth) == {f"Bearer {KEY}"}

    @pytest.mark.parametrize("bad", INSIDE)
    @pytest.mark.parametrize("source", ["env", "file"])
    def test_a_broken_key_is_refused_and_not_shown(self, bad, source, listeners, config_file, monkeypatch):
        if source == "file":
            config_file.write_text(json.dumps({"api_key": bad}))
        else:
            monkeypatch.setenv("HYDRADB_API_KEY", bad)
        for command in COMMANDS:
            result = runner.invoke(app, command, env=WIDE)
            assert result.exit_code == 1
            assert "Copy the key again" in result.output
            assert MIDDLE not in result.output and "IJKLMNOP" not in result.output
        assert listeners[1].auth == []

    @pytest.mark.parametrize("command", [["login", "--api-key"], ["config", "set", "api_key"]], ids=["login", "config"])
    def test_only_a_clean_key_is_saved(self, command, config_file):
        for bad in (KEY + "\r", KEY + "\n", f" {KEY} "):
            assert runner.invoke(app, [*command, bad]).exit_code == 0
            assert saved(config_file)["api_key"] == KEY
        before = config_file.read_text()
        for bad in (p.values[0] for p in INSIDE):
            result = runner.invoke(app, [*command, bad], env=WIDE)
            assert result.exit_code == 1 and MIDDLE not in result.output
        assert config_file.read_text() == before

    def test_the_prompt_is_cleaned_too(self, config_file, monkeypatch):
        terminal = SimpleNamespace(stdin=SimpleNamespace(isatty=lambda: True))
        monkeypatch.setattr("hydradb_cli.commands.auth.sys", terminal)
        monkeypatch.setattr("hydradb_cli.commands.auth.typer.prompt", lambda *a, **k: f"{KEY} \r")
        assert runner.invoke(app, ["login"]).exit_code == 0
        assert saved(config_file)["api_key"] == KEY

    def test_telemetry_reads_the_same_key(self, monkeypatch):
        monkeypatch.setattr(telemetry, "_install_id", lambda: "an-install")
        monkeypatch.setenv("HYDRADB_API_KEY", KEY)
        clean = telemetry._current_binding()
        monkeypatch.setenv("HYDRADB_API_KEY", KEY + "\r")
        assert telemetry._current_binding() == clean

    def test_a_blank_key_is_no_key(self, config_file, monkeypatch):
        monkeypatch.setenv("HYDRADB_API_KEY", " \r")
        assert json.loads(runner.invoke(app, ["config", "show", "-o", "json"]).stdout)["api_key_source"] == "none"
        assert "No API key configured" in runner.invoke(app, ["list"], env=WIDE).output


class TestKeyInErrorText:
    """A server or a library can quote the key back."""

    # A backslash and a quote make repr, bytes and JSON escapes differ from the raw key.
    ODD_KEY = "FAKEKEY-new-ABCDEFG\\HIJ'K\"LMNOP"

    @pytest.mark.parametrize("command", COMMANDS)
    @pytest.mark.parametrize("key", [KEY, ODD_KEY], ids=["plain", "odd"])
    @pytest.mark.parametrize("form", [str, repr, lambda auth: repr(auth.encode()), json.dumps], ids=list("srbj"))
    def test_an_echoed_key_is_removed(self, command, key, form, listeners, monkeypatch):
        listeners[1].echo = form
        monkeypatch.setenv("HYDRADB_API_KEY", key)
        monkeypatch.setenv("HYDRADB_DATABASE", "d")
        result = runner.invoke(app, command, env=WIDE)
        assert result.exit_code == 1
        assert "***" in result.output
        assert MIDDLE not in result.output

    def test_a_failed_file_upload_does_not_show_the_key(self, monkeypatch):
        monkeypatch.setenv("HYDRADB_API_KEY", KEY)
        hydradb_cli.config.get_api_key()
        assert MIDDLE not in _impl._api_error_message(HydraDBClientError(400, f"bad header b'Bearer {KEY}'"))

    @pytest.mark.parametrize("fmt", [[], ["-o", "json"]], ids=["human", "json"])
    @pytest.mark.parametrize("what", ["text", "file"])
    def test_the_error_of_one_ingested_item_does_not_show_the_key(self, what, fmt, listeners, monkeypatch, tmp_path):
        def reply(auth):
            item = {"source_id": "i1", "id": "i1", "status": "failed", "error": f"refused {auth}", "request_id": auth}
            return 200, {"success": True, "data": {"success_count": 0, "failed_count": 1, "results": [item]}}

        listeners[1].reply = reply
        monkeypatch.setenv("HYDRADB_API_KEY", KEY)
        monkeypatch.setenv("HYDRADB_DATABASE", "d")
        (tmp_path / "a.txt").write_text("hello")
        args = ["--text", "hello"] if what == "text" else [str(tmp_path / "a.txt")]
        result = runner.invoke(app, [*fmt, "ingest", *args], env=WIDE)
        assert result.exit_code == 1, result.output
        assert "refused" in result.output and "***" in result.output
        assert MIDDLE not in result.output

    @pytest.mark.parametrize("fmt", [[], ["-o", "json"]], ids=["human", "json"])
    def test_a_request_id_does_not_show_the_key(self, fmt, listeners, monkeypatch):
        listeners[1].reply = lambda auth: (400, {"error": {"message": "no"}, "meta": {"request_id": f"r-{auth}"}})
        monkeypatch.setenv("HYDRADB_API_KEY", KEY)
        result = runner.invoke(app, [*fmt, "list", "--database", "d"], env=WIDE)
        assert result.exit_code == 1
        assert "r-Bearer ***" in result.output
        assert MIDDLE not in result.output

    def test_content_that_holds_the_key_is_not_changed(self):
        hydradb_cli.output.hide_secret(KEY)
        data = {"content": KEY, "results": [{"title": KEY, "error": {"why": [KEY]}}]}
        assert hydradb_cli.output.redact_errors(data) == {
            "content": KEY,
            "results": [{"title": KEY, "error": {"why": ["***"]}}],
        }

    def test_a_crash_does_not_print_local_variables(self):
        assert app.pretty_exceptions_show_locals is False


def _saved() -> dict:
    return saved(hydradb_cli.config.CONFIG_FILE)


def _login(*args):
    """A login with no ``--database``, unlike :func:`login`."""
    result = runner.invoke(app, ["login", *args], env=WIDE)
    assert result.exit_code == 0, result.output
    return result


@pytest.mark.parametrize(
    ("flags", "database", "collection"),
    [((), None, None), (("--database", "docs"), "docs", None), (("--collection", "new"), None, "new")],
)
def test_a_server_change_drops_the_scope_of_the_earlier_login(listeners, flags, database, collection):
    old, new = listeners
    _login("--api-key", OLD_KEY, "--base-url", old.url, "--database", "d1", "--collection", "staging")
    result = _login("-o", "json", "--api-key", KEY, "--base-url", new.url, *flags)
    after = _saved()
    assert (after.get("database"), after.get("tenant_id")) == (database, database)
    assert (after.get("collection"), after.get("sub_tenant_id")) == (collection, collection)
    assert "were removed" in json.loads(result.output)["scope_warning"]


def test_a_login_to_the_same_server_keeps_the_scope(listeners):
    old, _ = listeners
    _login("--api-key", OLD_KEY, "--base-url", old.url, "--database", "d1", "--collection", "staging")
    result = _login("-o", "json", "--api-key", KEY, "--base-url", old.url + "/")
    assert (_saved()["database"], _saved()["collection"]) == ("d1", "staging")
    assert "scope_warning" not in json.loads(result.output)


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        ("https://api.example.com", "https://API.example.com:443/", True),
        ("http://h:80/v1", "http://u:p@h/v1/", True),
        ("https://h", "http://h", False),
        ("https://h", "https://h:8443", False),
        ("https://h/a", "https://h/b", False),
        ("https://h", "https://h2", False),
        ("https://h:bad", "https://h", False),
    ],
)
def test_same_server(a, b, same):
    assert hydradb_cli.config.same_server(a, b) is same


def test_another_spelling_of_the_same_server_keeps_the_scope(listeners):
    old, _ = listeners
    _login("--api-key", OLD_KEY, "--base-url", old.url, "--database", "d1", "--collection", "staging")
    result = _login("-o", "json", "--api-key", KEY, "--base-url", old.url.replace("http://", "HTTP://"))
    assert (_saved()["database"], _saved()["collection"]) == ("d1", "staging")
    assert "scope_warning" not in json.loads(result.output)


def test_login_warns_when_only_the_credentials_of_the_environment_server_differ(listeners, monkeypatch):
    old, _ = listeners
    monkeypatch.setenv("HYDRADB_BASE_URL", old.url.replace("//", "//me:secret@"))
    result = _login("-o", "json", "--api-key", KEY, "--base-url", old.url)
    assert "HYDRADB_BASE_URL" in json.loads(result.output)["base_url_warning"]
    assert "secret" not in result.output


def test_the_first_login_uses_what_config_set_chose(listeners):
    old, _ = listeners
    for key, value in (("base_url", old.url), ("database", "d1")):
        assert runner.invoke(app, ["config", "set", key, value]).exit_code == 0
    result = _login("-o", "json", "--api-key", KEY)
    assert json.loads(result.output)["base_url"] == old.url
    assert (_saved()["base_url"], _saved()["database"]) == (old.url, "d1")


@pytest.mark.parametrize("value", ["/", " // ", " "])
def test_a_base_url_that_names_no_server_is_refused(listeners, value):
    old, _ = listeners
    _login("--api-key", OLD_KEY, "--base-url", old.url)
    result = runner.invoke(app, ["login", "--api-key", KEY, "--database", "d", "--base-url", value])
    assert result.exit_code == 1
    assert not any(KEY in auth for auth in old.auth)
    assert _saved()["api_key"] == OLD_KEY


def test_a_stray_line_end_in_the_environment_server_is_removed(listeners, monkeypatch):
    old, _ = listeners
    monkeypatch.setenv("HYDRADB_BASE_URL", old.url + "/\r")
    result = _login("-o", "json", "--api-key", KEY, "--database", "d")
    assert json.loads(result.output)["base_url"] == old.url
    assert old.auth == [f"Bearer {KEY}"]


def test_a_blank_key_variable_does_not_hide_the_old_name(listeners, monkeypatch):
    monkeypatch.setenv("HYDRADB_API_KEY", " \r")
    monkeypatch.setenv("HYDRA_DB_API_KEY", KEY)
    assert hydradb_cli.config.get_api_key() == KEY
    monkeypatch.setenv("HYDRA_DB_API_KEY", KEY + "\u00e9")
    result = runner.invoke(app, ["list", "--database", "d"])
    assert result.exit_code == 1
    assert "HYDRA_DB_API_KEY" in result.output
    assert MIDDLE not in result.output


def test_login_warns_when_the_environment_key_wins(listeners, monkeypatch):
    old, _ = listeners
    monkeypatch.setenv("HYDRADB_API_KEY", OLD_KEY)
    result = _login("-o", "json", "--api-key", KEY, "--base-url", old.url)
    warning = json.loads(result.output)["api_key_warning"]
    assert "HYDRADB_API_KEY" in warning and old.url in warning
    assert OLD_KEY not in result.output
    monkeypatch.setenv("HYDRADB_API_KEY", KEY + "\n")
    assert "api_key_warning" not in json.loads(_login("-o", "json", "--api-key", KEY, "--base-url", old.url).output)


@pytest.mark.parametrize("fmt", [(), ("-o", "json")])
def test_credentials_in_a_server_url_are_not_shown(listeners, fmt):
    secret = "http://me:pa@ss@127.0.0.1:9"
    outputs = [
        _login(*fmt, "--api-key", OLD_KEY, "--base-url", secret).output,
        runner.invoke(app, [*fmt, "config", "set", "api_key", OLD_KEY], env=WIDE).output,
        _login(*fmt, "--api-key", KEY).output,
    ]
    assert _saved()["base_url"] == hydradb_cli.config.DEFAULT_BASE_URL
    for output in outputs:
        assert "//***@127.0.0.1:9" in output
        assert "pa@ss" not in output and "me:" not in output
