"""The Helm chart (charts/purser, #429; supported since #763): secure defaults.

The value-file checks always run. The rendering checks need the `helm`
binary (or HELM_BIN) and are skipped without it; CI does not install helm,
so run them locally before changing the chart. Every key and password here is
generated per run: the chart ships none, and neither do its tests. A real
cluster is the drill's business: tests/e2e/run_helm_drill.py.
"""

import os
import re
import secrets
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography.fernet import Fernet

REPO = Path(__file__).resolve().parent.parent
CHART = REPO / "charts" / "purser"
HELM = os.environ.get("HELM_BIN") or shutil.which("helm")

needs_helm = pytest.mark.skipif(HELM is None, reason="helm not installed (set HELM_BIN)")


def _values() -> dict[str, Any]:
    return yaml.safe_load((CHART / "values.yaml").read_text())


def _chart() -> dict[str, Any]:
    return yaml.safe_load((CHART / "Chart.yaml").read_text())


def test_app_version_matches_pyproject() -> None:
    """The default image tag is v + appVersion, so a release bump that
    forgets the chart would pin installs to the previous release."""
    with (REPO / "pyproject.toml").open("rb") as f:
        expected = tomllib.load(f)["project"]["version"]
    assert _chart()["appVersion"] == expected


def test_chart_is_labelled_supported() -> None:
    """Kubernetes is a supported deployment (#763, decision 155): nothing a
    user reads on the way to installing the chart calls it experimental."""
    assert _chart()["annotations"]["purser/support"] == "supported"
    for name in ("Chart.yaml", "values.yaml", "templates/NOTES.txt"):
        assert "experimental" not in (CHART / name).read_text().lower(), name


def test_values_ship_no_secrets_and_a_public_image() -> None:
    v = _values()
    assert v["secrets"]["encryptionKey"] == ""
    assert v["secrets"]["databaseUrl"] == ""
    assert v["secrets"]["extra"] == {}
    assert v["postgres"]["password"] == ""
    assert v["postgres"]["mode"] == "external"
    assert v["image"]["repository"].startswith("ghcr.io/")
    assert v["image"]["tag"] == ""
    assert v["image"]["pullPolicy"] == "IfNotPresent"
    assert v["ingress"]["enabled"] is False
    assert v["service"]["type"] == "ClusterIP"


def test_run_as_user_matches_the_image() -> None:
    dockerfile = (REPO / "Dockerfile").read_text()
    uid = re.search(r"useradd -r -u (\d+)", dockerfile)
    gid = re.search(r"groupadd -r -g (\d+)", dockerfile)
    assert uid and gid, "the Dockerfile must pin the purser UID/GID"
    ctx = _values()["podSecurityContext"]
    assert ctx["runAsUser"] == int(uid.group(1))
    assert ctx["runAsGroup"] == int(gid.group(1))
    assert ctx["runAsNonRoot"] is True


def _render(*args: str) -> subprocess.CompletedProcess[str]:
    assert HELM is not None
    return subprocess.run(
        [HELM, "template", "purser", str(CHART), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _docs(*args: str) -> list[dict[str, Any]]:
    result = _render(*args)
    assert result.returncode == 0, result.stderr
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def _external() -> list[str]:
    return [
        "--set",
        f"secrets.encryptionKey={Fernet.generate_key().decode()}",
        "--set",
        "secrets.databaseUrl=postgresql+psycopg://purser:pw@db.example.com:5432/purser",
    ]


def _pod_specs(docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        d["metadata"]["name"]: d["spec"]["template"]["spec"]
        for d in docs
        if d["kind"] in ("Deployment", "StatefulSet")
    }


@needs_helm
def test_helm_lint_passes() -> None:
    assert HELM is not None
    result = subprocess.run(
        [HELM, "lint", "--strict", str(CHART), *_external()],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@needs_helm
@pytest.mark.parametrize("worker", [False, True])
@pytest.mark.parametrize("mode", ["external", "bundled"])
def test_every_pod_is_locked_down(worker: bool, mode: str) -> None:
    args = [*_external(), "--set", f"worker.enabled={str(worker).lower()}"]
    if mode == "bundled":
        args += [
            "--set",
            "postgres.mode=bundled",
            "--set",
            f"postgres.password={secrets.token_hex(24)}",
        ]
    pods = _pod_specs(_docs(*args))
    assert len(pods) == 1 + worker + (mode == "bundled")
    for name, spec in pods.items():
        assert spec["automountServiceAccountToken"] is False, name
        ctx = spec["securityContext"]
        assert ctx["runAsNonRoot"] is True, name
        assert ctx["seccompProfile"] == {"type": "RuntimeDefault"}, name
        for c in spec["containers"]:
            sc = c["securityContext"]
            assert sc["readOnlyRootFilesystem"] is True, name
            assert sc["allowPrivilegeEscalation"] is False, name
            assert sc["capabilities"]["drop"] == ["ALL"], name
            assert c["resources"]["limits"]["memory"], name
            # No secret value travels as a plain env entry.
            for e in c.get("env", []):
                if e["name"] in (
                    "POSTGRES_PASSWORD",
                    "PURSER_ENCRYPTION_KEY",
                    "PURSER_DATABASE_URL",
                ):
                    assert "valueFrom" in e and "value" not in e, (name, e["name"])


@needs_helm
def test_api_defaults() -> None:
    docs = _docs(*_external())
    kinds = sorted(d["kind"] for d in docs)
    assert kinds == ["Deployment", "Secret", "Service", "ServiceAccount"]
    (api,) = [d for d in docs if d["kind"] == "Deployment"]
    # The API runs the scheduler when there is no worker: no rollout overlap.
    assert api["spec"]["strategy"] == {"type": "Recreate"}
    (c,) = api["spec"]["template"]["spec"]["containers"]
    assert c["image"] == f"ghcr.io/mlamoure/purser:v{_chart()['appVersion']}"
    assert c["startupProbe"]["httpGet"]["path"] == "/healthz"
    assert c["readinessProbe"]["httpGet"]["path"] == "/healthz"
    assert "tcpSocket" in c["livenessProbe"]
    assert {"name": "tmp", "mountPath": "/tmp"} in c["volumeMounts"]
    (svc,) = [d for d in docs if d["kind"] == "Service"]
    assert svc["spec"]["type"] == "ClusterIP"
    # HTTPS for native clients beside HTTP (#1332), and the published port
    # the "Connect a device" link names.
    assert {p["name"]: p["containerPort"] for p in c["ports"]} == {"http": 8000, "https": 8443}
    assert [(p["name"], p["port"], p["targetPort"]) for p in svc["spec"]["ports"]] == [
        ("http", 8000, "http"),
        ("https", 8443, "https"),
    ]
    assert {"name": "PURSER_HTTPS_HOST_PORT", "value": "8443"} in c["env"]


@needs_helm
def test_worker_split_runs_one_scheduler() -> None:
    docs = _docs(*_external(), "--set", "worker.enabled=true", "--set", "api.replicas=2")
    deployments = {d["metadata"]["name"]: d for d in docs if d["kind"] == "Deployment"}
    worker = deployments["purser-worker"]
    assert worker["spec"]["replicas"] == 1
    assert worker["spec"]["strategy"] == {"type": "Recreate"}
    api_env = deployments["purser-api"]["spec"]["template"]["spec"]["containers"][0]["env"]
    assert {"name": "PURSER_DISABLE_SCHEDULER", "value": "true"} in api_env


@needs_helm
def test_digest_pins_the_image() -> None:
    digest = "sha256:" + "ab" * 32
    docs = _docs(*_external(), "--set", f"image.digest={digest}", "--set", "image.tag=v9.9.9")
    (api,) = [d for d in docs if d["kind"] == "Deployment"]
    assert api["spec"]["template"]["spec"]["containers"][0]["image"].endswith(f":v9.9.9@{digest}")


@needs_helm
def test_existing_secret_renders_no_secret() -> None:
    docs = _docs("--set", "existingSecret=purser-secrets")
    assert not [d for d in docs if d["kind"] == "Secret"]
    (api,) = [d for d in docs if d["kind"] == "Deployment"]
    env_from = api["spec"]["template"]["spec"]["containers"][0]["envFrom"]
    assert env_from == [{"secretRef": {"name": "purser-secrets"}}]


@needs_helm
def test_secrets_extra_go_to_the_secret() -> None:
    docs = _docs(*_external(), "--set", "secrets.extra.PURSER_OIDC_CLIENT_SECRET=s3")
    (secret,) = [d for d in docs if d["kind"] == "Secret"]
    assert secret["stringData"]["PURSER_OIDC_CLIENT_SECRET"] == "s3"


@needs_helm
def test_bundled_postgres_reads_its_password_from_a_secret() -> None:
    password = secrets.token_hex(24)
    docs = _docs(
        *_external()[:2],
        "--set",
        "postgres.mode=bundled",
        "--set",
        f"postgres.password={password}",
        "--set",
        "networkPolicy.enabled=true",
    )
    secrets_by_name = {d["metadata"]["name"]: d for d in docs if d["kind"] == "Secret"}
    assert secrets_by_name["purser-postgres"]["stringData"]["POSTGRES_PASSWORD"] == password
    dsn = secrets_by_name["purser-secrets"]["stringData"]["PURSER_DATABASE_URL"]
    assert dsn == f"postgresql+psycopg://purser:{password}@purser-postgres:5432/purser"
    (sts,) = [d for d in docs if d["kind"] == "StatefulSet"]
    assert password not in yaml.safe_dump(sts)
    policies = {d["metadata"]["name"] for d in docs if d["kind"] == "NetworkPolicy"}
    assert policies == {"purser-api", "purser-postgres"}


@needs_helm
@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "secrets.encryptionKey is required"),
        (["--set", "secrets.encryptionKey=k"], "secrets.databaseUrl is required"),
        (
            ["--set", "secrets.encryptionKey=k", "--set", "postgres.mode=bundled"],
            "needs postgres.password",
        ),
        (
            [
                "--set",
                "secrets.encryptionKey=k",
                "--set",
                "postgres.mode=bundled",
                "--set",
                "postgres.password=short",
            ],
            "postgres.password must be at least 16",
        ),
        (["EXTERNAL", "--set", "env.PURSER_OIDC_CLIENT_SECRET=x"], "looks like a secret"),
        (["EXTERNAL", "--set", "env.PURSER_AI_API_KEY=x"], "looks like a secret"),
        (["EXTERNAL", "--set", "api.replicas=2"], "api.replicas must be 1"),
        (
            ["EXTERNAL", "--set", "worker.enabled=true", "--set", "worker.replicas=2"],
            "worker.replicas must be 1",
        ),
        (["EXTERNAL", "--set", "image.digest=latest"], "image.digest must look like"),
        (["EXTERNAL", "--set", "postgres.mode=cnpg"], "postgres.mode must be"),
    ],
)
def test_refuses_unsafe_values(args: list[str], message: str) -> None:
    if args[:1] == ["EXTERNAL"]:
        args = [*_external(), *args[1:]]
    result = _render(*args)
    assert result.returncode != 0
    assert message in result.stderr


def _api_env(docs: list[dict[str, Any]]) -> dict[str, str]:
    (api,) = [
        d
        for d in docs
        if d["kind"] == "Deployment"
        and d["metadata"]["labels"].get("app.kubernetes.io/component") == "api"
    ]
    (c,) = api["spec"]["template"]["spec"]["containers"]
    return {e["name"]: e.get("value", "") for e in c.get("env", [])}


@needs_helm
@pytest.mark.parametrize(
    ("args", "reach"),
    [
        ([], "unknown"),
        (
            ["--set", "ingress.enabled=true", "--set", "ingress.host=purser.example.com"],
            "reverse_proxy",
        ),
        (
            [
                "--set",
                "env.PURSER_BIND_ADDRESS=0.0.0.0",
                "--set",
                "env.PURSER_PUBLIC_URL=http://192.0.2.10:8000",
            ],
            "home_network",
        ),
    ],
)
def test_the_chart_reports_how_purser_is_reached(args: list[str], reach: str) -> None:
    """Settings shows how Purser is reached (#632). The chart's equivalent of
    Compose's PURSER_BIND_ADDRESS: with an ingress, the https public URL it
    derives reports a reverse proxy; without one the Service and the network
    decide, so the chart reports nothing (never a guess) unless env says."""
    from purser.network import reach_mode

    env = _api_env(_docs(*_external(), *args))
    public = env.get("PURSER_PUBLIC_URL", "http://localhost:8000")
    assert reach_mode(public, env.get("PURSER_BIND_ADDRESS")) == reach


def test_the_forwarded_example_names_no_pod_network() -> None:
    """The FORWARDED_ALLOW_IPS example is what people copy (#873): it must not
    trust a range that holds every pod, and it sits beside networkPolicy."""
    from ipaddress import ip_network

    text = (CHART / "values.yaml").read_text()
    comment = text.split("# FORWARDED_ALLOW_IPS:", 1)[0].rsplit("\n\n", 1)[-1]
    example = text.split("# FORWARDED_ALLOW_IPS:", 1)[1].splitlines()[0]
    for entry in example.split(","):
        assert ip_network(entry.strip(), strict=False).prefixlen >= 24, entry
    assert "networkPolicy.enabled" in comment


def _upload_limit(env: dict[str, str]) -> int:
    return int(env["PURSER_QUICKEN_MAX_FILE_BYTES"])


@needs_helm
@pytest.mark.parametrize(
    ("tmp", "upload"),
    [("1Gi", 512 * 2**20), ("64Mi", 32 * 2**20), ("2G", 10**9), ("300000000", 150_000_000)],
)
def test_the_upload_limit_is_half_of_tmp(tmp: str, upload: int) -> None:
    """A Quicken data file upload is on /tmp twice while it is read (#875):
    the multipart spool and the route's private copy. The chart sizes the
    upload limit from tmpSizeLimit, so an upload /tmp cannot hold is a 413,
    not an evicted pod."""
    docs = _docs(*_external(), "--set", f"tmpSizeLimit={tmp}")
    for spec in _pod_specs(docs).values():
        (volume,) = [v for v in spec["volumes"] if v["name"] == "tmp"]
        assert str(volume["emptyDir"]["sizeLimit"]) == tmp
    assert _upload_limit(_api_env(docs)) == upload


@needs_helm
def test_the_default_tmp_holds_an_ordinary_data_file() -> None:
    """A Quicken for Mac data file is typically tens to a few hundred MiB;
    the default must take one of 200 MiB."""
    assert _upload_limit(_api_env(_docs(*_external()))) >= 200 * 2**20


@needs_helm
def test_an_upload_limit_in_env_wins() -> None:
    docs = _docs(*_external(), "--set-string", "env.PURSER_QUICKEN_MAX_FILE_BYTES=1000")
    env = _api_env(docs)
    assert _upload_limit(env) == 1000


@needs_helm
def test_a_tmp_size_the_chart_cannot_read_is_refused() -> None:
    result = _render(*_external(), "--set", "tmpSizeLimit=1.5Gi")
    assert result.returncode != 0
    assert "tmpSizeLimit" in result.stderr
