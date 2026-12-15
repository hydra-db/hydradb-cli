"""CLI telemetry (ENG-6009): what reaches PostHog's transport, and when nothing does.

Each test drives the real command tree through ``CliRunner`` with the release
build's embedded key stood in by ``phc_test_key``, and records what reaches
``httpx.post`` from the telemetry module.
"""

import json
import platform
import threading
import time
import uuid
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from typer.testing import CliRunner

import hydradb_cli.config
from hydradb_cli import __version__, _posthog_key, telemetry
from hydradb_cli.hydra import HydraDBClientError
from hydradb_cli.main import app
from hydradb_cli.utils.common import get_wrapper

runner = CliRunner()

KEY = "phc_test_key"
API_KEY = "sk-live-telemetry-test-0123456789"
_ENV = ("DO_NOT_TRACK", "HYDRADB_TELEMETRY", "CI", "HYDRADB_API_KEY", "HYDRADB_DATABASE", "HYDRADB_BASE_URL")


@pytest.fixture
def posts(tmp_path, monkeypatch):
    """Every ``httpx.post`` telemetry makes, as ``(url, json, timeout)``, after the sends finish."""
    config_dir = tmp_path / ".hydradb"
    monkeypatch.setattr("hydradb_cli.config.CONFIG_DIR", config_dir)
    monkeypatch.setattr("hydradb_cli.config.CONFIG_FILE", config_dir / "config.json")
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(_posthog_key, "POSTHOG_KEY", KEY)
    calls: list[tuple] = []

    def post(url, *, json, timeout):
        calls.append((url, json, timeout))
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(telemetry, "httpx", SimpleNamespace(post=post))
    telemetry.flush()

    def sent() -> list[tuple]:
        telemetry.flush()
        return calls

    return sent


def _state() -> dict:
    return json.loads((hydradb_cli.config.CONFIG_DIR / "telemetry.json").read_text())


def _properties(**extra) -> dict:
    return {
        "$lib": "hydradb-cli",
        "$lib_version": __version__,
        "$process_person_profile": False,
        "$geoip_disable": True,
        "schema_version": 1,
        "surface": "cli",
        "source_surface": "cli",
        "client": "cli",
        "client_name": "hydradb-cli",
        "client_version": __version__,
        "app_env": "production",
        "os": platform.system().lower(),
        "python_version": platform.python_version(),
        "is_ci": False,
        **extra,
    }


def _events(calls: list[tuple]) -> list[dict]:
    """The events posted, after checking the request around each one and its generated fields.

    A command sends its events in one request, in the order they happened.
    """
    events = []
    for url, body, timeout in calls:
        assert url == "https://us.i.posthog.com/batch/"
        assert timeout == 1.0
        assert body["api_key"] == KEY and body["batch"]
        for sent in body["batch"]:
            event = dict(sent)
            uuid.UUID(event.pop("uuid"))
            assert datetime.fromisoformat(event.pop("timestamp")).tzinfo is not None
            events.append(event)
    return events


def _auth():
    hydradb_cli.config.save_config(api_key=API_KEY, database="db1")


class TestFirstRun:
    @pytest.mark.parametrize(
        "first_command",
        [
            pytest.param(["--version"], id="version"),
            pytest.param(["--help"], id="help"),
            pytest.param(["list", "--bogus"], id="failed-command"),
            pytest.param(["login", "--api-key", API_KEY], id="login"),
        ],
    )
    def test_first_run_prints_the_notice_and_sends_nothing(self, posts, first_command):
        result = runner.invoke(app, first_command)

        assert telemetry.NOTICE in result.stderr
        assert telemetry.FIRST_RUN_NOTE in result.stderr
        assert posts() == []
        assert _state()["install_id"]

    def test_first_version_keeps_stdout_to_the_version(self, posts):
        result = runner.invoke(app, ["--version"])

        assert result.exit_code == 0
        # The curl installer reads the version from stdout; the notice must not touch it.
        assert result.stdout == f"/// hydradb-cli {__version__}\n"

    def test_the_next_command_sends_cli_installed_once_with_its_events(self, posts):
        runner.invoke(app, ["--version"])
        again = runner.invoke(app, ["list", "--bogus"])
        third = runner.invoke(app, ["list", "--bogus"])

        assert telemetry.NOTICE not in again.stderr and telemetry.NOTICE not in third.stderr
        install_id = _state()["install_id"]
        assert _events(posts()) == [
            {"event": "cli_installed", "distinct_id": install_id, "properties": _properties()},
            {
                "event": "cli_command_failed",
                "distinct_id": install_id,
                "properties": _properties(command="list", error_class="usage_error"),
            },
            {
                "event": "cli_command_failed",
                "distinct_id": install_id,
                "properties": _properties(command="list", error_class="usage_error"),
            },
        ]

    @pytest.mark.parametrize(
        "args",
        [
            pytest.param(["--version"], id="version"),
            pytest.param(["-v"], id="v"),
            pytest.param(["--help"], id="help"),
            pytest.param([], id="no-args"),
            pytest.param(["database", "create", "--help"], id="command-help"),
            pytest.param(["--version", "list"], id="version-before-a-command"),
            pytest.param(["-o", "json", "list", "--help"], id="help-after-a-root-option"),
        ],
    )
    def test_version_and_help_never_send(self, posts, args):
        runner.invoke(app, ["--version"])
        result = runner.invoke(app, args)

        assert telemetry.NOTICE not in result.stderr
        assert posts() == []
        assert (hydradb_cli.config.CONFIG_DIR / "telemetry-install-pending").exists()

    def test_help_as_an_option_value_is_a_real_command(self, posts):
        runner.invoke(app, ["--version"])
        result = runner.invoke(app, ["login", "--api-key", "--help"])

        assert result.exit_code == 0
        assert [e["event"] for e in _events(posts())] == ["cli_installed", "cli_logged_in"]

    def test_the_notice_is_shown_before_the_install_id_exists(self, posts, monkeypatch):
        # A command finding an install id may send at once, so the notice must come first.
        order: list[str] = []
        real_notice, real_create = telemetry._show_notice, telemetry._create_install_id
        monkeypatch.setattr(telemetry, "_show_notice", lambda: (order.append("notice"), real_notice()))
        monkeypatch.setattr(telemetry, "_create_install_id", lambda: (order.append("install_id"), real_create())[1])

        runner.invoke(app, ["--version"])

        assert order == ["notice", "install_id"]
        assert (hydradb_cli.config.CONFIG_DIR / "telemetry-install-pending").exists()

    def test_an_install_from_an_older_version_does_not_count_again(self, posts):
        # An older CLI created the install id and sent cli_installed on its first run.
        hydradb_cli.config.CONFIG_DIR.mkdir(parents=True)
        install_id = str(uuid.uuid4())
        (hydradb_cli.config.CONFIG_DIR / "telemetry.json").write_text(json.dumps({"install_id": install_id}))

        result = runner.invoke(app, ["list", "--bogus"])

        assert telemetry.NOTICE not in result.stderr
        assert [e["event"] for e in _events(posts())] == ["cli_command_failed"]

    @pytest.mark.parametrize(
        "opt_out",
        [
            pytest.param(["telemetry", "disable"], id="telemetry-disable"),
            pytest.param("HYDRADB_TELEMETRY", id="env"),
            pytest.param("DO_NOT_TRACK", id="do-not-track"),
        ],
    )
    def test_opting_out_after_the_notice_sends_nothing_ever(self, posts, monkeypatch, opt_out):
        first = runner.invoke(app, ["--version"])
        assert telemetry.NOTICE in first.stderr
        if isinstance(opt_out, list):
            assert runner.invoke(app, opt_out).exit_code == 0
        else:
            monkeypatch.setenv(opt_out, "0" if opt_out == "HYDRADB_TELEMETRY" else "1")

        runner.invoke(app, ["login", "--api-key", API_KEY])
        runner.invoke(app, ["list", "--bogus"])

        assert posts() == []

    def test_telemetry_disable_as_the_first_command_sends_nothing(self, posts):
        result = runner.invoke(app, ["telemetry", "disable"])
        runner.invoke(app, ["--version"])

        assert result.exit_code == 0
        assert telemetry.NOTICE not in result.stderr
        assert posts() == []
        assert (hydradb_cli.config.CONFIG_DIR / "telemetry-disabled").exists()
        assert not (hydradb_cli.config.CONFIG_DIR / "telemetry.json").exists()

    def test_unwritable_state_sends_nothing_rather_than_an_install_every_run(self, posts):
        hydradb_cli.config.CONFIG_DIR.parent.mkdir(parents=True, exist_ok=True)
        hydradb_cli.config.CONFIG_DIR.write_text("a file where the directory should be")

        result = runner.invoke(app, ["--version"])

        assert result.exit_code == 0
        assert telemetry.NOTICE not in result.stderr
        assert posts() == []


class TestOptOut:
    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("DO_NOT_TRACK", "1"),
            ("HYDRADB_TELEMETRY", "0"),
            ("HYDRADB_TELEMETRY", "false"),
            ("HYDRADB_TELEMETRY", "off"),
        ],
    )
    def test_env_opt_out_sends_nothing_and_writes_nothing(self, posts, monkeypatch, name, value):
        monkeypatch.setenv(name, value)

        first = runner.invoke(app, ["--version"])
        login = runner.invoke(app, ["login", "--api-key", API_KEY])
        failed = runner.invoke(app, ["list", "--bogus"])

        assert (first.exit_code, login.exit_code, failed.exit_code) == (0, 0, 2)
        assert telemetry.NOTICE not in first.stderr
        assert posts() == []
        assert not (hydradb_cli.config.CONFIG_DIR / "telemetry.json").exists()

    def test_telemetry_disable_persists_across_runs(self, posts):
        runner.invoke(app, ["--version"])
        assert runner.invoke(app, ["telemetry", "disable"]).exit_code == 0
        posts().clear()

        runner.invoke(app, ["login", "--api-key", API_KEY])
        runner.invoke(app, ["list", "--bogus"])

        assert posts() == []
        status = json.loads(runner.invoke(app, ["-o", "json", "telemetry", "status"]).stdout)
        assert status == {
            "enabled": False,
            "reason": "turned off with 'hydradb telemetry disable'",
            "install_id": _state()["install_id"],
        }

    def test_telemetry_enable_sends_again(self, posts):
        runner.invoke(app, ["telemetry", "disable"])
        runner.invoke(app, ["telemetry", "enable"])
        runner.invoke(app, ["--version"])
        runner.invoke(app, ["list", "--bogus"])

        assert [e["event"] for e in _events(posts())] == ["cli_installed", "cli_command_failed"]

    def test_enable_does_not_override_do_not_track(self, posts, monkeypatch):
        monkeypatch.setenv("DO_NOT_TRACK", "1")
        result = runner.invoke(app, ["-o", "json", "telemetry", "enable"])

        assert json.loads(result.stdout) == {"enabled": False, "reason": "DO_NOT_TRACK=1 is set", "install_id": None}
        runner.invoke(app, ["--version"])
        assert posts() == []

    def test_a_build_without_the_key_sends_nothing(self, posts, monkeypatch):
        monkeypatch.setattr(_posthog_key, "POSTHOG_KEY", "")

        result = runner.invoke(app, ["--version"])
        runner.invoke(app, ["list", "--bogus"])

        assert telemetry.NOTICE not in result.stderr
        assert posts() == []
        assert not (hydradb_cli.config.CONFIG_DIR / "telemetry.json").exists()
        status = json.loads(runner.invoke(app, ["-o", "json", "telemetry", "status"]).stdout)
        assert status["enabled"] is False and "no PostHog key" in status["reason"]


class TestEvents:
    def test_login_sends_cli_logged_in_without_the_key(self, posts):
        runner.invoke(app, ["--version"])
        w = MagicMock()
        w.databases.readiness.return_value = {}
        with patch("hydradb_cli.commands.auth.build_wrapper", return_value=w):
            result = runner.invoke(app, ["login", "--api-key", API_KEY, "--database", "db1"])

        assert result.exit_code == 0
        calls = posts()
        assert _events(calls)[1] == {
            "event": "cli_logged_in",
            "distinct_id": _state()["install_id"],
            "properties": _properties(validation="valid"),
        }
        # The database name as a whole JSON value: random UUIDs in the payload can contain "db1".
        assert API_KEY not in json.dumps(calls) and json.dumps("db1") not in json.dumps(calls)

    def test_login_without_a_database_is_not_validated(self, posts):
        runner.invoke(app, ["--version"])
        runner.invoke(app, ["login", "--api-key", API_KEY])

        assert _events(posts())[1]["properties"] == _properties(validation="skipped")

    def test_a_local_error_sends_its_class_and_command_never_the_message(self, posts):
        runner.invoke(app, ["--version"])
        result = runner.invoke(app, ["database", "list"])

        assert result.exit_code == 1 and "No API key configured" in result.stderr
        assert _events(posts())[1] == {
            "event": "cli_command_failed",
            "distinct_id": _state()["install_id"],
            "properties": _properties(command="database list", error_class="missing_api_key"),
        }

    def test_an_api_error_sends_its_status_and_not_the_server_message(self, posts):
        _auth()
        runner.invoke(app, ["--version"])
        w = MagicMock()
        w.context.inspect.side_effect = HydraDBClientError(404, "customer-secret-title not found", "req_1")
        with patch("hydradb_cli.commands._impl.get_wrapper", return_value=w):
            result = runner.invoke(app, ["-o", "json", "inspect", "doc-1"])

        assert result.exit_code == 1
        calls = posts()
        assert _events(calls)[1]["properties"] == _properties(
            command="inspect", error_class="api_error", http_status=404
        )
        assert "customer-secret-title" not in json.dumps(calls) and "doc-1" not in json.dumps(calls)

    def test_a_usage_error_names_the_nested_command_only(self, posts):
        runner.invoke(app, ["--version"])
        result = runner.invoke(app, ["database", "create", "my-private-db", "--no-such-flag", "x"])

        assert result.exit_code == 2
        calls = posts()
        assert _events(calls)[1]["properties"] == _properties(command="database create", error_class="usage_error")
        assert "my-private-db" not in json.dumps(calls)

    def test_a_crash_sends_the_exception_type_not_its_text(self, posts):
        _auth()
        runner.invoke(app, ["--version"])
        w = MagicMock()
        w.context.inspect.side_effect = KeyError("customer text")
        with patch("hydradb_cli.commands._impl.get_wrapper", return_value=w):
            result = runner.invoke(app, ["inspect", "doc-1", "-o", "json"])

        assert isinstance(result.exception, KeyError)
        calls = posts()
        assert _events(calls)[1]["properties"] == _properties(
            command="inspect", error_class="unhandled_exception", exception_type="KeyError"
        )
        assert "customer text" not in json.dumps(calls)

    def test_a_chosen_exit_code_is_not_a_failure(self, posts):
        _auth()
        runner.invoke(app, ["--version"])
        w = MagicMock()
        w.databases.readiness.return_value = {"infra": {"ready_for_ingestion": False}}
        with patch("hydradb_cli.commands._impl.get_wrapper", return_value=w):
            result = runner.invoke(app, ["database", "readiness"])

        assert result.exit_code == 3
        assert [e["event"] for e in _events(posts())] == ["cli_installed"]

    @pytest.mark.parametrize(
        ("base_url", "app_env"),
        [
            ("http://localhost:8080", "development"),
            ("https://api.staging.hydradb.com", "staging"),
        ],
    )
    def test_app_env_follows_the_api_the_cli_talks_to(self, posts, monkeypatch, base_url, app_env):
        monkeypatch.setenv("HYDRADB_BASE_URL", base_url)
        runner.invoke(app, ["--version"])
        runner.invoke(app, ["list", "--bogus"])

        assert _events(posts())[0]["properties"]["app_env"] == app_env

    def test_a_customer_hosted_api_sends_nothing(self, posts, monkeypatch):
        monkeypatch.setenv("HYDRADB_BASE_URL", "https://hydra.customer.example")

        result = runner.invoke(app, ["--version"])
        runner.invoke(app, ["list", "--bogus"])

        assert telemetry.NOTICE not in result.stderr
        assert posts() == []
        status = json.loads(runner.invoke(app, ["-o", "json", "telemetry", "status"]).stdout)
        assert status["enabled"] is False and "customer-hosted" in status["reason"]

    @pytest.mark.parametrize(
        "first_command",
        [
            pytest.param(["login", "--api-key", API_KEY, "--base-url", "https://hydra.customer.example"], id="login"),
            pytest.param(["config", "set", "base_url", "https://hydra.customer.example"], id="config-set"),
        ],
    )
    def test_a_first_command_that_points_at_a_customer_hosted_api_sends_nothing(self, posts, first_command):
        result = runner.invoke(app, first_command)

        assert result.exit_code == 0
        assert telemetry.NOTICE not in result.stderr
        assert posts() == []
        assert not (hydradb_cli.config.CONFIG_DIR / "telemetry.json").exists()

    def test_two_first_runs_at_once_count_one_install(self, posts, monkeypatch):
        real_create = telemetry._create_install_id

        def other_run_wins():
            # Another first run creates the install id after this one saw none.
            real_create()
            return real_create()

        monkeypatch.setattr(telemetry, "_create_install_id", other_run_wins)
        runner.invoke(app, ["--version"])

        # The losing run sends nothing and makes no marker: only the winner's marker counts the install.
        assert posts() == []
        assert not (hydradb_cli.config.CONFIG_DIR / "telemetry-install-pending").exists()


class TestNeverBlocks:
    def test_a_failing_transport_does_not_fail_the_command(self, posts, monkeypatch):
        def refuse(url, **kwargs):
            raise httpx.ConnectError("offline")

        monkeypatch.setattr(telemetry, "httpx", SimpleNamespace(post=refuse))
        result = runner.invoke(app, ["login", "--api-key", API_KEY])

        assert result.exit_code == 0 and "Logged in" in result.stdout

    def test_a_hanging_transport_neither_delays_the_command_nor_holds_exit(self, posts, monkeypatch):
        release = threading.Event()
        monkeypatch.setattr(telemetry, "httpx", SimpleNamespace(post=lambda url, **kwargs: release.wait(10)))
        try:
            started = time.monotonic()
            result = runner.invoke(app, ["login", "--api-key", API_KEY])
            command_seconds = time.monotonic() - started
            started = time.monotonic()
            telemetry.flush(timeout=0.2)
            flush_seconds = time.monotonic() - started
        finally:
            release.set()

        assert result.exit_code == 0 and "Logged in" in result.stdout
        assert command_seconds < 0.5
        assert flush_seconds < 0.5


class TestApiRequests:
    @pytest.fixture
    def api(self, posts, monkeypatch):
        """Requests the CLI sends to the API, answered with the workspace id header."""
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={"success": True, "data": {"providers": []}, "meta": {}},
                headers={"X-HydraDB-Workspace-Id": "ws_abc123"},
                request=request,
            )

        real_client = httpx.Client
        monkeypatch.setattr(
            "hydradb_cli.hydra.client.httpx.Client",
            lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
        )
        monkeypatch.setattr(
            "hydradb_cli.hydra.client.httpx.get",
            lambda url, *, headers, params, timeout: handler(httpx.Request("GET", url, headers=headers, params=params)),
        )
        _auth()
        return requests

    def test_every_request_names_the_cli_and_keeps_the_sdk_headers(self, api):
        w = get_wrapper()
        w.databases.list()
        w.connectors.providers()

        sdk, raw = api
        assert sdk.headers["X-HydraDB-Client"] == f"hydradb-cli/{__version__}"
        assert sdk.headers["X-Fern-Language"] == "Python"
        assert sdk.headers["API-Version"] == "2"
        assert sdk.headers["Authorization"] == f"Bearer {API_KEY}"
        assert raw.headers["X-HydraDB-Client"] == f"hydradb-cli/{__version__}"
        assert raw.headers["Authorization"] == f"Bearer {API_KEY}"

    def test_events_carry_the_workspace_the_api_named_until_logout(self, api, posts):
        runner.invoke(app, ["--version"])
        get_wrapper().databases.list()
        runner.invoke(app, ["list", "--bogus"])
        runner.invoke(app, ["logout"])
        runner.invoke(app, ["list", "--bogus"])

        failures = [e["properties"] for e in _events(posts()) if e["event"] == "cli_command_failed"]
        assert failures[0]["workspace_id"] == "ws_abc123"
        assert failures[0]["$groups"] == {"workspace": "ws_abc123"}
        assert "workspace_id" not in failures[1] and "$groups" not in failures[1]

    def test_a_first_login_keeps_the_workspace_the_api_named(self, api, posts):
        result = runner.invoke(app, ["login", "--api-key", API_KEY, "--database", "db1"])
        runner.invoke(app, ["list", "--bogus"])

        assert result.exit_code == 0
        # The first run (the login) shows the notice and sends nothing; the workspace is kept for later events.
        events = _events(posts())
        assert [e["event"] for e in events] == ["cli_installed", "cli_command_failed"]
        for event in events:
            assert event["properties"]["workspace_id"] == "ws_abc123"
            assert event["properties"]["$groups"] == {"workspace": "ws_abc123"}

    @pytest.mark.parametrize(
        "switch",
        [
            pytest.param(["config", "set", "api_key", "sk-live-another-key-9876543210"], id="config-set-api-key"),
            pytest.param("env-api-key", id="env-api-key"),
            pytest.param("env-base-url", id="env-base-url"),
        ],
    )
    def test_a_new_key_or_api_drops_the_workspace_until_the_api_names_one(self, api, posts, monkeypatch, switch):
        runner.invoke(app, ["--version"])
        get_wrapper().databases.list()
        if switch == "env-api-key":
            monkeypatch.setenv("HYDRADB_API_KEY", "sk-live-another-key-9876543210")
        elif switch == "env-base-url":
            monkeypatch.setenv("HYDRADB_BASE_URL", "https://api.staging.hydradb.com")
        else:
            assert runner.invoke(app, switch).exit_code == 0
        runner.invoke(app, ["list", "--bogus"])
        get_wrapper().databases.list()
        runner.invoke(app, ["list", "--bogus"])

        failures = [e["properties"] for e in _events(posts()) if e["event"] == "cli_command_failed"]
        assert "workspace_id" not in failures[0] and "$groups" not in failures[0]
        assert failures[1]["workspace_id"] == "ws_abc123"
        account = (hydradb_cli.config.CONFIG_DIR / "telemetry-account.json").read_text()
        assert "sk-live" not in account

    def test_a_response_during_telemetry_disable_cannot_turn_it_back_on(self, api, posts, monkeypatch):
        runner.invoke(app, ["--version"])
        real_binding = telemetry._binding

        def disable_meanwhile(api_key, origin):
            # `hydradb telemetry disable` runs after the hook checked that telemetry was on.
            assert runner.invoke(app, ["telemetry", "disable"]).exit_code == 0
            return real_binding(api_key, origin)

        monkeypatch.setattr(telemetry, "_binding", disable_meanwhile)
        get_wrapper().databases.list()
        monkeypatch.setattr(telemetry, "_binding", real_binding)
        posts().clear()
        runner.invoke(app, ["list", "--bogus"])

        assert posts() == []
        status = json.loads(runner.invoke(app, ["-o", "json", "telemetry", "status"]).stdout)
        assert status["enabled"] is False


class TestSanitizer:
    """The shared vectors: hydradb-mcp tests/sanitize.test.ts and the dashboard's sanitizeAnalytics tests."""

    def test_removes_secret_properties_recursively_and_scrubs_all_three_analytics_urls(self):
        properties = telemetry.sanitize(
            {
                "token": "project-key",
                "api_key": "api-secret",
                "$current_url": "https://dashboard.hydradb.com/verify-signin?TOKEN=magic&email=customer@example.com#secret",
                "$referrer": "https://dashboard.hydradb.com/oauth/authorize?state=secret&code_challenge=secret",
                "$set_once": {
                    "$initial_current_url": "https://dashboard.hydradb.com/context?db=customer&collection=medical&utm_source=partner",
                },
                "nested": [
                    {"Authorization": "Bearer auth", "Password": "password", "clientSecret": "secret", "count": 1}
                ],
            }
        )

        assert properties == {
            "$current_url": "https://dashboard.hydradb.com/verify-signin",
            "$referrer": "https://dashboard.hydradb.com/oauth/authorize",
            "$set_once": {"$initial_current_url": "https://dashboard.hydradb.com/context?utm_source=partner"},
            "nested": [{"count": 1}],
        }

    def test_removes_url_credentials_and_fragments_from_replay_network_metadata(self):
        assert (
            telemetry.sanitize_url("https://user:password@dashboard.hydradb.com/upgrade?session_id=cs_test#fragment")
            == "https://dashboard.hydradb.com/upgrade"
        )

    def test_keeps_the_mcp_attribution_properties_and_a_property_named_proto_as_data(self):
        properties = telemetry.sanitize(
            json.loads(
                '{"api_key_id":"hk_live_abc","workspace_id":"ws1","$groups":{"workspace":"ws1"},"__proto__":{"x":1}}'
            )
        )

        assert (
            json.dumps(properties, separators=(",", ":"))
            == '{"api_key_id":"hk_live_abc","workspace_id":"ws1","$groups":{"workspace":"ws1"},"__proto__":{"x":1}}'
        )
