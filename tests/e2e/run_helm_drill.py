"""Disposable Kubernetes drill for the Helm chart (#763).

Run via:
  uv run --group e2e python tests/e2e/run_helm_drill.py --image purser:dev

It needs docker (28 or later), kind, kubectl and helm on PATH. It creates its own kind
cluster (Kubernetes in Docker), loads the image into it, and deletes the
cluster at the end; it never touches your kubeconfig or another cluster.

1. Chart defaults against your own database (`postgres.mode=external`, the
   Secret named by `existingSecret`), in a namespace that enforces the
   `restricted` Pod Security Standard: the pods are admitted and become ready.
2. Through `kubectl port-forward`, as the how-to says: first-run setup, real
   writes over REST, and an agent token that reads over MCP. Then the HTTPS
   port for native clients (#1332): the signed-in admin reads the "Connect a
   device" link, and a client that pins the certificate authority it names
   gets an answer through the Service's https port, while one using only the
   system's trust is refused.
3. The API pod is deleted; its replacement serves the same data.
4. `helm upgrade` turns on the worker split and the network policy: exactly
   one scheduler runs (the worker), the data is unchanged, a pod in the
   release's namespace still reaches the API and a pod in another namespace
   does not.
5. `postgres.mode=bundled` in a second namespace: the database's volume is
   bound, the API becomes ready and takes first-run setup.
6. `helm uninstall` removes both releases' pods.

`--cluster NAME` reuses a kind cluster you already have (it is left in place),
and `--kind-config FILE` passes a cluster configuration to `kind create
cluster`: a Docker host that is itself a container needs
`tests/e2e/kind-container-host.yaml`. Only the drill's own cluster, or its own
uniquely named namespaces in a reused one, are removed. Never point this at a
cluster that holds real data.
"""

import argparse
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from https_pin import pinned_get, unpinned_refused
from run_docker import SETUP_CODE_LINE, docker, wait_app
from run_portability import mcp_accounts
from run_upgrade import ADMIN, Client, observe, seed

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "charts/purser"
RELEASE = "purser"
TOOLS = ("docker", "kind", "kubectl", "helm")
RESTRICTED = "pod-security.kubernetes.io/enforce=restricted"
# A database the drill owns, standing in for "your own Postgres". It meets
# the restricted standard itself, so it can share the release's namespace.
DATABASE = """
apiVersion: v1
kind: Service
metadata: {name: drill-db}
spec:
  selector: {app: drill-db}
  ports: [{port: 5432}]
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: drill-db}
spec:
  selector: {matchLabels: {app: drill-db}}
  template:
    metadata: {labels: {app: drill-db}}
    spec:
      securityContext:
        runAsNonRoot: true
        runAsUser: 999
        runAsGroup: 999
        fsGroup: 999
        seccompProfile: {type: RuntimeDefault}
      containers:
        - name: postgres
          image: __IMAGE__
          env:
            - {name: POSTGRES_USER, value: purser}
            - {name: POSTGRES_DB, value: purser}
            - {name: POSTGRES_PASSWORD, value: "__PASSWORD__"}
            - {name: PGDATA, value: /var/lib/postgresql/data/pgdata}
          securityContext:
            allowPrivilegeEscalation: false
            capabilities: {drop: [ALL]}
          readinessProbe:
            exec: {command: [pg_isready, -h, 127.0.0.1, -U, purser]}
            periodSeconds: 2
          volumeMounts:
            - {name: data, mountPath: /var/lib/postgresql/data}
            - {name: run, mountPath: /var/run/postgresql}
      volumes:
        - {name: data, emptyDir: {}}
        - {name: run, emptyDir: {}}
"""
# One request to the API from inside the cluster; exit 0 when it answers.
PROBE = """
apiVersion: v1
kind: Pod
metadata: {name: __NAME__}
spec:
  restartPolicy: Never
  securityContext:
    runAsNonRoot: true
    runAsUser: 999
    seccompProfile: {type: RuntimeDefault}
  containers:
    - name: probe
      image: __IMAGE__
      command:
        - python
        - -c
        - "import urllib.request; urllib.request.urlopen('__URL__', timeout=8)"
      securityContext:
        allowPrivilegeEscalation: false
        capabilities: {drop: [ALL]}
"""


class Cluster:
    """kubectl and helm against the drill's own kubeconfig."""

    def __init__(self, kubeconfig: Path) -> None:
        self.env = {**os.environ, "KUBECONFIG": str(kubeconfig)}

    def run(self, *args: str, data: str | None = None, check: bool = True) -> str:
        result = subprocess.run(args, input=data, capture_output=True, text=True, env=self.env)
        if check and result.returncode:
            # Values may carry the drill's throwaway secrets: name the tool, not argv.
            raise RuntimeError(f"{args[0]} {args[1]} failed: {result.stderr[-1500:]}")
        return result.stdout

    def kubectl(self, *args: str, data: str | None = None, check: bool = True) -> str:
        return self.run("kubectl", *args, data=data, check=check)

    def json(self, *args: str) -> Any:
        return json.loads(self.kubectl(*args, "-o", "json"))

    def namespace(self, name: str, *, restricted: bool) -> None:
        self.kubectl("create", "namespace", name)
        if restricted:
            self.kubectl("label", "namespace", name, RESTRICTED)

    def helm(self, verb: str, namespace: str, *values: str) -> None:
        sets = [part for value in values for part in ("--set", value)]
        self.run(
            "helm", verb, RELEASE, str(CHART), "-n", namespace, *sets, "--wait", "--timeout", "6m"
        )
        self.rollouts(namespace)

    def rollouts(self, namespace: str) -> None:
        """Wait until every Deployment of the release has finished rolling out.

        Helm 4's `--wait` (a kstatus watcher) returns once the new pods are
        ready, while the old ReplicaSet's pods may still be running; Helm 3
        waited for those too (#867). `kubectl rollout status` returns only when
        no old replica is left, so both Helm versions hand the drill the same
        settled release.
        """
        selector = f"app.kubernetes.io/instance={RELEASE}"
        deployments = self.json("get", "deployments", "-n", namespace, "-l", selector)["items"]
        for deployment in deployments:
            name = deployment["metadata"]["name"]
            self.kubectl("rollout", "status", f"deploy/{name}", "-n", namespace, "--timeout=4m")

    def setup_code(self, namespace: str) -> str:
        """The setup code the API pod printed to its log at start (#657),
        read as the how-to says: `kubectl logs deploy/<release>-api`."""
        logs = self.kubectl("logs", "-n", namespace, f"deploy/{RELEASE}-api")
        found = SETUP_CODE_LINE.findall(logs)
        assert found, "the API pod printed no setup code at start"
        return str(found[-1])

    def diagnose(self, namespace: str) -> str:
        """What a person would look at first when a rollout does not finish."""
        pods = self.kubectl("get", "pods", "-n", namespace, "-o", "wide", check=False)
        events = self.kubectl(
            "get", "events", "-n", namespace, "--sort-by=.lastTimestamp", check=False
        )
        return f"{pods}\n{events[-3000:]}"

    @contextmanager
    def forward(self, namespace: str, remote: int = 8000) -> Iterator[str]:
        """`kubectl port-forward` to the Service, as the how-to tells a person
        to reach Purser; yields the local URL once /healthz answers (for the
        HTTP port; the HTTPS port's local address once it accepts)."""
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        process = subprocess.Popen(
            ["kubectl", "-n", namespace, "port-forward", f"svc/{RELEASE}", f"{port}:{remote}"],
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            if remote == 8000:
                url = f"http://127.0.0.1:{port}"
                wait_app(url)
            else:
                url = f"127.0.0.1:{port}"
                for _ in range(60):
                    try:
                        socket.create_connection(("127.0.0.1", port), timeout=2).close()
                        break
                    except OSError:
                        time.sleep(1)
            yield url
        finally:
            process.terminate()
            process.wait(timeout=10)

    def reaches_api(self, namespace: str, target: str, image: str) -> bool:
        """Whether a pod in `namespace` gets an answer from the API in `target`."""
        name = "probe-" + uuid.uuid4().hex[:8]
        url = f"http://{RELEASE}.{target}.svc:8000/healthz"
        manifest = PROBE.replace("__NAME__", name).replace("__IMAGE__", image)
        self.kubectl("apply", "-n", namespace, "-f", "-", data=manifest.replace("__URL__", url))
        try:
            for _ in range(90):
                phase = self.kubectl(
                    "get", "pod", name, "-n", namespace, "-o", "jsonpath={.status.phase}"
                )
                if phase in ("Succeeded", "Failed"):
                    return phase == "Succeeded"
                time.sleep(1)
            raise RuntimeError(f"The probe pod did not finish:\n{self.diagnose(namespace)}")
        finally:
            self.kubectl("delete", "pod", name, "-n", namespace, "--wait=false", check=False)


def load_image(cluster: Cluster, name: str, image: str, archive: Path) -> None:
    """Put a local image on the kind cluster's node, for the host's platform only.

    `kind load docker-image` imports every platform the image's index names,
    and Docker with the containerd image store (the default of a new Docker 29)
    keeps only the host's, so it fails with "content digest … not found"
    (#1815). `docker save --platform` needs Docker 28.
    """
    platform = docker("version", "--format", "{{.Server.Os}}/{{.Server.Arch}}").decode().strip()
    docker("save", "--platform", platform, "--output", str(archive), image)
    cluster.run("kind", "load", "image-archive", str(archive), "--name", name)
    archive.unlink()


def components(cluster: Cluster, namespace: str) -> dict[str, list[dict[str, Any]]]:
    """The release's current pods by component (api, worker, postgres).

    A pod that is terminating, or that belongs to a ReplicaSet its Deployment
    has rolled past, is the previous version on its way out: it says nothing
    about the release as installed now, so it is left out (#867).
    """
    found: dict[str, list[dict[str, Any]]] = {}
    selector = f"app.kubernetes.io/instance={RELEASE}"
    revision = "deployment.kubernetes.io/revision"
    current = {
        d["metadata"]["name"]: d["metadata"].get("annotations", {}).get(revision)
        for d in cluster.json("get", "deployments", "-n", namespace, "-l", selector)["items"]
    }
    stale = set()
    for replica_set in cluster.json("get", "replicasets", "-n", namespace, "-l", selector)["items"]:
        meta = replica_set["metadata"]
        owners = [o["name"] for o in meta.get("ownerReferences", []) if o["kind"] == "Deployment"]
        if owners and meta.get("annotations", {}).get(revision) != current.get(owners[0]):
            stale.add(meta["name"])
    for pod in cluster.json("get", "pods", "-n", namespace, "-l", selector)["items"]:
        owners = {o["name"] for o in pod["metadata"].get("ownerReferences", [])}
        if pod["metadata"].get("deletionTimestamp") or owners & stale:
            continue
        component = pod["metadata"]["labels"].get("app.kubernetes.io/component", "")
        found.setdefault(component, []).append(pod)
    return found


def environment(pod: dict[str, Any]) -> dict[str, str]:
    return {e["name"]: e.get("value", "") for e in pod["spec"]["containers"][0].get("env", [])}


def drill(cluster: Cluster, image: str, postgres_image: str) -> dict[str, Any]:
    report: dict[str, Any] = {}
    suffix = uuid.uuid4().hex[:8]
    external, bundled, outside = (
        f"purser-drill-{suffix}",
        f"purser-drill-{suffix}-bundled",
        f"purser-drill-{suffix}-outside",
    )
    repository, _, tag = image.rpartition(":")
    if not repository or "/" in tag:
        raise SystemExit("--image needs a tag, such as purser:dev")
    image_values = (f"image.repository={repository}", f"image.tag={tag}")
    key = docker("run", "--rm", image, "keygen").decode().strip()
    password = uuid.uuid4().hex
    try:
        # 1. Chart defaults against the operator's own database.
        cluster.namespace(external, restricted=True)
        cluster.namespace(outside, restricted=False)
        manifest = DATABASE.replace("__IMAGE__", postgres_image).replace("__PASSWORD__", password)
        cluster.kubectl("apply", "-n", external, "-f", "-", data=manifest)
        cluster.kubectl(
            "create", "secret", "generic", "purser-secrets", "-n", external,
            f"--from-literal=PURSER_ENCRYPTION_KEY={key}",
            "--from-literal=PURSER_DATABASE_URL="
            f"postgresql+psycopg://purser:{password}@drill-db:5432/purser",
        )  # fmt: skip
        cluster.kubectl("rollout", "status", "deploy/drill-db", "-n", external, "--timeout=4m")
        try:
            cluster.helm("install", external, "existingSecret=purser-secrets", *image_values)
        except RuntimeError as exc:
            raise RuntimeError(f"{exc}\n{cluster.diagnose(external)}") from None
        pods = components(cluster, external)
        assert set(pods) == {"api"} and len(pods["api"]) == 1, sorted(pods)
        assert "PURSER_DISABLE_SCHEDULER" not in environment(pods["api"][0])
        report["install"] = "chart defaults, external database, restricted namespace: ready"

        # 2. What a person does next, through the port-forward.
        with cluster.forward(external) as url:
            token = seed(url, cluster.setup_code(external), narrative_field="memo")
            before = observe(url, narrative_field="memo")
            assert asyncio.run(mcp_accounts(url, token)) == [p for p, _ in before["balances"]]
        report["first_run"] = "setup, REST writes and an agent's MCP read through port-forward"
        with cluster.forward(external) as url, cluster.forward(external, 8443) as https:
            person = Client(url)
            person.ok("POST", "/auth/login", ADMIN)
            link = person.ok("GET", "/connect")
            host, port = https.rsplit(":", 1)
            via = (host, int(port))
            assert pinned_get(link, via)["database"] == "ok", link
            assert unpinned_refused(link, via), "a client without the pin was let in"
        report["https"] = f"the Service's https port answers a client pinning {link['url']}"

        # 3. A replacement pod serves the same data.
        cluster.kubectl("delete", "pod", "-n", external, pods["api"][0]["metadata"]["name"])
        cluster.kubectl(
            "rollout", "status", f"deploy/{RELEASE}-api", "-n", external, "--timeout=4m"
        )
        with cluster.forward(external) as url:
            assert observe(url, narrative_field="memo") == before, (
                "data changed across a pod replacement"
            )
        report["pod_replaced"] = "same balances, rows and schedules"

        # 4. The worker split and the network policy, by upgrade.
        cluster.helm(
            "upgrade", external,
            "existingSecret=purser-secrets", *image_values,
            "worker.enabled=true", "networkPolicy.enabled=true",
        )  # fmt: skip
        pods = components(cluster, external)
        assert set(pods) == {"api", "worker"}, sorted(pods)
        assert len(pods["worker"]) == 1, "more than one worker"
        assert environment(pods["api"][0]).get("PURSER_DISABLE_SCHEDULER") == "true"
        assert "PURSER_DISABLE_SCHEDULER" not in environment(pods["worker"][0])
        with cluster.forward(external) as url:
            assert observe(url, narrative_field="memo") == before, "data changed across the upgrade"
            assert asyncio.run(mcp_accounts(url, token))
        report["worker_split"] = "one scheduler (the worker); data unchanged; token still reads"
        assert cluster.reaches_api(external, external, image), "the release's namespace is cut off"
        assert not cluster.reaches_api(outside, external, image), "another namespace got in"
        report["network_policy"] = "API reachable from its namespace, refused from another"

        # 5. The bundled database, for evaluation installs.
        cluster.namespace(bundled, restricted=True)
        try:
            cluster.helm(
                "install", bundled, *image_values, "postgres.mode=bundled",
                f"postgres.image={postgres_image}", f"postgres.password={uuid.uuid4().hex}",
                f"secrets.encryptionKey={key}",
            )  # fmt: skip
        except RuntimeError as exc:
            raise RuntimeError(f"{exc}\n{cluster.diagnose(bundled)}") from None
        claims = cluster.json("get", "pvc", "-n", bundled)["items"]
        assert [c["status"]["phase"] for c in claims] == ["Bound"], claims
        with cluster.forward(bundled) as url:
            seed(url, cluster.setup_code(bundled), narrative_field="memo")
            assert observe(url, narrative_field="memo") == before, (
                "a fresh bundled install answers differently"
            )
        report["bundled"] = "database volume bound; ready; first-run setup and writes"

        # 6. Uninstall.
        for namespace in (external, bundled):
            cluster.run("helm", "uninstall", RELEASE, "-n", namespace, "--wait")
            cluster.kubectl(
                "wait", "pod", "--for=delete", "-n", namespace, "--timeout=3m",
                "-l", f"app.kubernetes.io/instance={RELEASE}",
            )  # fmt: skip
            assert not components(cluster, namespace), f"pods left in {namespace}"
        report["uninstall"] = "no release pods left"
        return report
    finally:
        for namespace in (external, bundled, outside):
            cluster.kubectl("delete", "namespace", namespace, "--wait=false", check=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--image", required=True, help="the candidate, in the local Docker")
    parser.add_argument("--postgres-image", default="postgres:16")
    parser.add_argument("--cluster", help="reuse this kind cluster and leave it in place")
    parser.add_argument("--kind-config", type=Path, help="a configuration for kind create cluster")
    parser.add_argument("--keep", action="store_true", help="leave the drill's cluster running")
    args = parser.parse_args()
    missing = [tool for tool in TOOLS if not shutil.which(tool)]
    if missing:
        raise SystemExit(f"Not on PATH: {', '.join(missing)}")
    name = args.cluster or "purser-helm-" + uuid.uuid4().hex[:8]
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="purser-helm-") as temp:
        kubeconfig = Path(temp) / "kubeconfig"
        cluster = Cluster(kubeconfig)
        if args.cluster:
            kubeconfig.write_text(cluster.run("kind", "get", "kubeconfig", "--name", name))
        else:
            config = ["--config", str(args.kind_config)] if args.kind_config else []
            cluster.run(
                "kind", "create", "cluster", "--name", name, "--kubeconfig", str(kubeconfig),
                "--wait", "3m", *config,
            )  # fmt: skip
        kubeconfig.chmod(0o600)
        try:
            for image in (args.image, args.postgres_image):
                if image == args.postgres_image:
                    docker("pull", "-q", image)
                load_image(cluster, name, image, Path(temp) / "image.tar")
            report = drill(cluster, args.image, args.postgres_image)
            version = cluster.json("version")["serverVersion"]["gitVersion"]
        finally:
            if not args.cluster and not args.keep:
                cluster.run("kind", "delete", "cluster", "--name", name, check=False)
    report |= {"kubernetes": version, "seconds": round(time.monotonic() - started)}
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
