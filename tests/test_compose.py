"""The compose files and the setup pages name the current release (#427).

Setup downloads `docker-compose.yml` from the release tag and runs the
published image it names, so a release bump that forgets the compose file
would install the previous release, and one that forgets the setup pages
would hand out the previous release's compose file. Like the chart's
appVersion check (tests/test_helm_chart.py), these compare against
pyproject.toml.
"""

import re
import tomllib
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
IMAGE = "ghcr.io/mlamoure/purser"

# Pages whose install steps download a versioned compose file or name the
# release image. Other pages may cite an older release as an example.
SETUP_PAGES = [
    "docs/src/content/docs/tutorials/ai-setup.md",
    "docs/src/content/docs/tutorials/quickstart.md",
    "skills/purser/SKILL.md",
    # The source export_skills.py generates skills/purser/SKILL.md from (#723).
    "scripts/purser-skill.template.md",
    "docker-compose.yml",
]


def _version() -> str:
    with (REPO / "pyproject.toml").open("rb") as f:
        version: str = tomllib.load(f)["project"]["version"]
    return version


def _service(path: str, name: str) -> dict[str, object]:
    service: dict[str, object] = yaml.safe_load((REPO / path).read_text())["services"][name]
    return service


@pytest.mark.parametrize(
    ("path", "service"),
    [("docker-compose.yml", "purser"), ("docker-compose.split.yml", "worker")],
)
def test_compose_image_is_the_current_release(path: str, service: str) -> None:
    s = _service(path, service)
    assert s["image"] == f"{IMAGE}:v{_version()}"
    # Contributors still build from a clone with `docker compose build`.
    assert s["build"] == "."
    assert s["cap_drop"] == ["ALL"]
    assert s["security_opt"] == ["no-new-privileges:true"]


@pytest.mark.parametrize("page", SETUP_PAGES)
def test_setup_pages_name_the_current_release(page: str) -> None:
    text = (REPO / page).read_text()
    tag = f"v{_version()}"
    urls = re.findall(r"raw\.githubusercontent\.com/mlamoure/purser/(v\d+\.\d+\.\d+)/", text)
    images = re.findall(re.escape(IMAGE) + r":(v\d+\.\d+\.\d+)", text)
    assert urls, f"{page} has no versioned compose download URL"
    assert set(urls) == {tag}, (page, urls)
    assert set(images) <= {tag}, (page, images)


# Pages that hand out the macOS runtime script from the release tag (#581).
SCRIPT_PAGES = [
    "docs/src/content/docs/tutorials/ai-setup.md",
    "docs/src/content/docs/how-to/macos-uvx.md",
    "scripts/install-docker-macos.sh",
]


@pytest.mark.parametrize("page", SCRIPT_PAGES)
def test_macos_script_is_downloaded_from_the_current_release(page: str) -> None:
    text = (REPO / page).read_text()
    urls = re.findall(
        r"raw\.githubusercontent\.com/mlamoure/purser/(v\d+\.\d+\.\d+)/scripts/install-docker-macos\.sh",
        text,
    )
    assert urls, f"{page} does not link the macOS script at a release tag"
    assert set(urls) == {f"v{_version()}"}, (page, urls)


def test_compose_publishes_a_configurable_local_port() -> None:
    """Purser answers on this machine only by default; PURSER_HOST_PORT moves it
    off a taken port and the default public URL follows (#581)."""
    purser = _service("docker-compose.yml", "purser")
    assert purser["ports"] == [
        "${PURSER_BIND_ADDRESS:-127.0.0.1}:${PURSER_HOST_PORT:-8000}:8000",
        "${PURSER_BIND_ADDRESS:-127.0.0.1}:${PURSER_HTTPS_HOST_PORT:-8443}:8443",
    ]
    environment = purser["environment"]
    assert isinstance(environment, dict)
    assert (
        environment["PURSER_PUBLIC_URL"]
        == "${PURSER_PUBLIC_URL:-http://localhost:${PURSER_HOST_PORT:-8000}}"
    )


@pytest.mark.parametrize(
    ("path", "service"),
    [("docker-compose.yml", "purser"), ("docker-compose.split.yml", "worker")],
)
def test_compose_passes_the_household_time_zone(path: str, service: str) -> None:
    """Both processes read the same PURSER_TIMEZONE default (#581): the ledger
    day must not differ between the API and the worker."""
    environment = _service(path, service)["environment"]
    assert isinstance(environment, dict)
    assert environment["PURSER_TIMEZONE"] == "${PURSER_TIMEZONE:-UTC}"


def test_compose_passes_the_allowed_host_names() -> None:
    """The home-network setup lists the machine's other names (#633); unset,
    the variable reaches Purser empty, which means no extra names."""
    environment = _service("docker-compose.yml", "purser")["environment"]
    assert isinstance(environment, dict)
    assert environment["PURSER_ALLOWED_HOSTS"] == "${PURSER_ALLOWED_HOSTS:-}"


def test_compose_tells_purser_the_https_port_it_publishes() -> None:
    """The HTTPS port for native clients (#1332) is published beside the HTTP
    one, on the same address; the connection link names the published port,
    which the app cannot see from inside its container, so Compose passes it
    with the same default as the mapping."""
    purser = _service("docker-compose.yml", "purser")
    environment = purser["environment"]
    assert isinstance(environment, dict)
    assert environment["PURSER_HTTPS_HOST_PORT"] == "${PURSER_HTTPS_HOST_PORT:-8443}"
    assert "PURSER_HTTPS_PORT" not in environment  # the container listens on the default


def test_compose_tells_purser_the_address_it_publishes_on() -> None:
    """Settings shows how Purser is reached (#632), but the app cannot see the
    host's port mapping from inside its container: Compose passes the same
    PURSER_BIND_ADDRESS, with the same default, as the mapping uses."""
    purser = _service("docker-compose.yml", "purser")
    environment = purser["environment"]
    assert isinstance(environment, dict)
    assert environment["PURSER_BIND_ADDRESS"] == "${PURSER_BIND_ADDRESS:-127.0.0.1}"
    ports = purser["ports"]
    assert isinstance(ports, list)
    assert all(port.startswith(environment["PURSER_BIND_ADDRESS"] + ":") for port in ports)


@pytest.mark.parametrize(
    ("path", "service"),
    [("docker-compose.yml", "purser"), ("docker-compose.split.yml", "worker")],
)
def test_compose_passes_the_key_in_either_form(path: str, service: str) -> None:
    """Both forms reach Purser, empty when unset, so a key file needs only an
    override file that mounts it, never an edit to the shipped file (#768,
    decision 158). Compose interpolates each file before merging overrides,
    so a `${PURSER_ENCRYPTION_KEY:?}` guard here could not be lifted by one."""
    environment = _service(path, service)["environment"]
    assert isinstance(environment, dict)
    assert environment["PURSER_ENCRYPTION_KEY"] == "${PURSER_ENCRYPTION_KEY:-}"
    assert environment["PURSER_ENCRYPTION_KEY_FILE"] == "${PURSER_ENCRYPTION_KEY_FILE:-}"


@pytest.mark.parametrize("path", ["docker-compose.yml", "docker-compose.split.yml"])
def test_compose_requires_no_variable(path: str) -> None:
    """Purser's own startup error is the guard for a missing key (#768): no
    `${VAR:?}` / `${VAR?}` in the compose files, so `docker compose pull`,
    `build` and `config --images` run in a directory with no .env and the
    setup pages need no placeholder value for them."""
    text = (REPO / path).read_text()
    assert not re.findall(r"\$\{[A-Za-z0-9_]+:?\?", text)


def test_env_example_needs_no_placeholder_key() -> None:
    """The utility commands it shows run without a placeholder key (#768)."""
    assert "ENCRYPTION_KEY=keygen" not in (REPO / ".env.example").read_text()


def test_setup_guide_quotes_purser_s_missing_key_error() -> None:
    """Without a key Compose starts and Purser refuses (#768): the setup
    guide's troubleshooting row quotes the line the log then shows."""
    from purser.crypto import EncryptionKeyMissing

    quoted = "PURSER_ENCRYPTION_KEY is not set (nor PURSER_ENCRYPTION_KEY_FILE)"
    assert str(EncryptionKeyMissing()).startswith(quoted)
    guide = (REPO / "docs/src/content/docs/tutorials/ai-setup.md").read_text()
    assert f"the log shows `{quoted}`" in guide
