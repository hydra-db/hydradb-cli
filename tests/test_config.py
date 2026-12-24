"""Tests for hydradb_cli.config module."""

import json
import locale
import os
import sys

import pytest
import typer

import hydradb_cli.config
import hydradb_cli.output
from hydradb_cli.config import (
    DEFAULT_BASE_URL,
    ENV_ACL,
    ENV_ALLOW_INSECURE_HTTP,
    ENV_API_KEY,
    ENV_BASE_URL,
    ENV_SUB_TENANT_ID,
    ENV_TENANT_ID,
    ENV_TIMEOUT_SECONDS,
    clear_config,
    database_env_var,
    database_env_vars,
    get_acl,
    get_api_key,
    get_base_url,
    get_full_config,
    get_sub_tenant_id,
    get_tenant_id,
    save_config,
    validate_base_url,
)
from hydradb_cli.utils.common import get_timeout_seconds, mask_api_key


@pytest.fixture(autouse=True)
def clean_config(tmp_path, monkeypatch):
    """Use a temp config dir for all tests."""
    config_dir = tmp_path / ".hydradb"
    config_file = config_dir / "config.json"
    monkeypatch.setattr("hydradb_cli.config.CONFIG_DIR", config_dir)
    monkeypatch.setattr("hydradb_cli.config.CONFIG_FILE", config_file)
    # Clear canonical + deprecated-alias env vars so the developer's own shell
    # (which exports HYDRADB_TENANT_ID etc.) never leaks into tests.
    for var in (
        ENV_API_KEY,
        ENV_TENANT_ID,
        ENV_SUB_TENANT_ID,
        ENV_BASE_URL,
        ENV_ACL,
        ENV_ALLOW_INSECURE_HTTP,
        "HYDRADB_TENANT_ID",
        "HYDRADB_SUB_TENANT_ID",
        "HYDRADB_API_URL",
        "HYDRA_DB_API_KEY",
        "HYDRA_DB_TENANT_ID",
        "HYDRA_DB_SUB_TENANT_ID",
        "HYDRA_DB_BASE_URL",
        "HYDRA_OPENCLAW_API_KEY",
        "HYDRA_OPENCLAW_TENANT_ID",
    ):
        monkeypatch.delenv(var, raising=False)
    # The insecure-http warning is once per process, so a test that triggers it
    # would otherwise silence the next one.
    hydradb_cli.config._warned_insecure_http = False
    # The output format is process-global too: a `--output json` test in another
    # file leaves it set, and then these errors are rendered as JSON.
    hydradb_cli.output.set_output_format("human")
    yield config_file


class TestSaveAndReadConfig:
    def test_save_and_read_api_key(self, clean_config):
        save_config(api_key="test-key-123")
        assert get_api_key() == "test-key-123"

    def test_save_and_read_tenant_id(self, clean_config):
        save_config(tenant_id="my-tenant")
        assert get_tenant_id() == "my-tenant"

    def test_save_and_read_sub_tenant_id(self, clean_config):
        save_config(sub_tenant_id="sub-1")
        assert get_sub_tenant_id() == "sub-1"

    def test_save_and_read_base_url(self, clean_config):
        save_config(base_url="https://custom.api.com/")
        assert get_base_url() == "https://custom.api.com"  # trailing slash stripped

    def test_save_multiple_values(self, clean_config):
        save_config(api_key="key1", tenant_id="t1")
        assert get_api_key() == "key1"
        assert get_tenant_id() == "t1"

    def test_save_preserves_existing(self, clean_config):
        save_config(api_key="key1")
        save_config(tenant_id="t1")
        assert get_api_key() == "key1"
        assert get_tenant_id() == "t1"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_config_file_permissions(self, clean_config):
        save_config(api_key="secret")
        assert oct(clean_config.stat().st_mode)[-3:] == "600"


class TestAtomicConfigWrite:
    """A save must never truncate the config or write through a planted path.

    The file holds the API key, so a half-written config loses credentials and a
    world-readable temp file leaks them.
    """

    def test_a_successful_save_leaves_no_temp_file(self, clean_config):
        save_config(api_key="secret")
        assert json.loads(clean_config.read_text())["api_key"] == "secret"
        assert [p.name for p in clean_config.parent.iterdir()] == ["config.json"]

    def test_a_failed_replace_keeps_the_old_bytes_and_removes_the_temp_file(self, clean_config, monkeypatch):
        original = b'{"api_key": "sk-old", "database": "db"}\n'
        clean_config.parent.mkdir(parents=True, exist_ok=True)
        clean_config.write_bytes(original)
        seen = {}

        def boom(src, dst):
            seen["src"] = str(src)
            raise OSError("disk full")

        monkeypatch.setattr(os, "replace", boom)
        with pytest.raises(OSError):
            save_config(api_key="sk-new")

        assert clean_config.read_bytes() == original
        assert get_api_key() == "sk-old"
        assert list(clean_config.parent.glob(".config.*.tmp")) == []
        # The temp file was somewhere else entirely, not at a predictable name.
        assert seen["src"] != str(clean_config)

    def test_a_file_at_the_old_predictable_temp_name_is_never_reused(self, clean_config):
        """The temp name used to be ``config.json.<pid>.tmp``.

        Anyone able to write in the config directory could leave a file (or a
        symlink) at that name and have the CLI truncate it and move it over the
        real config.
        """
        save_config(api_key="sk-old")
        stale = clean_config.with_name(f"{clean_config.name}.{os.getpid()}.tmp")
        stale.write_text("untouched")

        save_config(api_key="sk-new")

        assert stale.read_text() == "untouched"
        assert get_api_key() == "sk-new"

    def test_a_symlink_in_the_config_dir_is_never_written_through(self, clean_config, tmp_path):
        victim = tmp_path / "victim.txt"
        victim.write_text("original")
        clean_config.parent.mkdir(parents=True, exist_ok=True)
        link = clean_config.parent / ".config.symlink.tmp"
        try:
            link.symlink_to(victim)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks are not available on this platform")

        save_config(api_key="sk-new")

        assert victim.read_text() == "original"
        assert get_api_key() == "sk-new"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_the_temp_file_is_0600_before_it_is_moved_into_place(self, clean_config, monkeypatch):
        seen = {}

        def inspect(src, dst):
            seen["mode"] = oct(os.stat(src).st_mode)[-3:]
            raise OSError("stop before the replace")

        monkeypatch.setattr(os, "replace", inspect)
        with pytest.raises(OSError):
            save_config(api_key="sk-secret")

        assert seen["mode"] == "600"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_the_config_dir_is_created_private(self, clean_config):
        """A 0755 ~/.hydradb lists the key's filename to every user on the box."""
        save_config(api_key="sk-secret")
        assert oct(clean_config.parent.stat().st_mode)[-3:] == "700"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_an_existing_config_dir_is_left_alone(self, clean_config):
        """The directory may predate the CLI, so its mode is not ours to change."""
        clean_config.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(clean_config.parent, 0o750)  # noqa: S103 - the point is a mode this CLI did not choose
        save_config(api_key="sk-secret")
        assert oct(clean_config.parent.stat().st_mode)[-3:] == "750"
        assert oct(clean_config.stat().st_mode)[-3:] == "600"


class TestBaseUrlValidation:
    """The base URL decides who receives the API key.

    Every request carries it in an Authorization header, so an http:// host on
    the path reads the key in cleartext, and a value httpx misreads sends it
    somewhere the user did not choose.
    """

    @pytest.mark.parametrize(
        "url",
        [
            "https://api.hydradb.com",
            "https://api.hydradb.com/",
            "https://api.hydradb.com/base/path",
            "https://api.hydradb.com:8443",
            "https://[::1]:8443",
            # http is allowed where the request never leaves the machine.
            "http://localhost",
            "http://localhost:8080/",
            "http://127.0.0.1",
            "http://127.0.0.1:8080",
            "http://[::1]:8000",
        ],
    )
    def test_accepts_https_and_loopback_http(self, url):
        assert validate_base_url(url) == url.rstrip("/")

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            # Anywhere else, http puts the key on the wire: these are the network.
            ("http://example.com", "cleartext"),
            ("http://api.hydradb.com", "cleartext"),
            ("http://0.0.0.0:8000", "cleartext"),
            ("http://10.1.2.3", "cleartext"),
            ("http://[2001:db8::1]", "cleartext"),
            ("http://user:pw@example.com", "user:pass@"),
            ("https://user@api.hydradb.com", "user:pass@"),
            ("https://api.hydradb.com?x=1", "query string"),
            ("https://api.hydradb.com#frag", "fragment"),
            ("api.hydradb.com", "scheme and host"),
            ("ftp://api.hydradb.com", "scheme"),
            ("https://", "scheme and host"),
            ("https://[::1", "not a URL"),
            ("", "empty"),
            ("   ", "empty"),
            ("https://api.hydradb.com/ foo", "whitespace"),
        ],
    )
    def test_rejects(self, url, expected, capsys):
        with pytest.raises(typer.Exit) as exc:
            validate_base_url(url)
        assert exc.value.exit_code == 1
        # Rich wraps at the captured width; collapse whitespace so a phrase survives.
        assert expected in " ".join(capsys.readouterr().err.split())

    def test_it_names_the_source_and_the_fix(self, capsys):
        with pytest.raises(typer.Exit):
            validate_base_url("http://example.com", source="the environment variable HYDRADB_BASE_URL")
        err = " ".join(capsys.readouterr().err.split())
        assert "HYDRADB_BASE_URL" in err
        assert "https://" in err and f"{ENV_ALLOW_INSECURE_HTTP}=1" in err

    def test_a_non_string_value_is_rejected_not_a_traceback(self, capsys):
        """A hand-edited file can hold a number where a URL belongs."""
        with pytest.raises(typer.Exit):
            validate_base_url(1234, source="the config file")  # type: ignore[arg-type]
        assert "not text" in capsys.readouterr().err


class _HandEditedValue:
    """A non-string config value whose repr is itself the sensitive part."""

    def __repr__(self) -> str:
        return "SECRET"


class TestBaseUrlPortAndOrigin:
    """Values that parse cleanly but are still not an origin to append a path to."""

    @pytest.mark.parametrize("url", ["https://api.hydradb.com:abc", "https://api.hydradb.com:99999"])
    def test_an_unusable_port_is_rejected(self, url, capsys):
        """urlsplit defers the port, so ':abc' and ':99999' parse and were saved."""
        with pytest.raises(typer.Exit) as exc:
            validate_base_url(url)
        assert exc.value.exit_code == 1
        assert "invalid port" in " ".join(capsys.readouterr().err.split())

    @pytest.mark.parametrize(
        "url",
        [
            "https://api.hydradb.com?",
            "https://api.hydradb.com#",
            "https://api.hydradb.com/?",
            "https://api.hydradb.com/#",
        ],
    )
    def test_an_empty_query_or_fragment_is_still_rejected(self, url, capsys):
        """Both parsed fields are empty here, so the check reads the raw string.

        Accepted, `https://api.hydradb.com/?` is taken for a plain origin and the
        client appends its API path after the '?', where the API reads it as part
        of the query and the request silently goes nowhere.
        """
        with pytest.raises(typer.Exit):
            validate_base_url(url)
        assert "query string or fragment" in " ".join(capsys.readouterr().err.split())


class TestBaseUrlErrorsNeverEchoTheValue:
    """A rejected value is never printed back, in either output mode.

    stderr is not private — ``-o json`` output and CI logs capture it — so an error
    that quotes the value publishes whatever credential the value carried: in the
    userinfo, in a netloc that fails NFKC normalization (where urlsplit's own
    message quotes it), or in the path. Each message names the source and the fix
    and says nothing about the value itself.
    """

    LEAKY = [
        pytest.param("https://user:SECRET@api.hydradb.com", "user:pass@", id="userinfo"),
        pytest.param(
            "https://user:SECRET@api.hydradb.com＃x",
            "Use the API's origin",
            id="nfkc-fullwidth-hash",
        ),
        pytest.param("http://api.hydradb.com/SECRET", "HYDRADB_ALLOW_INSECURE_HTTP=1", id="http-cleartext"),
        pytest.param("https://api.hydradb.com/SECRET foo", "Remove the whitespace", id="whitespace"),
        pytest.param("https://api.hydradb.com/SECRET?", "bare origin", id="query"),
        pytest.param("https://api.hydradb.com/SECRET#", "bare origin", id="fragment"),
        pytest.param("https://api.hydradb.com/SECRET/?", "bare origin", id="empty-query"),
        pytest.param("https://api.hydradb.com/SECRET/#", "bare origin", id="empty-fragment"),
        pytest.param("ftp://api.hydradb.com/SECRET", "Use https:// instead of ftp://", id="scheme"),
        pytest.param("https://api.hydradb.com:abc", "numeric port", id="port-not-a-number"),
        pytest.param("https://api.hydradb.com:99999", "numeric port", id="port-out-of-range"),
        pytest.param("https://[::1/SECRET", "Use the API's origin", id="unparseable"),
        pytest.param("  SECRET  ", "Use the API's origin", id="relative-url"),
        pytest.param(_HandEditedValue(), "Use the API's origin", id="not-text"),
    ]

    @pytest.mark.parametrize("output_format", ["human", "json"])
    @pytest.mark.parametrize(("value", "fix"), LEAKY)
    def test_it_names_the_source_and_the_fix_without_the_value(self, value, fix, output_format, capsys):
        source = "the environment variable HYDRADB_BASE_URL"
        hydradb_cli.output.set_output_format(output_format)
        with pytest.raises(typer.Exit) as exc:
            validate_base_url(value, source=source)  # type: ignore[arg-type]
        assert exc.value.exit_code == 1
        captured = capsys.readouterr()
        # Rich wraps to the captured width; collapse whitespace so a phrase survives.
        message = " ".join((captured.out + captured.err).split())
        assert "SECRET" not in captured.out
        assert "SECRET" not in captured.err
        assert "HYDRADB_BASE_URL" in message
        assert fix in message

    @pytest.mark.parametrize("output_format", ["human", "json"])
    def test_the_cleartext_warning_names_only_the_origin(self, monkeypatch, output_format, capsys):
        """The escape-hatch warning is the one place an accepted URL is printed."""
        monkeypatch.setenv(ENV_ALLOW_INSECURE_HTTP, "1")
        hydradb_cli.output.set_output_format(output_format)
        returned = validate_base_url("http://internal.example.com:8080/SECRET")
        # The value still reaches the client intact; only the warning is cut down.
        assert returned == "http://internal.example.com:8080/SECRET"
        captured = capsys.readouterr()
        assert "SECRET" not in captured.out
        assert "SECRET" not in captured.err
        assert "to http://internal.example.com:8080 go over" in captured.err


class TestBaseUrlSourceIsNamed:
    """Which setting to fix depends on where the value came from, so the error says."""

    def test_the_env_var_is_validated(self, clean_config, monkeypatch, capsys):
        monkeypatch.setenv(ENV_BASE_URL, "http://api.example.com")
        with pytest.raises(typer.Exit):
            get_base_url()
        assert ENV_BASE_URL in capsys.readouterr().err

    def test_the_alias_that_supplied_the_value_is_named(self, clean_config, monkeypatch, capsys):
        """The user must unset the variable they set, not the canonical spelling."""
        monkeypatch.setenv("HYDRADB_API_URL", "http://api.example.com")
        with pytest.raises(typer.Exit):
            get_base_url()
        assert "HYDRADB_API_URL" in capsys.readouterr().err

    def test_the_config_file_is_validated_and_named(self, clean_config, capsys):
        clean_config.parent.mkdir(parents=True, exist_ok=True)
        clean_config.write_text(json.dumps({"base_url": "http://api.example.com"}))
        with pytest.raises(typer.Exit):
            get_base_url()
        # Rich wraps the long path mid-token at the captured width; compare without whitespace.
        err = "".join(capsys.readouterr().err.split())
        assert "config.json" in err
        assert "HYDRADB_ALLOW_INSECURE_HTTP=1" in err

    def test_save_config_refuses_an_insecure_url_and_keeps_the_file(self, clean_config, capsys):
        """One write path, so a caller cannot store what every command would refuse."""
        save_config(api_key="sk-keep")
        before = clean_config.read_bytes()
        with pytest.raises(typer.Exit):
            save_config(base_url="http://api.example.com")
        # The reason, not the value: see TestBaseUrlErrorsNeverEchoTheValue.
        err = " ".join(capsys.readouterr().err.split())
        assert "cleartext" in err
        assert "api.example.com" not in err
        assert clean_config.read_bytes() == before
        assert get_api_key() == "sk-keep"

    def test_save_config_rejects_the_empty_value_the_flag_allows_through(self, clean_config, capsys):
        save_config(api_key="sk-keep")
        with pytest.raises(typer.Exit):
            save_config(base_url="")
        assert "is empty" in capsys.readouterr().err
        assert get_api_key() == "sk-keep"

    def test_the_env_var_beats_the_file_before_either_is_checked(self, clean_config, monkeypatch, capsys):
        """A readable https file must not be consulted when the env var is bad: the
        variable is what every request would actually use."""
        save_config(base_url="https://api.example.com")
        monkeypatch.setenv(ENV_BASE_URL, "http://api.example.com")
        with pytest.raises(typer.Exit):
            get_base_url()
        assert ENV_BASE_URL in capsys.readouterr().err


class TestInsecureHttpEscapeHatch:
    """HYDRADB_ALLOW_INSECURE_HTTP=1 is the way to a non-loopback http host, and it is loud.

    It is an environment variable only: a decision about the host in front of you
    now, not a setting to leave on disk for every later command to inherit.
    """

    @pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
    def test_truthy_values_enable_it(self, monkeypatch, value):
        monkeypatch.setenv(ENV_ALLOW_INSECURE_HTTP, value)
        assert validate_base_url("http://internal.example.com") == "http://internal.example.com"

    @pytest.mark.parametrize("value", ["0", "false", "no", "off", "", "maybe"])
    def test_other_values_do_not(self, monkeypatch, value):
        monkeypatch.setenv(ENV_ALLOW_INSECURE_HTTP, value)
        with pytest.raises(typer.Exit):
            validate_base_url("http://internal.example.com")

    def test_it_warns_once_per_process(self, clean_config, monkeypatch, capsys):
        monkeypatch.setenv(ENV_ALLOW_INSECURE_HTTP, "1")
        save_config(base_url="http://internal.example.com:8080/")
        assert "cleartext" in capsys.readouterr().err

        get_base_url()
        get_base_url()
        assert capsys.readouterr().err == ""

        # A new process starts over, so the override is never silently inherited.
        hydradb_cli.config._warned_insecure_http = False
        get_base_url()
        assert "cleartext" in capsys.readouterr().err

    def test_it_is_never_written_to_the_config_file(self, clean_config, monkeypatch, capsys):
        monkeypatch.setenv(ENV_ALLOW_INSECURE_HTTP, "1")
        save_config(api_key="sk-1", base_url="http://internal.example.com")
        assert set(json.loads(clean_config.read_text())) == {"api_key", "base_url"}
        capsys.readouterr()

    def test_loopback_http_needs_no_hatch_and_warns_about_nothing(self, clean_config, monkeypatch, capsys):
        save_config(base_url="http://localhost:8080")
        assert get_base_url() == "http://localhost:8080"
        assert capsys.readouterr().err == ""

    def test_full_config_flags_only_the_escaped_override(self, clean_config, monkeypatch, capsys):
        assert get_full_config()["base_url_insecure"] is False  # the https default

        monkeypatch.setenv(ENV_BASE_URL, "http://localhost:8080")
        assert get_full_config()["base_url_insecure"] is False  # loopback stays on the machine

        monkeypatch.setenv(ENV_ALLOW_INSECURE_HTTP, "1")
        monkeypatch.setenv(ENV_BASE_URL, "http://internal.example.com")
        assert get_full_config()["base_url_insecure"] is True
        capsys.readouterr()


class TestMaskApiKey:
    """``mask_api_key`` is what stands between the key and a screenshot."""

    @pytest.mark.parametrize("length", [1, 8, 12, 13, 15, 16, 20, 23, 24, 40, 64])
    def test_never_reveals_most_of_the_key(self, length):
        key = "".join(chr(65 + i % 26) for i in range(length))
        masked = mask_api_key(key)
        revealed = len(masked.replace("...", "").replace("*", ""))
        assert revealed <= length // 2
        assert key not in masked

    @pytest.mark.parametrize("length", [1, 8, 12, 15])
    def test_a_short_key_is_hidden_completely(self, length):
        assert mask_api_key("k" * length) == "***"

    def test_a_long_key_keeps_its_ends_and_hides_the_middle(self):
        key = "sk-" + "a" * 40
        masked = mask_api_key(key)
        assert masked.startswith(key[:8])
        assert masked.endswith(key[-4:])
        assert "..." in masked
        assert key[8:-4] not in masked


class TestScopeKeyAliasing:
    """Each scope is one slot, reachable under either spelling.

    ``get_database``/``get_collection`` read the canonical key first, so writing
    only the deprecated spelling onto a config that already carries the
    canonical one would leave the old value in force while ``config set``
    reported success.
    """

    def test_deprecated_key_overrides_existing_canonical(self, clean_config):
        save_config(database="prod")
        save_config(tenant_id="staging")
        assert get_tenant_id() == "staging"

    def test_canonical_key_overrides_existing_deprecated(self, clean_config):
        save_config(tenant_id="prod")
        save_config(database="staging")
        assert get_tenant_id() == "staging"

    def test_deprecated_collection_overrides_existing_canonical(self, clean_config):
        save_config(collection="col-a")
        save_config(sub_tenant_id="col-b")
        assert get_sub_tenant_id() == "col-b"

    def test_canonical_collection_overrides_existing_deprecated(self, clean_config):
        save_config(sub_tenant_id="col-a")
        save_config(collection="col-b")
        assert get_sub_tenant_id() == "col-b"

    def test_canonical_argument_wins_over_deprecated_in_one_call(self, clean_config):
        save_config(database="canonical", tenant_id="deprecated")
        assert get_tenant_id() == "canonical"
        save_config(collection="canonical-col", sub_tenant_id="deprecated-col")
        assert get_sub_tenant_id() == "canonical-col"

    def test_both_spellings_written_for_older_cli_versions(self, clean_config):
        """A config written here must stay readable by a CLI that only knows
        the deprecated keys."""
        save_config(database="prod", collection="col")
        stored = json.loads(clean_config.read_text())
        assert stored["database"] == stored["tenant_id"] == "prod"
        assert stored["collection"] == stored["sub_tenant_id"] == "col"

    def test_scope_write_leaves_other_values_alone(self, clean_config):
        save_config(api_key="key1", base_url="https://api.example.com")
        save_config(tenant_id="staging")
        assert get_api_key() == "key1"
        assert get_base_url() == "https://api.example.com"


class TestEnvVarOverride:
    def test_env_overrides_api_key(self, clean_config, monkeypatch):
        save_config(api_key="file-key")
        monkeypatch.setenv(ENV_API_KEY, "env-key")
        assert get_api_key() == "env-key"

    def test_env_overrides_tenant_id(self, clean_config, monkeypatch):
        save_config(tenant_id="file-tenant")
        monkeypatch.setenv(ENV_TENANT_ID, "env-tenant")
        assert get_tenant_id() == "env-tenant"

    def test_env_overrides_base_url(self, clean_config, monkeypatch):
        save_config(base_url="https://file.api.com")
        monkeypatch.setenv(ENV_BASE_URL, "https://env.api.com")
        assert get_base_url() == "https://env.api.com"


class TestDeprecatedEnvAliases:
    """`HYDRADB_API_URL` is the base-URL spelling this client's docs page shipped, so
    CONTRACT §1's per-client scoping rule makes it one of the CLI's legacy names."""

    @pytest.fixture(autouse=True)
    def _reset_warnings(self):
        hydradb_cli.config._warned_env_aliases.clear()
        yield

    def test_hydradb_api_url_is_honoured(self, clean_config, monkeypatch):
        monkeypatch.setenv("HYDRADB_API_URL", "https://legacy.api.com")
        assert get_base_url() == "https://legacy.api.com"

    def test_hydradb_api_url_warns_once(self, clean_config, monkeypatch, capsys):
        monkeypatch.setenv("HYDRADB_API_URL", "https://legacy.api.com")
        get_base_url()
        get_base_url()
        err = capsys.readouterr().err
        assert err.count("HYDRADB_API_URL is deprecated") == 1
        assert "HYDRADB_BASE_URL" in err

    def test_canonical_base_url_wins_and_is_silent(self, clean_config, monkeypatch, capsys):
        monkeypatch.setenv("HYDRADB_API_URL", "https://legacy.api.com")
        monkeypatch.setenv(ENV_BASE_URL, "https://canonical.api.com")
        assert get_base_url() == "https://canonical.api.com"
        assert capsys.readouterr().err == ""

    def test_hydra_db_base_url_still_honoured(self, clean_config, monkeypatch):
        monkeypatch.setenv("HYDRA_DB_BASE_URL", "https://old.api.com")
        assert get_base_url() == "https://old.api.com"

    def test_other_clients_prefixes_are_not_read(self, clean_config, monkeypatch):
        """§1: a client reads only the legacy prefixes it itself shipped."""
        monkeypatch.setenv("HYDRA_OPENCLAW_API_KEY", "openclaw-key")
        assert get_api_key() is None


class TestDatabaseSource:
    """OSS-189: the user must be able to see WHICH setting chose the database.

    An env var silently beats the database that `login --database` saved, so a
    bare "env" is not enough: the name of the variable is what the user must unset.
    """

    @pytest.fixture(autouse=True)
    def _reset_warnings(self):
        hydradb_cli.config._warned_env_aliases.clear()
        yield

    def test_canonical_env_var_is_named(self, clean_config, monkeypatch):
        save_config(tenant_id="from-file")
        monkeypatch.setenv("HYDRADB_DATABASE", "from-env")
        cfg = get_full_config()
        assert cfg["tenant_id"] == "from-env"
        assert cfg["database_source"] == "env: HYDRADB_DATABASE"
        assert database_env_var() == "HYDRADB_DATABASE"

    def test_deprecated_alias_is_named(self, clean_config, monkeypatch):
        monkeypatch.setenv("HYDRA_DB_TENANT_ID", "from-alias")
        cfg = get_full_config()
        assert cfg["tenant_id"] == "from-alias"
        assert cfg["database_source"] == "env: HYDRA_DB_TENANT_ID"

    def test_canonical_wins_over_alias_and_is_named(self, clean_config, monkeypatch):
        monkeypatch.setenv("HYDRA_DB_TENANT_ID", "from-alias")
        monkeypatch.setenv("HYDRADB_DATABASE", "from-env")
        cfg = get_full_config()
        assert cfg["tenant_id"] == "from-env"
        assert cfg["database_source"] == "env: HYDRADB_DATABASE"

    def test_env_vars_lists_every_set_name_in_order(self, clean_config, monkeypatch):
        monkeypatch.setenv("HYDRA_DB_TENANT_ID", "a")
        monkeypatch.setenv("HYDRADB_DATABASE", "b")
        assert database_env_vars() == ["HYDRADB_DATABASE", "HYDRA_DB_TENANT_ID"]

    def test_file_source(self, clean_config):
        save_config(database="from-file")
        assert get_full_config()["database_source"] == "file"
        assert database_env_var() is None

    def test_empty_env_var_is_not_a_source(self, clean_config, monkeypatch):
        """An empty variable is ignored by get_database, so it must not be reported."""
        save_config(database="from-file")
        monkeypatch.setenv("HYDRADB_DATABASE", "")
        cfg = get_full_config()
        assert cfg["tenant_id"] == "from-file"
        assert cfg["database_source"] == "file"
        assert database_env_var() is None

    def test_no_database(self, clean_config):
        assert get_full_config()["database_source"] == "none"

    def test_legacy_source_key_unchanged(self, clean_config, monkeypatch):
        """`tenant_id_source` keeps its old values for scripts that read it."""
        monkeypatch.setenv("HYDRADB_DATABASE", "from-env")
        assert get_full_config()["tenant_id_source"] == "env"


class TestDefaults:
    def test_default_base_url(self, clean_config):
        assert get_base_url() == DEFAULT_BASE_URL

    def test_no_api_key_returns_none(self, clean_config):
        assert get_api_key() is None

    def test_no_tenant_id_returns_none(self, clean_config):
        assert get_tenant_id() is None

    def test_no_sub_tenant_returns_none(self, clean_config):
        assert get_sub_tenant_id() is None


class TestClearConfig:
    def test_clear_removes_file(self, clean_config):
        save_config(api_key="key")
        assert clean_config.exists()
        clear_config()
        assert not clean_config.exists()

    def test_clear_nonexistent_is_safe(self, clean_config):
        clear_config()  # Should not raise


class TestGetFullConfig:
    def test_full_config_structure(self, clean_config):
        save_config(api_key="k", tenant_id="t")
        cfg = get_full_config()
        assert cfg["api_key"] == "k"
        assert cfg["tenant_id"] == "t"
        assert cfg["base_url"] == DEFAULT_BASE_URL
        assert cfg["api_key_source"] == "file"
        assert cfg["tenant_id_source"] == "file"
        assert "config_file" in cfg

    def test_full_config_env_source(self, clean_config, monkeypatch):
        monkeypatch.setenv(ENV_API_KEY, "env-k")
        cfg = get_full_config()
        assert cfg["api_key_source"] == "env"

    def test_full_config_no_source(self, clean_config):
        cfg = get_full_config()
        assert cfg["api_key_source"] == "none"
        assert cfg["tenant_id_source"] == "none"


class TestDatabaseSourceNamesTheVariable:
    """OSS-199: `database_source` names the variable that set the database.

    A bare "env" did not say whether HYDRADB_DATABASE or its old name
    HYDRA_DB_TENANT_ID won, so the user could not tell which one to unset.
    `tenant_id_source` keeps its old values for scripts that read it.
    """

    @pytest.fixture(autouse=True)
    def _reset_warnings(self):
        hydradb_cli.config._warned_env_aliases.clear()
        yield

    # (env, database in the file, resolved database, database_source, tenant_id_source)
    CASES = {
        "canonical_only": ({"HYDRADB_DATABASE": "new-db"}, "file-db", "new-db", "env: HYDRADB_DATABASE", "env"),
        "alias_only": ({"HYDRA_DB_TENANT_ID": "old-db"}, "file-db", "old-db", "env: HYDRA_DB_TENANT_ID", "env"),
        "both_canonical_wins": (
            {"HYDRADB_DATABASE": "new-db", "HYDRA_DB_TENANT_ID": "old-db"},
            "file-db",
            "new-db",
            "env: HYDRADB_DATABASE",
            "env",
        ),
        "empty_canonical_falls_to_alias": (
            {"HYDRADB_DATABASE": "", "HYDRA_DB_TENANT_ID": "old-db"},
            "file-db",
            "old-db",
            "env: HYDRA_DB_TENANT_ID",
            "env",
        ),
        "empty_canonical_falls_to_file": ({"HYDRADB_DATABASE": ""}, "file-db", "file-db", "file", "file"),
        "empty_alias_is_not_a_source": ({"HYDRA_DB_TENANT_ID": ""}, None, None, "none", "none"),
        "file_only": ({}, "my-db", "my-db", "file", "file"),
        "nothing_set": ({}, None, None, "none", "none"),
    }

    @pytest.mark.parametrize(
        ("env", "file_db", "database", "database_source", "tenant_id_source"),
        list(CASES.values()),
        ids=list(CASES),
    )
    def test_source_matches_what_get_database_used(
        self, clean_config, monkeypatch, env, file_db, database, database_source, tenant_id_source
    ):
        if file_db:
            save_config(database=file_db)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        cfg = get_full_config()
        assert cfg["tenant_id"] == database
        assert cfg["database_source"] == database_source
        assert cfg["tenant_id_source"] == tenant_id_source
        # The variable named is the one get_database() took its value from.
        name = database_env_var()
        if name:
            assert database_source == f"env: {name}"
            assert os.environ[name] == cfg["tenant_id"]
        else:
            assert not database_source.startswith("env")

    def test_follows_the_alias_table_not_a_copy(self, clean_config, monkeypatch):
        """The helper reads the same alias list as get_database, so a new alias is named too."""
        monkeypatch.setitem(
            hydradb_cli.config._DEPRECATED_ENV_ALIASES, ENV_TENANT_ID, ["HYDRA_DB_TENANT_ID", "HYDRA_DB_TEST_DATABASE"]
        )
        monkeypatch.setenv("HYDRA_DB_TEST_DATABASE", "extra-db")
        cfg = get_full_config()
        assert cfg["tenant_id"] == "extra-db"
        assert cfg["database_source"] == "env: HYDRA_DB_TEST_DATABASE"


class TestAclEnv:
    @pytest.mark.parametrize(
        ("raw", "principals"),
        [
            (None, None),
            ("alice@corp.com", ["alice@corp.com"]),
            ("alice@corp.com,group:google:eng@corp.com", ["alice@corp.com", "group:google:eng@corp.com"]),
            ("alice@corp.com bob@corp.com", ["alice@corp.com", "bob@corp.com"]),
            (" alice@corp.com, bob@corp.com, ", ["alice@corp.com", "bob@corp.com"]),
            # Set but blank stays distinct from unset, so that the reads can refuse it.
            ("", []),
            ("  ", []),
            (" , ", []),
        ],
    )
    def test_principals_and_source(self, clean_config, monkeypatch, raw, principals):
        if raw is not None:
            monkeypatch.setenv(ENV_ACL, raw)
        assert get_acl() == principals
        cfg = get_full_config()
        assert cfg["acl"] == principals
        assert cfg["acl_source"] == ("none" if raw is None else "env")


class TestCorruptConfig:
    """OSS-155: a config file that cannot be used is an error, never an empty config."""

    @pytest.mark.parametrize(
        ("content", "problem"),
        [
            ('{"api_key": "x", ', "is not valid JSON"),
            ("not valid json{{{", "is not valid JSON"),
            ('["api_key"]', "must hold a JSON object, not list"),
        ],
    )
    def test_unusable_file_stops_with_its_path(self, clean_config, capsys, content, problem):
        clean_config.parent.mkdir(parents=True, exist_ok=True)
        clean_config.write_text(content)
        with pytest.raises(typer.Exit) as exc:
            get_tenant_id()
        assert exc.value.exit_code == 1
        err = capsys.readouterr().err
        # Rich wraps long paths mid-token at the captured width; compare without whitespace.
        # The prose wraps at spaces, so it needs flattening too: on a runner with a longer
        # tmp path the break lands inside 'hydradb logout' and the raw text has no match.
        flat = " ".join(err.split())
        assert str(clean_config) in "".join(err.split())
        assert problem in flat and "hydradb logout" in flat

    def test_file_that_is_not_utf8_is_an_error_and_is_kept(self, clean_config, capsys):
        clean_config.parent.mkdir(parents=True, exist_ok=True)
        clean_config.write_bytes(b'{"api_key": "\xff\xfe"}')
        with pytest.raises(typer.Exit):
            save_config(database="db1")
        assert "is not UTF-8 text" in " ".join(capsys.readouterr().err.split())
        assert clean_config.read_bytes() == b'{"api_key": "\xff\xfe"}'

    def test_unreadable_file_is_an_error(self, clean_config, capsys):
        clean_config.mkdir(parents=True)  # a directory: exists, but read_text raises OSError
        with pytest.raises(typer.Exit):
            get_api_key()
        assert "cannot be read" in " ".join(capsys.readouterr().err.split())

    def test_save_never_overwrites_a_corrupt_file(self, clean_config):
        # `config set` / `login` used to read the corrupt file as {} and write a
        # new one, which lost the saved api_key for good.
        clean_config.parent.mkdir(parents=True, exist_ok=True)
        clean_config.write_text('{"api_key": "keep-me", ')
        with pytest.raises(typer.Exit):
            save_config(database="db1")
        assert clean_config.read_text() == '{"api_key": "keep-me", '

    def test_env_values_still_win_without_reading_the_file(self, clean_config, monkeypatch):
        clean_config.parent.mkdir(parents=True, exist_ok=True)
        clean_config.write_text("not valid json{{{")
        monkeypatch.setenv(ENV_API_KEY, "env-key")
        assert get_api_key() == "env-key"

    def test_every_env_override_skips_the_file(self, clean_config, monkeypatch):
        from hydradb_cli.config import (
            ENV_COLLECTION,
            ENV_DATABASE,
            ENV_GRAPH_COLLECTION,
            get_collection,
            get_database,
            get_graph_collection,
        )

        clean_config.parent.mkdir(parents=True, exist_ok=True)
        clean_config.write_text("{")
        for name, value in (
            (ENV_API_KEY, "k"),
            (ENV_DATABASE, "db"),
            (ENV_COLLECTION, "c"),
            (ENV_BASE_URL, "https://api.example.test"),
            (ENV_GRAPH_COLLECTION, "g"),
        ):
            monkeypatch.setenv(name, value)
        assert (get_api_key(), get_database(), get_collection(), get_base_url(), get_graph_collection()) == (
            "k",
            "db",
            "c",
            "https://api.example.test",
            "g",
        )

    def test_logout_removes_a_corrupt_file(self, clean_config):
        clean_config.parent.mkdir(parents=True, exist_ok=True)
        clean_config.write_text("not valid json{{{")
        clear_config()
        assert not clean_config.exists()
        assert get_api_key() is None


class TestConfigFileEncoding:
    """The config file is read as UTF-8 whatever the machine's locale is.

    ``read_text()`` without an encoding follows ``locale.getpreferredencoding``
    (cp1252 on a default Windows box), so a non-ASCII value the CLI itself
    saved comes back mangled — or is refused as undecodable — even though
    ``_write_config_file`` wrote valid UTF-8. Pinning the preferred encoding
    makes the tests fail on the old default in *any* locale, including a
    UTF-8 machine where the bug would otherwise stay hidden.
    """

    def test_non_ascii_values_are_read_as_utf8(self, clean_config, monkeypatch):
        monkeypatch.setattr(locale, "getpreferredencoding", lambda do_type: "ascii")
        clean_config.parent.mkdir(parents=True, exist_ok=True)
        clean_config.write_text('{"api_key": "sk-clé-ünicode", "database": "bäse-db"}', encoding="utf-8")
        assert get_api_key() == "sk-clé-ünicode"
        assert get_tenant_id() == "bäse-db"

    def test_non_ascii_values_survive_a_save_read_round_trip(self, clean_config, monkeypatch):
        monkeypatch.setattr(locale, "getpreferredencoding", lambda do_type: "latin-1")
        save_config(api_key="sk-clé-ünicode", database="bäse-db")
        assert get_api_key() == "sk-clé-ünicode"
        assert get_tenant_id() == "bäse-db"

    def test_invalid_utf8_is_still_an_error(self, clean_config, capsys):
        """The explicit encoding must not swallow undecodable bytes."""
        clean_config.parent.mkdir(parents=True, exist_ok=True)
        clean_config.write_bytes(b'{"api_key": "\x80\x81"}')
        with pytest.raises(typer.Exit):
            get_api_key()
        assert "is not UTF-8 text" in " ".join(capsys.readouterr().err.split())


class TestTimeoutSeconds:
    def test_defaults_to_sixty_seconds(self, monkeypatch):
        monkeypatch.delenv(ENV_TIMEOUT_SECONDS, raising=False)
        assert get_timeout_seconds() == 60.0

    def test_env_sets_it(self, monkeypatch):
        monkeypatch.setenv(ENV_TIMEOUT_SECONDS, "2.5")
        assert get_timeout_seconds() == 2.5

    @pytest.mark.parametrize("raw", ["0", "-1", "soon", "nan", "inf"])
    def test_refuses_a_value_that_is_not_a_positive_number(self, monkeypatch, capsys, raw):
        monkeypatch.setenv(ENV_TIMEOUT_SECONDS, raw)
        with pytest.raises(typer.Exit):
            get_timeout_seconds()
        assert ENV_TIMEOUT_SECONDS in capsys.readouterr().err
