"""The Helm chart at deploy/helm/hivewise, rendered offline by the pinned `helm` binary: what
the rendered objects must hold, and every value the chart must refuse.

Each test renders with `helm template` and no cluster. The session fixture `helm` skips every
test unless `helm` is on PATH and is v3.22.1 or v4.3.2 (decision 49), and points Helm's config,
cache and data directories at fresh temporary ones, so no test reads or creates Helm's
directories under $HOME. A refusal's message names a key, never the value refused: a CI log is
public."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

from hivewise_core.slack import MAX_WAIT_SECONDS, MAX_WAITS

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm" / "hivewise"
CI_VALUES = CHART / "ci" / "values.yaml"
_CREDENTIAL = re.compile(r"TOKEN|PASSWORD|SECRET|KEY|DSN")
SERVER_ENV = {
    "HIVEWISE_PG_DSN",
    "HIVEWISE_SESSION_SECRET",
    "HIVEWISE_OIDC_CLIENT_SECRET",
    "HIVEWISE_SLACK_BOT_TOKEN",
    "HIVEWISE_SLACK_SIGNING_SECRET",
    "HIVEWISE_MODEL_API_KEY",
    "HIVEWISE_EMBED_API_KEY",
}
_PINNED = ("v3.22.1", "v4.3.2")
_TIMEOUT = 120  # seconds for one helm run; a render takes well under one
# The only variables Helm is given from the environment, each when it is set. Never the whole
# environment: it holds real credentials, and pytest prints a fixture's value under -l or
# --tb=long.
_PASSED_THROUGH = ("PATH", "HOME", "TMPDIR")
_HELM_DIRS = ("HELM_CONFIG_HOME", "HELM_CACHE_HOME", "HELM_DATA_HOME")

# The `helm` fixture's environment, which `render` and `refused` read (preflight M10): their
# signatures take only Helm's arguments.
_helm_env: dict[str, str] | None = None


def _passed_through(environ: Mapping[str, str]) -> dict[str, str]:
    """The allowlisted variables of `environ` that are set; nothing else."""
    return {name: environ[name] for name in _PASSED_THROUGH if name in environ}


@pytest.fixture(scope="session")
def helm(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """PATH, HOME and TMPDIR (each when set), and HELM_CONFIG_HOME, HELM_CACHE_HOME and
    HELM_DATA_HOME pointed at three new directories. Skips unless `helm` is on PATH and is one
    of the two pinned versions."""
    global _helm_env
    if shutil.which("helm") is None:
        pytest.skip("helm is not on PATH")
    helm_env = _passed_through(os.environ)
    for name in _HELM_DIRS:
        helm_env[name] = str(tmp_path_factory.mktemp(name.lower()))
    version = subprocess.run(
        ["helm", "version", "--short"],
        capture_output=True,
        text=True,
        env=helm_env,
        timeout=_TIMEOUT,
    )
    if not version.stdout.strip().startswith(_PINNED):
        pytest.skip("helm is not v3.22.1 or v4.3.2")
    _helm_env = helm_env
    return helm_env


def _template(args: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    __tracebackhide__ = True
    if _helm_env is None:
        pytest.fail("the helm fixture has not run", pytrace=False)
    return subprocess.run(
        ["helm", "template", "hivewise", str(CHART), "-f", str(CI_VALUES), *args],
        capture_output=True,
        text=True,
        env=_helm_env,
        timeout=_TIMEOUT,
    )


def render(*args: str) -> list[dict[str, Any]]:
    """The documents of `helm template hivewise CHART -f CI_VALUES *args`."""
    __tracebackhide__ = True
    out = _template(args)
    if out.returncode != 0:
        # never Helm's output: a schema error prints the value it refused
        pytest.fail(f"helm template exited {out.returncode}", pytrace=False)
    return [doc for doc in yaml.safe_load_all(out.stdout) if doc]


def refused(*args: str) -> str:
    """The stderr of a rendering that must exit non-zero; the test fails if Helm exits 0."""
    __tracebackhide__ = True
    out = _template(args)
    if out.returncode == 0:
        pytest.fail("helm template rendered a value the chart must refuse", pytrace=False)
    return out.stderr


def one(docs: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    """The one rendered document of this kind and name."""
    found = [d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name]
    assert len(found) == 1, f"{len(found)} documents of kind {kind} named {name}"
    return found[0]


def _server(docs: list[dict[str, Any]]) -> dict[str, Any]:
    return one(docs, "Deployment", "hivewise-server")


def _pod(deployment: dict[str, Any]) -> dict[str, Any]:
    pod: dict[str, Any] = deployment["spec"]["template"]["spec"]
    return pod


def test_helm_is_given_only_the_allowlisted_variables(helm: dict[str, str]) -> None:
    # the positive control: a synthetic environment holding a variable off the allowlist
    sentinel = "HIVEWISE_HELM_ENV_SENTINEL"
    source = {"PATH": "/usr/bin", sentinel: "synthetic"}
    assert sentinel in source
    kept = _passed_through(source)
    dropped = sentinel not in kept
    assert dropped and set(kept) == {"PATH"}
    # the fixture's own environment: names only, never a value
    leaked = bool(set(helm) - set(_PASSED_THROUGH) - set(_HELM_DIRS))
    assert not leaked
    assert set(_HELM_DIRS) <= set(helm)


def test_chart_yaml_is_a_v2_application(helm: dict[str, str]) -> None:
    chart = yaml.safe_load((CHART / "Chart.yaml").read_text())
    assert set(chart) == {
        "apiVersion",
        "name",
        "description",
        "type",
        "version",
        "appVersion",
        "kubeVersion",
    }
    assert (chart["apiVersion"], chart["name"], chart["type"]) == ("v2", "hivewise", "application")
    assert chart["version"] == "1.0.0-rc.1" and chart["appVersion"] == "1.0.0rc1"
    assert chart["kubeVersion"] == ">=1.25.0-0"


def test_lint_is_clean_with_the_ci_values_and_fails_with_none(helm: dict[str, str]) -> None:
    ok = subprocess.run(
        ["helm", "lint", "--strict", str(CHART), "-f", str(CI_VALUES)],
        capture_output=True,
        text=True,
        env=helm,
        timeout=_TIMEOUT,
    )
    assert ok.returncode == 0
    bare = subprocess.run(
        ["helm", "lint", "--strict", str(CHART)],
        capture_output=True,
        text=True,
        env=helm,
        timeout=_TIMEOUT,
    )
    assert bare.returncode != 0  # the defaults name no image, no Secret and no kb.toml


def test_the_chart_renders_no_secret_object(helm: dict[str, str]) -> None:
    kinds = sorted(doc["kind"] for doc in render())
    assert "Secret" not in kinds
    assert kinds == [
        "ConfigMap",
        "Deployment",
        "Deployment",
        "Ingress",
        "NetworkPolicy",
        "NetworkPolicy",
        "Service",
        "ServiceAccount",
    ]


def test_each_deployment_is_one_replica_recreated(helm: dict[str, str]) -> None:
    deployments = [doc for doc in render() if doc["kind"] == "Deployment"]
    assert deployments
    for d in deployments:
        assert d["spec"]["replicas"] == 1
        assert d["spec"]["strategy"] == {"type": "Recreate"}
        labels = d["spec"]["template"]["metadata"]["labels"]
        assert d["spec"]["selector"]["matchLabels"].items() <= labels.items()


@pytest.mark.parametrize(
    "flag",
    [
        "replicaCount=2",
        "server.replicas=2",
        "server.replicaCount=2",
        "autoscaling.enabled=true",
        "worker.replicas=2",
    ],
)
def test_a_replica_value_is_refused(helm: dict[str, str], flag: str) -> None:
    refused("--set", flag)


@pytest.mark.parametrize(
    "flag",
    [
        "existingSecret=",
        "image.repository=",
        "config.kbToml=",
        "secretKeys.pgDsn=",
        "secretKeys.sessionSecret=",
        "image.pullPolicy=Sometimes",
        "image.digest=sha256:abc",
    ],
)
def test_a_broken_value_is_refused(helm: dict[str, str], flag: str) -> None:
    refused("--set", flag)


def test_an_image_needs_a_tag_or_a_digest(helm: dict[str, str]) -> None:
    assert "image needs a tag or a digest" in refused(
        "--set", "image.tag=", "--set", "image.digest="
    )
    digest = "sha256:" + "a" * 64
    image = _pod(_server(render("--set", f"image.digest={digest}")))["containers"][0]["image"]
    assert image.endswith("@" + digest)
    # the control: with no digest, the tag names the image
    tagged = _pod(_server(render()))["containers"][0]["image"]
    assert tagged == "registry.example.test/hivewise:1.0.0rc1"


def test_every_credential_comes_from_the_secret(helm: dict[str, str]) -> None:
    env = _pod(_server(render()))["containers"][0]["env"]
    named = [e for e in env if _CREDENTIAL.search(e["name"])]
    assert {e["name"] for e in named} == SERVER_ENV  # the CI values set every optional key
    for e in named:
        assert "value" not in e
        assert e["valueFrom"]["secretKeyRef"]["name"] == "hivewise-ci"
        assert e["valueFrom"]["secretKeyRef"]["key"] == e["name"]


def test_an_optional_credential_left_empty_sets_no_variable(helm: dict[str, str]) -> None:
    env = _pod(_server(render("--set", "secretKeys.slackBotToken=")))["containers"][0]["env"]
    assert "HIVEWISE_SLACK_BOT_TOKEN" not in {e["name"] for e in env}


def test_the_server_never_gets_the_smtp_password(helm: dict[str, str]) -> None:
    env = _pod(_server(render()))["containers"][0]["env"]
    assert "HIVEWISE_SMTP_PASSWORD" not in {e["name"] for e in env}


def _holds_a_url(text: str) -> bool:
    return "://" in text


def test_the_default_values_hold_no_credential(helm: dict[str, str]) -> None:
    text = (CHART / "values.yaml").read_text()
    assert _holds_a_url("dsn: postgresql://db.example.test/kb")  # the positive control
    assert not _holds_a_url(text)
    values = yaml.safe_load(text)
    assert values["existingSecret"] == "" and values["config"]["kbToml"] == ""
    assert all(v == "" or re.fullmatch(r"[A-Z_]+", v) for v in values["secretKeys"].values())


KB_TOML_REFUSAL = "config.kbToml holds a password; kb.toml names variables, never values"


def _values(tmp_path: Path, dotted: str, value: str) -> str:
    """The path of a new values file setting the one dotted key to `value`. A file, not
    --set, so no --set parsing stands between the value and the chart."""
    __tracebackhide__ = True
    tree: Any = value
    for part in reversed(dotted.split(".")):
        tree = {part: tree}
    path = tmp_path / f"values-{len(list(tmp_path.glob('values-*.yaml')))}.yaml"
    path.write_text(yaml.safe_dump(tree))
    return str(path)


@pytest.mark.parametrize(
    ("line", "password", "clean"),
    [
        (
            'dsn = "postgresql://hivewise:hunter2@db.example.test/kb"',
            "hunter2",
            'dsn = "postgresql://hivewise@db.example.test/kb"',
        ),
        (  # an empty user: the password alone before the host
            'dsn = "postgresql://:e-planted@db.example.test/kb"',
            "e-planted",
            'dsn = "postgresql://db.example.test/kb"',
        ),
        (
            'base_url = "https://user:pw-planted@llm.example.test/v1"',
            "pw-planted",
            'base_url = "https://user@llm.example.test/v1"',
        ),
        (
            'dsn = "postgresql://db.example.test/kb?user=hivewise&password=q-planted"',
            "q-planted",
            'dsn = "postgresql://db.example.test/kb?user=hivewise"',
        ),
        (
            'dsn = "host=db.example.test dbname=kb user=hivewise password=k-planted"',
            "k-planted",
            'dsn = "host=db.example.test dbname=kb user=hivewise"',
        ),
        (
            'dsn = "host=db.example.test PASSWORD = c-planted"',
            "c-planted",
            'password_env = "HIVEWISE_SMTP_PASSWORD"',
        ),
    ],
)
def test_a_kb_toml_with_a_password_is_refused(
    helm: dict[str, str], tmp_path: Path, line: str, password: str, clean: str
) -> None:
    assert password in line  # the positive control: the value sent holds the password
    stderr = refused("-f", _values(tmp_path, "config.kbToml", line + "\n"))
    shown = password in stderr
    assert not shown  # the refusal never repeats the value
    assert KB_TOML_REFUSAL in stderr  # this rule refused it, not some other Helm failure
    # the control: the same line with no password renders, and so does `password_env`
    assert render("-f", _values(tmp_path, "config.kbToml", clean + "\n"))


_DSN = "postgresql://hivewise:hunter3@db.example.test/kb"
_TOKEN = "xoxb-0000-planted-token"  # no Secret key's name holds a dash
_HEX = "deadbeef" * 8  # 64 hex characters starting with a letter: a valid name but for its length


@pytest.mark.parametrize(
    ("key", "planted"),
    [
        ("secretKeys.pgDsn", _DSN),
        ("secretKeys.pgDsn", _TOKEN),
        ("secretKeys.slackBotToken", _DSN),
        ("secretKeys.slackBotToken", _TOKEN),
        ("secretKeys.sessionSecret", _HEX),
        ("existingSecret", _DSN),
    ],
)
def test_a_credential_where_a_key_name_belongs_is_refused(
    helm: dict[str, str], tmp_path: Path, key: str, planted: str
) -> None:
    stderr = refused("-f", _values(tmp_path, key, planted))
    shown = planted in stderr
    assert not shown  # Helm's own schema errors would print it; the chart's message does not
    assert f"{key} must be a name, never a value" in stderr
    assert render("-f", _values(tmp_path, key, "A_NAME" if key != "existingSecret" else "a-name"))


def test_the_config_is_mounted_read_only_and_holds_what_was_given(helm: dict[str, str]) -> None:
    docs = render()
    config = one(docs, "ConfigMap", "hivewise-config")
    given = yaml.safe_load(CI_VALUES.read_text())["config"]
    assert config["data"] == {"kb.toml": given["kbToml"], "owners.toml": given["ownersToml"]}
    mounts = {m["mountPath"]: m for m in _pod(_server(docs))["containers"][0]["volumeMounts"]}
    assert mounts["/config"]["readOnly"] is True
    assert set(mounts) == {"/config", "/tmp"}
    # the listen address and port are the chart's, whatever kb.toml's [server] says
    assert _pod(_server(docs))["containers"][0]["args"] == [
        "server",
        "--dir",
        "/config",
        "--host",
        "0.0.0.0",
        "--port",
        "8787",
    ]


def test_a_config_change_changes_the_pod_template(helm: dict[str, str]) -> None:
    def checksum(*args: str) -> str:
        deployment = _server(render(*args))
        annotation: str = deployment["spec"]["template"]["metadata"]["annotations"][
            "checksum/config"
        ]
        return annotation

    assert checksum() != checksum("--set-string", "config.ownersToml=# changed")
    assert checksum() == checksum()


def test_the_pod_is_locked_down(helm: dict[str, str]) -> None:
    pod = _pod(_server(render()))
    assert pod["automountServiceAccountToken"] is False
    assert pod["securityContext"] == {
        "runAsNonRoot": True,
        "runAsUser": 10001,
        "runAsGroup": 10001,
        "fsGroup": 10001,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    for container in pod["containers"]:
        assert container["securityContext"] == {
            "readOnlyRootFilesystem": True,
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
        }
        assert set(container["resources"]["requests"]) == {"cpu", "memory"}
        # envFrom would hand every key of the Secret to the pod, the SMTP password among them
        assert "envFrom" not in container
    assert "initContainers" not in pod and "hostNetwork" not in pod


def test_the_probes_tolerate_a_blocked_loop(helm: dict[str, str]) -> None:
    c = _pod(_server(render()))["containers"][0]
    for probe in ("startupProbe", "readinessProbe", "livenessProbe"):
        assert c[probe]["httpGet"] == {"path": "/healthz", "port": "http"}
        assert c[probe]["successThreshold"] == 1

    def window(p: str) -> int:
        seconds: int = c[p]["periodSeconds"] * c[p]["failureThreshold"]
        return seconds

    assert window("livenessProbe") == 600 and c["livenessProbe"]["timeoutSeconds"] == 10
    assert window("readinessProbe") == 300 and c["readinessProbe"]["timeoutSeconds"] == 5
    assert window("startupProbe") == 300 and c["startupProbe"]["timeoutSeconds"] == 3
    # One job's worst case before Slack's own calls (decision 42): the screen, embed and
    # answer timeouts of hivewise_core.models, then the Slack client's rate-limit waits.
    job = 120 + 60 + 120 + MAX_WAITS * MAX_WAIT_SECONDS
    assert job == 450 and window("livenessProbe") - job >= 15 * 10  # fifteen 10 s Slack calls


def test_the_service_reaches_the_server_port(helm: dict[str, str]) -> None:
    docs = render()
    service = one(docs, "Service", "hivewise-server")
    assert service["spec"]["type"] == "ClusterIP"
    assert service["spec"]["ports"] == [
        {"name": "http", "port": 8787, "targetPort": "http", "protocol": "TCP"}
    ]
    assert service["spec"]["selector"] == _server(docs)["spec"]["selector"]["matchLabels"]
    assert _pod(_server(docs))["containers"][0]["ports"] == [
        {"name": "http", "containerPort": 8787, "protocol": "TCP"}
    ]


def test_a_cluster_below_the_floor_is_refused(helm: dict[str, str]) -> None:
    refused("--kube-version", "1.24.0")
    assert render("--kube-version", "1.25.0")


# The worker, the ingress and the network policies (Task 11).

WORKER_ENV = {
    "HIVEWISE_PG_DSN",
    "HIVEWISE_SESSION_SECRET",
    "HIVEWISE_SLACK_BOT_TOKEN",
    "HIVEWISE_SMTP_PASSWORD",
    "HIVEWISE_MODEL_API_KEY",
    "HIVEWISE_EMBED_API_KEY",
}


def _worker(docs: list[dict[str, Any]]) -> dict[str, Any]:
    return one(docs, "Deployment", "hivewise-worker")


def _values_file(tmp_path: Path, values: dict[str, Any]) -> str:
    """The path of a new values file holding `values`."""
    path = tmp_path / f"extra-{len(list(tmp_path.glob('extra-*.yaml')))}.yaml"
    path.write_text(yaml.safe_dump(values))
    return str(path)


def test_the_full_rendering_is_exactly_these_objects(helm: dict[str, str]) -> None:
    assert sorted((d["kind"], d["metadata"]["name"]) for d in render()) == [
        ("ConfigMap", "hivewise-config"),
        ("Deployment", "hivewise-server"),
        ("Deployment", "hivewise-worker"),
        ("Ingress", "hivewise"),
        ("NetworkPolicy", "hivewise-server"),
        ("NetworkPolicy", "hivewise-worker"),
        ("Service", "hivewise-server"),
        ("ServiceAccount", "hivewise"),
    ]


def test_the_defaults_render_no_worker_and_no_ingress(helm: dict[str, str]) -> None:
    kinds = [
        d["kind"] for d in render("--set", "worker.enabled=false", "--set", "ingress.enabled=false")
    ]
    assert sorted(kinds) == [
        "ConfigMap",
        "Deployment",
        "NetworkPolicy",
        "Service",
        "ServiceAccount",
    ]
    # and those are the chart's own defaults: only the CI values turn the two on
    values = yaml.safe_load((CHART / "values.yaml").read_text())
    assert values["worker"]["enabled"] is False and values["ingress"]["enabled"] is False
    assert values["networkPolicy"] == {"enabled": True, "serverFrom": []}


def test_the_worker_runs_the_schedule_with_its_own_credentials(helm: dict[str, str]) -> None:
    pod = _pod(_worker(render()))
    c = pod["containers"][0]
    assert c["args"] == ["worker", "--dir", "/config"]
    named = [e for e in c["env"] if _CREDENTIAL.search(e["name"])]
    assert {e["name"] for e in named} == WORKER_ENV
    assert all(
        "value" not in e and e["valueFrom"]["secretKeyRef"]["name"] == "hivewise-ci" for e in named
    )
    assert "ports" not in c
    assert not {"livenessProbe", "readinessProbe", "startupProbe"} & set(c)


def test_the_worker_is_locked_down_as_the_server_is(helm: dict[str, str]) -> None:
    docs = render()
    w, s = _pod(_worker(docs)), _pod(_server(docs))
    assert w["securityContext"] == s["securityContext"]
    assert w["containers"][0]["securityContext"] == s["containers"][0]["securityContext"]
    assert w["automountServiceAccountToken"] is False
    assert all("envFrom" not in container for container in w["containers"])
    # no HIVEWISE_* variables from the namespace's Services, in either pod
    assert w["enableServiceLinks"] is False and s["enableServiceLinks"] is False
    assert "initContainers" not in w and "hostNetwork" not in w
    assert set(w["containers"][0]["resources"]["requests"]) == {"cpu", "memory"}


def test_the_worker_restarts_on_a_config_change(helm: dict[str, str]) -> None:
    def checksum(*args: str) -> str:
        annotations = _worker(render(*args))["spec"]["template"]["metadata"]["annotations"]
        found: str = annotations["checksum/config"]
        return found

    assert checksum() != checksum("--set-string", "config.ownersToml=# changed")


def test_the_worker_mounts_what_the_operator_adds(helm: dict[str, str], tmp_path: Path) -> None:
    extra = _values_file(
        tmp_path,
        {
            "worker": {
                "extraVolumes": [
                    {
                        "name": "meetings",
                        "persistentVolumeClaim": {"claimName": "meetings", "readOnly": True},
                    }
                ],
                "extraVolumeMounts": [
                    {"name": "meetings", "mountPath": "/data/meetings", "readOnly": True}
                ],
            }
        },
    )
    docs = render("-f", extra)
    worker = _pod(_worker(docs))
    mounts = {m["mountPath"]: m for m in worker["containers"][0]["volumeMounts"]}
    assert set(mounts) == {"/config", "/tmp", "/data/meetings"}
    assert mounts["/data/meetings"]["readOnly"] is True and mounts["/config"]["readOnly"] is True
    volumes = {v["name"]: v for v in worker["volumes"]}
    assert set(volumes) == {"config", "tmp", "meetings"}
    assert volumes["meetings"]["persistentVolumeClaim"] == {
        "claimName": "meetings",
        "readOnly": True,
    }
    server = _pod(_server(docs))
    assert {m["mountPath"] for m in server["containers"][0]["volumeMounts"]} == {"/config", "/tmp"}
    assert {v["name"] for v in server["volumes"]} == {"config", "tmp"}


def test_the_ingress_carries_the_rate_limit_and_tls(helm: dict[str, str]) -> None:
    ingress = one(render(), "Ingress", "hivewise")
    assert ingress["metadata"]["annotations"]["example.test/rate-limit"] == "10"
    assert ingress["spec"]["tls"] == [{"hosts": ["kb.example.test"], "secretName": "hivewise-tls"}]
    rule = ingress["spec"]["rules"][0]
    assert rule["host"] == "kb.example.test"
    assert rule["http"]["paths"] == [
        {
            "path": "/",
            "pathType": "Prefix",
            "backend": {"service": {"name": "hivewise-server", "port": {"name": "http"}}},
        }
    ]


def test_the_ingress_takes_its_class_and_other_annotations(
    helm: dict[str, str], tmp_path: Path
) -> None:
    extra = _values_file(
        tmp_path,
        {
            "ingress": {
                "className": "example",
                "annotations": {"example.test/other": "yes", "example.test/rate-limit": "99"},
            }
        },
    )
    ingress = one(render("-f", extra), "Ingress", "hivewise")
    assert ingress["spec"]["ingressClassName"] == "example"
    # the rate limit wins over another annotation of the same name
    assert ingress["metadata"]["annotations"] == {
        "example.test/other": "yes",
        "example.test/rate-limit": "10",
    }
    assert "ingressClassName" not in one(render(), "Ingress", "hivewise")["spec"]


@pytest.mark.parametrize(
    "unset", ["ingress.rateLimitAnnotations=null", "ingress.host=", "ingress.tlsSecretName="]
)
def test_an_ingress_without_a_rate_limit_a_host_or_tls_is_refused(
    helm: dict[str, str], unset: str
) -> None:
    refused("--set", unset)


def test_an_ingress_with_an_empty_rate_limit_is_refused(helm: dict[str, str]) -> None:
    # Decision 8: the chart's default `rateLimitAnnotations: {}` with the Ingress on, and the
    # host and TLS secret valid. `--set-json` replaces the CI values' map with the empty one.
    stderr = refused("--set-json", "ingress.rateLimitAnnotations={}")
    # the rate-limit rule refused it, not some other failure (a minProperties error prints
    # no value)
    assert "rateLimitAnnotations" in stderr and "minProperties" in stderr
    # the control: one rate-limit annotation renders the Ingress
    assert one(render(), "Ingress", "hivewise")["metadata"]["annotations"]


def test_a_disabled_ingress_needs_none_of_them(helm: dict[str, str]) -> None:
    docs = render(
        "--set",
        "ingress.enabled=false",
        "--set",
        "ingress.rateLimitAnnotations=null",
        "--set",
        "ingress.host=",
        "--set",
        "ingress.tlsSecretName=",
    )
    assert "Ingress" not in [d["kind"] for d in docs]


def test_the_network_policies_admit_the_server_port_and_nothing_to_the_worker(
    helm: dict[str, str],
) -> None:
    docs = render()
    server = one(docs, "NetworkPolicy", "hivewise-server")
    assert server["spec"]["policyTypes"] == ["Ingress"]
    server_pods = _server(docs)["spec"]["selector"]["matchLabels"]
    assert server["spec"]["podSelector"]["matchLabels"] == server_pods
    assert server["spec"]["ingress"] == [{"ports": [{"protocol": "TCP", "port": 8787}]}]
    worker = one(docs, "NetworkPolicy", "hivewise-worker")
    assert worker["spec"]["policyTypes"] == ["Ingress"] and worker["spec"]["ingress"] == []
    worker_pods = _worker(docs)["spec"]["selector"]["matchLabels"]
    assert worker["spec"]["podSelector"]["matchLabels"] == worker_pods
    assert server_pods != worker_pods  # each policy selects its own pod only


def test_server_from_narrows_the_server_policy(helm: dict[str, str], tmp_path: Path) -> None:
    peer = {"namespaceSelector": {"matchLabels": {"name": "ingress"}}}
    extra = _values_file(tmp_path, {"networkPolicy": {"serverFrom": [peer]}})
    server = one(render("-f", extra), "NetworkPolicy", "hivewise-server")
    assert server["spec"]["ingress"] == [
        {"from": [peer], "ports": [{"protocol": "TCP", "port": 8787}]}
    ]


def test_the_network_policies_can_be_turned_off(helm: dict[str, str]) -> None:
    docs = render("--set", "networkPolicy.enabled=false")
    assert "NetworkPolicy" not in [d["kind"] for d in docs]


_USERINFO = re.compile(r"://[^/\s:@]*:[^/\s@]+@")  # the user may be empty


def _strings(node: Any, path: tuple[Any, ...] = ()) -> list[tuple[tuple[Any, ...], str]]:
    """Every string value under `node`, with its path; a mapping's keys are not values."""
    if isinstance(node, dict):
        return [found for key, value in node.items() for found in _strings(value, (*path, key))]
    if isinstance(node, list):
        return [found for i, value in enumerate(node) for found in _strings(value, (*path, i))]
    return [(path, node)] if isinstance(node, str) else []


def _as_a_name(path: tuple[Any, ...]) -> bool:
    """A secretKeyRef's key, or an env entry's name: where a Secret key's name belongs."""
    secret_key = path[-3:] == ("valueFrom", "secretKeyRef", "key")
    env_name = len(path) >= 3 and path[-3] == "env" and path[-1] == "name"
    return secret_key or env_name


def credential_shaped(docs: list[dict[str, Any]]) -> list[str]:
    """Where a rendered string holds a URL's password, or equals one of the CI values' Secret
    key names outside a secretKeyRef key or an env name: each as its document's number and
    path, never the value."""
    __tracebackhide__ = True
    names = {v for v in yaml.safe_load(CI_VALUES.read_text())["secretKeys"].values() if v}
    found: list[str] = []
    for index, doc in enumerate(docs):
        for path, text in _strings(doc):
            if _USERINFO.search(text) or (text in names and not _as_a_name(path)):
                found.append(f"document {index} at {'.'.join(map(str, path))}")
    return found


def test_no_rendered_object_holds_a_credential_shaped_value(
    helm: dict[str, str], tmp_path: Path
) -> None:
    # the positive control: a URL with a password and a Secret key's name, each planted in a
    # map the chart passes through, are both found
    planted = _values_file(
        tmp_path,
        {
            "server": {
                "podAnnotations": {
                    "example.test/url": "scheme://u:p@host.example.test",
                    "example.test/name": "HIVEWISE_PG_DSN",
                }
            }
        },
    )
    found = credential_shaped(render("-f", planted))
    assert len(found) == 2 and all(".annotations.example.test/" in f for f in found)
    # the check: the CI rendering holds neither
    leaked = bool(credential_shaped(render()))
    assert not leaked


def test_the_chart_workflow_pins_its_tools_and_refuses_a_skip() -> None:
    job = yaml.safe_load((ROOT / ".github/workflows/chart.yml").read_text())["jobs"]["chart"]
    assert [m["helm"] for m in job["strategy"]["matrix"]["include"]] == ["v3.22.1", "v4.3.2"]
    runs = "\n".join(str(s.get("run", "")) for s in job["steps"])
    assert "896cf63684a42a723d61c980369d6e588330927deb13676ca0d85006dd6da0ea" in str(job)
    assert "d1c0278d46beab79582d7e50f5b3dc206944ba8e577cde618513fd07daa53983" in str(job)
    assert "9bc2bffbf71f261128533edaf912153948b7ff238f9a531ae6d34466ec287883" in runs  # kubeconform
    assert "-kubernetes-version 1.25.0" in runs and "-kubernetes-version 1.36.0" in runs
    assert "helm lint --strict" in runs and "kubeconform -strict" in runs
    assert "-ignore-missing-schemas" not in runs and "skipped" in runs
