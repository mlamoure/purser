"""Secrets from files (#760, decision 156): PURSER_ENCRYPTION_KEY_FILE,
PURSER_DATABASE_URL_FILE, PURSER_OIDC_CLIENT_SECRET_FILE and
PURSER_AI_API_KEY_FILE each name a file whose stripped content is the setting.

Every value here is generated per test (Fernet.generate_key, secrets): no
key-shaped literal. The leak tests set all four secrets at once and check that
no failure, on any path, prints any of them."""

import contextlib
import os
import secrets
import stat
import traceback
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
import structlog
from cryptography.fernet import Fernet
from pydantic import ValidationError
from typer.testing import CliRunner

import purser.config
import purser.db
from purser import crypto
from purser.config import SECRET_FILE_FIELDS, Settings, get_settings
from purser.config_secrets import MAX_SECRET_FILE_BYTES, SecretFileError

SECRET_VARS = tuple(f"PURSER_{field.upper()}" for field in SECRET_FILE_FIELDS)
FILE_VARS = tuple(f"PURSER_{file_field.upper()}" for file_field in SECRET_FILE_FIELDS.values())


def _generated(field: str) -> str:
    """A fresh synthetic value of the right shape for ``field``."""
    if field == "encryption_key":
        return Fernet.generate_key().decode()
    if field == "database_url":
        password = secrets.token_hex(12)
        return f"postgresql+psycopg://purser:{password}@db.example.com:5432/purser"
    return secrets.token_urlsafe(24)


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    """No secret or `_FILE` variable from the suite or the developer's shell,
    and a fresh get_settings() before and after."""
    for name in SECRET_VARS + FILE_VARS:
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()


@pytest.fixture
def all_secrets(clean_env: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, str]:
    """Every secret set at once: the key from a file, the other three from the
    environment. Returns variable -> value, for the leak assertions."""
    values = {
        name: _generated(field) for name, field in zip(SECRET_VARS, SECRET_FILE_FIELDS, strict=True)
    }
    key_file = tmp_path / "purser_encryption_key"
    key_file.write_text(values["PURSER_ENCRYPTION_KEY"] + "\n")
    clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(key_file))
    for name in SECRET_VARS[1:]:
        clean_env.setenv(name, values[name])
    return values


def _assert_no_secret(text: str, values: dict[str, str]) -> None:
    """No value, and no part of one: pydantic shortens a long input in an
    error's text to its start and its end, which would still show a piece of
    a secret. So no 8-character run of any secret may appear (the generated
    values are random, so a chance match is negligible)."""
    password = values["PURSER_DATABASE_URL"].split(":")[2].split("@")[0]
    secret_parts = {
        "PURSER_ENCRYPTION_KEY": values["PURSER_ENCRYPTION_KEY"],
        "PURSER_DATABASE_URL": password,
        "PURSER_OIDC_CLIENT_SECRET": values["PURSER_OIDC_CLIENT_SECRET"],
        "PURSER_AI_API_KEY": values["PURSER_AI_API_KEY"],
    }
    for name, secret in secret_parts.items():
        for start in range(len(secret) - 7):
            assert secret[start : start + 8] not in text, f"part of {name}'s value leaked"


def _write(path: Path, content: str | bytes, mode: int = 0o600) -> Path:
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content)
    path.chmod(mode)
    return path


class TestReadFromFile:
    @pytest.mark.parametrize("field", list(SECRET_FILE_FIELDS))
    def test_each_file_variable_supplies_its_setting(
        self, field: str, clean_env: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        value = _generated(field)
        path = _write(tmp_path / "secret", f"  {value}\n\n")
        clean_env.setenv(f"PURSER_{SECRET_FILE_FIELDS[field].upper()}", str(path))
        settings = Settings()
        assert getattr(settings, field) == value  # surrounding whitespace dropped
        assert getattr(settings, SECRET_FILE_FIELDS[field]) == str(path)

    def test_crlf_and_a_byte_order_mark_are_not_part_of_the_value(
        self, clean_env: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        key = Fernet.generate_key().decode()
        path = _write(tmp_path / "key", b"\xef\xbb\xbf" + key.encode() + b"\r\n")
        clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(path))
        assert Settings().encryption_key == key

    def test_rotation_pair_in_the_file(self, clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
        new, old = Fernet.generate_key().decode(), Fernet.generate_key().decode()
        path = _write(tmp_path / "key", f"{new},{old}\n")
        clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(path))
        assert crypto._keys() == [new, old]
        crypto.ensure_key()
        assert crypto.key_fingerprint() == crypto.key_fingerprint(new)

    def test_a_symlink_is_followed(self, clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Kubernetes Secret volumes present each key as a symlink."""
        key = Fernet.generate_key().decode()
        target = _write(tmp_path / "..data_key", key)
        link = tmp_path / "key"
        link.symlink_to(target)
        clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(link))
        assert Settings().encryption_key == key

    def test_the_file_variable_works_from_dot_env(
        self, clean_env: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        key = Fernet.generate_key().decode()
        path = _write(tmp_path / "key", key)
        (tmp_path / ".env").write_text(f"PURSER_ENCRYPTION_KEY_FILE={path}\n")
        clean_env.chdir(tmp_path)
        assert Settings().encryption_key == key

    def test_read_once_per_process(self, clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Like the environment: a changed file takes effect at the next start."""
        first, second = Fernet.generate_key().decode(), Fernet.generate_key().decode()
        path = _write(tmp_path / "key", first)
        clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(path))
        assert get_settings().encryption_key == first
        _write(path, second)
        assert get_settings().encryption_key == first
        get_settings.cache_clear()  # a restart
        assert get_settings().encryption_key == second

    def test_the_oidc_secret_from_a_file_enables_sso(
        self, clean_env: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        path = _write(tmp_path / "oidc", secrets.token_urlsafe(24))
        clean_env.setenv("PURSER_OIDC_ISSUER", "https://sso.example.com/application/o/purser/")
        clean_env.setenv("PURSER_OIDC_CLIENT_ID", "purser")
        clean_env.setenv("PURSER_OIDC_CLIENT_SECRET_FILE", str(path))
        assert Settings().oidc_enabled

    def test_nothing_is_added_to_the_environment(self, all_secrets: dict[str, str]) -> None:
        before = dict(os.environ)
        assert Settings().encryption_key == all_secrets["PURSER_ENCRYPTION_KEY"]
        assert dict(os.environ) == before
        assert all_secrets["PURSER_ENCRYPTION_KEY"] not in "".join(os.environ.values())


class TestEmptyMeansUnset:
    def test_empty_file_variable_is_unset(self, clean_env: pytest.MonkeyPatch) -> None:
        clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", "")
        clean_env.setenv("PURSER_DATABASE_URL_FILE", "")
        settings = Settings()
        assert settings.encryption_key is None
        assert settings.encryption_key_file is None
        assert settings.database_url == Settings.model_fields["database_url"].default

    def test_empty_value_beside_a_file_is_not_both(
        self, clean_env: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Compose passes `${VAR:-}` for the form it does not use."""
        key = Fernet.generate_key().decode()
        clean_env.setenv("PURSER_ENCRYPTION_KEY", "")
        clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(_write(tmp_path / "key", key)))
        assert Settings().encryption_key == key

    @pytest.mark.parametrize("field", list(SECRET_FILE_FIELDS))
    def test_empty_value_alone_is_the_default(
        self, field: str, clean_env: pytest.MonkeyPatch
    ) -> None:
        clean_env.setenv(f"PURSER_{field.upper()}", "")
        assert getattr(Settings(), field) == Settings.model_fields[field].default


class TestRefusals:
    """Each failure is one SecretFileError naming the variable and the path,
    never the content."""

    @pytest.mark.parametrize("field", list(SECRET_FILE_FIELDS))
    def test_both_forms_set(
        self, field: str, clean_env: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        in_env, in_file = _generated(field), _generated(field)
        file_var = f"PURSER_{SECRET_FILE_FIELDS[field].upper()}"
        clean_env.setenv(f"PURSER_{field.upper()}", in_env)
        clean_env.setenv(file_var, str(_write(tmp_path / "secret", in_file)))
        with pytest.raises(SecretFileError) as exc:
            Settings()
        message = str(exc.value)
        assert message == (
            f"PURSER_{field.upper()} and {file_var} are both set; set only one of them"
        )

    def test_both_forms_across_dot_env_and_the_environment(
        self, clean_env: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        key = Fernet.generate_key().decode()
        (tmp_path / ".env").write_text(f"PURSER_ENCRYPTION_KEY={key}\n")
        clean_env.chdir(tmp_path)
        clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(_write(tmp_path / "key", key)))
        with pytest.raises(SecretFileError, match="are both set"):
            Settings()

    def test_missing(self, clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
        path = tmp_path / "absent"
        clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(path))
        with pytest.raises(SecretFileError) as exc:
            Settings()
        assert str(exc.value) == f"PURSER_ENCRYPTION_KEY_FILE: {str(path)!r} does not exist"

    def test_dangling_symlink_is_missing(
        self, clean_env: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        link = tmp_path / "key"
        link.symlink_to(tmp_path / "gone")
        clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(link))
        with pytest.raises(SecretFileError, match="does not exist"):
            Settings()

    def test_a_directory_is_not_a_regular_file(
        self, clean_env: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(tmp_path))
        with pytest.raises(SecretFileError) as exc:
            Settings()
        assert str(exc.value) == (
            f"PURSER_ENCRYPTION_KEY_FILE: {str(tmp_path)!r} is not a regular file"
        )

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
    def test_a_fifo_is_refused_without_blocking(
        self, clean_env: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        fifo = tmp_path / "fifo"
        os.mkfifo(fifo)
        clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(fifo))
        with pytest.raises(SecretFileError, match="is not a regular file"):
            Settings()

    @pytest.mark.parametrize("content", ["", " \n\t\n"])
    def test_empty(self, content: str, clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
        path = _write(tmp_path / "key", content)
        clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(path))
        with pytest.raises(SecretFileError) as exc:
            Settings()
        assert str(exc.value) == f"PURSER_ENCRYPTION_KEY_FILE: {str(path)!r} is empty"

    @pytest.mark.skipif(
        not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads any file"
    )
    def test_unreadable_names_the_uid(self, clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
        path = _write(tmp_path / "key", Fernet.generate_key().decode(), mode=0o000)
        clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(path))
        with pytest.raises(SecretFileError) as exc:
            Settings()
        uid = os.getuid()
        assert str(exc.value) == (
            f"PURSER_ENCRYPTION_KEY_FILE: permission denied reading {str(path)!r} as uid "
            f"{uid}; make it readable by uid {uid} (for example chown {uid} and chmod 400)"
        )

    def test_not_utf8_quotes_no_byte(self, clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
        path = _write(tmp_path / "key", b"\xff\xfe" + secrets.token_bytes(30))
        clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(path))
        with pytest.raises(SecretFileError) as exc:
            Settings()
        assert str(exc.value) == f"PURSER_ENCRYPTION_KEY_FILE: {str(path)!r} is not UTF-8 text"
        # The decode error (whose text quotes a byte) is not chained into a traceback.
        assert exc.value.__cause__ is None and exc.value.__suppress_context__
        assert "0xff" not in "".join(traceback.format_exception(exc.value))

    def test_too_large(self, clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
        path = _write(tmp_path / "big", "x" * (MAX_SECRET_FILE_BYTES + 1))
        clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(path))
        with pytest.raises(SecretFileError, match="is larger than 64 KiB"):
            Settings()

    @pytest.mark.parametrize("field", list(SECRET_FILE_FIELDS))
    def test_a_secret_put_in_the_file_variable_is_not_echoed(
        self, field: str, clean_env: pytest.MonkeyPatch
    ) -> None:
        """The likely mistake: the value itself in the `_FILE` variable."""
        value = _generated(field)
        file_var = f"PURSER_{SECRET_FILE_FIELDS[field].upper()}"
        clean_env.setenv(file_var, value)
        with pytest.raises(SecretFileError) as exc:
            Settings()
        assert str(exc.value).startswith(f"{file_var}: cannot open the file it names")
        assert value not in str(exc.value)

    @pytest.mark.parametrize(
        "value",
        [
            "s3cr3t/Value+With/Slashes==",  # base64 with "/" (#870)
            "/s3cr3tValueStartingWithASlash+==",  # under "/", which always exists
            "/./s3cr3tValue+==",  # "/" after normalizing
            "relative/looking/thing",
            "sk-live/abcdef0123456789",
        ],
    )
    def test_a_secret_with_a_slash_is_not_echoed(
        self, value: str, clean_env: pytest.MonkeyPatch
    ) -> None:
        """Only an absolute path in an existing directory (not the root) is
        quoted; anything else may be the secret itself."""
        clean_env.setenv("PURSER_OIDC_CLIENT_SECRET_FILE", value)
        with pytest.raises(SecretFileError) as exc:
            Settings()
        message = str(exc.value)
        assert message.startswith("PURSER_OIDC_CLIENT_SECRET_FILE: cannot open the file it names")
        assert "absolute path" in message
        assert value not in message
        assert not any(part and part in message for part in value.split("/") if len(part) > 3)

    def test_a_path_in_a_missing_directory_is_not_echoed(
        self, clean_env: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        path = str(tmp_path / "no-such-directory" / "key")
        clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", path)
        with pytest.raises(SecretFileError) as exc:
            Settings()
        assert "it does not exist" in str(exc.value)
        assert path not in str(exc.value)

    def test_descriptors_are_closed_on_every_path(
        self, clean_env: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        if not Path("/proc/self/fd").is_dir():
            pytest.skip("needs /proc")
        cases = [
            _write(tmp_path / "ok", Fernet.generate_key().decode()),
            _write(tmp_path / "empty", ""),
            _write(tmp_path / "binary", b"\xff"),
            _write(tmp_path / "big", "x" * (MAX_SECRET_FILE_BYTES + 1)),
            tmp_path,
        ]
        before = len(os.listdir("/proc/self/fd"))
        for path in cases * 3:
            clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(path))
            with contextlib.suppress(SecretFileError):
                Settings()
        assert len(os.listdir("/proc/self/fd")) == before


# --- No secret in any output --------------------------------------------------


def _failures(
    tmp_path: Path, values: dict[str, str], env: pytest.MonkeyPatch
) -> dict[str, Callable[[], None]]:
    """Ways to break startup while every secret is set (``all_secrets``)."""

    def both() -> None:
        env.setenv("PURSER_ENCRYPTION_KEY", values["PURSER_ENCRYPTION_KEY"])

    def missing() -> None:
        env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(tmp_path / "absent"))

    def empty() -> None:
        env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(_write(tmp_path / "empty", "\n")))

    def directory() -> None:
        env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(tmp_path))

    def unreadable() -> None:
        path = _write(tmp_path / "locked", values["PURSER_ENCRYPTION_KEY"], mode=0o000)
        env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(path))

    def binary() -> None:
        path = _write(tmp_path / "binary", b"\xff" + values["PURSER_ENCRYPTION_KEY"].encode())
        env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(path))

    def value_in_file_variable() -> None:
        env.setenv("PURSER_DATABASE_URL_FILE", values["PURSER_DATABASE_URL"])
        env.delenv("PURSER_DATABASE_URL")

    def database_url_both() -> None:
        path = _write(tmp_path / "db", values["PURSER_DATABASE_URL"])
        env.setenv("PURSER_DATABASE_URL_FILE", str(path))

    def invalid_key_in_file() -> None:
        path = _write(tmp_path / "bad", values["PURSER_ENCRYPTION_KEY"][:-4])
        env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(path))

    def other_setting_invalid() -> None:
        """A plain validation error while every secret is set."""
        env.setenv("PURSER_TIMEZONE", "Not/AZone")

    cases = {
        "both": both,
        "missing": missing,
        "empty": empty,
        "directory": directory,
        "binary": binary,
        "value_in_file_variable": value_in_file_variable,
        "database_url_both": database_url_both,
        "invalid_key_in_file": invalid_key_in_file,
        "other_setting_invalid": other_setting_invalid,
    }
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        cases["unreadable"] = unreadable
    return cases


FAILURES = (
    "both",
    "missing",
    "empty",
    "directory",
    "binary",
    "value_in_file_variable",
    "database_url_both",
    "invalid_key_in_file",
    "other_setting_invalid",
    "unreadable",
)

ROLE_COMMANDS = (
    ["serve"],
    ["worker"],
    ["migrate"],
    ["seed-demo"],
    ["admin", "rotate-key"],
    ["admin", "delete-account", "assets.example"],
    ["admin", "purge-feed-rows", "assets.example"],
    ["admin", "replay-archive", "00000000-0000-0000-0000-000000000000"],
    ["admin", "purge-retired-rows", "assets.example"],
    ["admin", "withdraw-reconciliation", "assets.example"],
)


class TestNoSecretInOutput:
    @pytest.mark.parametrize("failure", FAILURES)
    def test_settings_errors_and_tracebacks(
        self,
        failure: str,
        all_secrets: dict[str, str],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Whatever a caller does with the exception (str, repr, a logged
        traceback, pydantic's own error dump), no secret appears."""
        cases = _failures(tmp_path, all_secrets, monkeypatch)
        if failure not in cases:
            pytest.skip("root reads any file")
        cases[failure]()
        try:
            crypto.ensure_key()
        except (SecretFileError, ValidationError, crypto.EncryptionKeyInvalid) as exc:
            caught: BaseException = exc
        else:
            pytest.fail("startup did not fail")
        rendered = [str(caught), repr(caught), "".join(traceback.format_exception(caught))]
        if isinstance(caught, ValidationError):
            rendered.append(caught.json(include_input=False))
            rendered.append(repr(caught.errors(include_input=False)))
        for text in rendered:
            _assert_no_secret(text, all_secrets)

    @pytest.mark.parametrize("failure", FAILURES)
    @pytest.mark.parametrize("command", ROLE_COMMANDS, ids=" ".join)
    def test_every_role_command_stops_with_one_line(
        self,
        command: list[str],
        failure: str,
        all_secrets: dict[str, str],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """One `error:` line, no traceback, no secret, and nothing past the
        settings check runs: no migration, no bind, no database."""
        from purser import cli

        def touched(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("ran past the settings check")

        monkeypatch.setattr(cli, "_run_migrations_checked", touched)
        monkeypatch.setattr("uvicorn.run", touched)
        monkeypatch.setattr("purser.admin.rotate_key.run_rotate", touched)
        monkeypatch.setattr("purser.seed.seed_demo_command", touched)
        cases = _failures(tmp_path, all_secrets, monkeypatch)
        if failure not in cases:
            pytest.skip("root reads any file")
        if failure == "invalid_key_in_file" and command == ["seed-demo"]:
            pytest.skip("seed-demo checks the settings, not the key (unchanged)")
        cases[failure]()
        get_settings.cache_clear()

        result = CliRunner().invoke(cli.app, command)

        assert result.exit_code == 1, result.output
        assert result.exception is None or isinstance(result.exception, SystemExit)
        lines = [line for line in result.output.splitlines() if line.strip()]
        assert len(lines) == 1 and lines[0].startswith("error: "), result.output
        assert "Traceback" not in result.output
        _assert_no_secret(result.output, all_secrets)

    def test_the_error_lines_name_the_file(
        self, all_secrets: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from purser import cli

        monkeypatch.setenv("PURSER_ENCRYPTION_KEY_FILE", str(tmp_path / "absent"))
        get_settings.cache_clear()
        result = CliRunner().invoke(cli.app, ["migrate"])
        assert result.output == (
            f"error: PURSER_ENCRYPTION_KEY_FILE: {str(tmp_path / 'absent')!r} does not exist\n"
        )

    def test_an_invalid_key_in_the_file_names_the_file(
        self, all_secrets: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = _write(tmp_path / "bad", all_secrets["PURSER_ENCRYPTION_KEY"][:-4])
        monkeypatch.setenv("PURSER_ENCRYPTION_KEY_FILE", str(path))
        get_settings.cache_clear()
        with pytest.raises(crypto.EncryptionKeyInvalid) as exc:
            crypto.ensure_key()
        assert str(exc.value).startswith(
            f"the key in PURSER_ENCRYPTION_KEY_FILE ({str(path)!r}) is not a valid Fernet key; "
        )

    def test_settings_repr_shows_no_secret(self, all_secrets: dict[str, str]) -> None:
        settings = get_settings()
        assert settings.encryption_key == all_secrets["PURSER_ENCRYPTION_KEY"]
        for text in (repr(settings), str(settings), f"{settings!r}"):
            _assert_no_secret(text, all_secrets)
        assert "encryption_key_file=" in repr(settings)  # the path is not a secret

    def test_validation_errors_do_not_quote_input(self, clean_env: pytest.MonkeyPatch) -> None:
        """hide_input_in_errors: defence in depth for any later validator."""
        bad = secrets.token_urlsafe(12)
        clean_env.setenv("PURSER_PORT", bad)
        with pytest.raises(ValidationError) as exc:
            Settings()
        assert bad not in str(exc.value)
        assert "input_value" not in str(exc.value)

    def test_a_type_error_names_its_variable(self, clean_env: pytest.MonkeyPatch) -> None:
        """With the input hidden, the CLI line names the variable instead."""
        from purser import cli

        clean_env.setenv("PURSER_PORT", "not-a-port")
        result = CliRunner().invoke(cli.app, ["migrate"])
        assert result.exit_code == 1
        assert result.output == (
            "error: PURSER_PORT: Input should be a valid integer, "
            "unable to parse string as an integer\n"
        )

    def test_cli_tracebacks_never_show_locals(self) -> None:
        from purser import cli

        assert cli.app.pretty_exceptions_show_locals is False
        assert cli.admin_app.pretty_exceptions_show_locals is False


# --- End to end: only `_FILE` variables, rotation in the file ------------------


@pytest.fixture
def scratch_url(database_url: str) -> Iterator[str]:
    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_secret_files WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_secret_files"))
    yield database_url.rsplit("/", 1)[0] + "/purser_secret_files"
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_secret_files WITH (FORCE)"))
    admin.dispose()


def _restart() -> None:
    """What a process restart does to the cached settings, engine and keys."""
    get_settings.cache_clear()
    if purser.db.get_engine.cache_info().currsize:
        purser.db.get_engine().dispose()
    purser.db.get_engine.cache_clear()
    purser.db.get_sessionmaker.cache_clear()
    crypto.reset_dek_cache()


def test_role_commands_and_rotation_with_only_file_variables(
    scratch_url: str, clean_env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """migrate, rotate-key with `new,old` in the key file, then the canary
    with the new key alone and a clear error for the old one, with the
    database URL and the key given only as files."""
    from purser import cli

    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    key_file = _write(tmp_path / "purser_encryption_key", old + "\n", mode=0o400)
    url_file = _write(tmp_path / "purser_database_url", scratch_url + "\n", mode=0o400)
    clean_env.setenv("PURSER_ENCRYPTION_KEY_FILE", str(key_file))
    clean_env.setenv("PURSER_DATABASE_URL_FILE", str(url_file))

    def run(*args: str) -> str:
        _restart()
        # A fresh logger per run: the cached one would print to the previous
        # CliRunner's closed stdout (a test artifact, not a product path).
        clean_env.setattr(cli, "log", structlog.get_logger("purser.cli"))
        result = CliRunner().invoke(cli.app, list(args))
        assert old not in result.output and new not in result.output
        assert result.exit_code == 0, result.output
        return result.output

    def set_key(content: str) -> None:
        key_file.chmod(stat.S_IWUSR | stat.S_IRUSR)
        key_file.write_text(content + "\n")
        key_file.chmod(stat.S_IRUSR)

    try:
        run("migrate")
        set_key(f"{new},{old}")
        rotated = run("admin", "rotate-key")
        assert crypto.key_fingerprint(new) in rotated
        assert "drop the old key from the key file" in rotated
        set_key(new)
        run("migrate")  # the canary decrypts under the new key alone

        set_key(old)
        _restart()
        clean_env.setattr(cli, "log", structlog.get_logger("purser.cli"))
        result = CliRunner().invoke(cli.app, ["migrate"])
        assert result.exit_code == 1
        assert result.output.startswith(
            f"error: the key in PURSER_ENCRYPTION_KEY_FILE ({str(key_file)!r}) does not "
            "match this database (database key fingerprint "
            f"{crypto.key_fingerprint(new)}, configured key fingerprint "
            f"{crypto.key_fingerprint(old)})"
        )
        assert old not in result.output and new not in result.output
    finally:
        _restart()
