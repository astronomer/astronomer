import subprocess

import pytest
import yaml

from tests import supported_k8s_versions
from tests.chart_tests.test_secrets_from_files import SENTINEL
from tests.utils import get_all_features, get_containers_by_name, get_env_vars_dict
from tests.utils.chart import render_chart

AUTH_PROXY_DIR = "charts/astronomer/templates/houston/auth-proxy"
DEPLOYMENT = f"{AUTH_PROXY_DIR}/auth-proxy-deployment.yaml"
SERVICE = f"{AUTH_PROXY_DIR}/auth-proxy-service.yaml"
CONFIGMAP = f"{AUTH_PROXY_DIR}/auth-proxy-configmap.yaml"
HPA = f"{AUTH_PROXY_DIR}/auth-proxy-hpa.yaml"
PDB = f"{AUTH_PROXY_DIR}/auth-proxy-pod-disruption-budget.yaml"
NETWORKPOLICY = f"{AUTH_PROXY_DIR}/auth-proxy-networkpolicy.yaml"
HOUSTON_CONFIGMAP = "charts/astronomer/templates/houston/houston-configmap.yaml"
HOUSTON_DEPLOYMENT = "charts/astronomer/templates/houston/api/houston-deployment.yaml"
HOUSTON_SERVICE = "charts/astronomer/templates/houston/api/houston-service.yaml"
HOUSTON_PDB = "charts/astronomer/templates/houston/api/houston-pod-disruption-budget.yaml"
HOUSTON_NETWORKPOLICY = "charts/astronomer/templates/houston/api/houston-networkpolicy.yaml"

NAME = "release-name-houston-auth-proxy"
PROOF_SECRET = f"{NAME}-proof"
SHARED_SESSION_KEY = "shared-session-key"
ENABLED = {"global": {"authProxy": {"enabled": True}}}

AUTH_PROXY_PEER = {
    "podSelector": {"matchLabels": {"tier": "astronomer", "component": "houston-auth-proxy", "release": "release-name"}}
}

# Every setting off its default: while the proxy is off, none may change the render.
EVERY_AUTH_PROXY_SETTING = {
    "replicas": 7,
    "prismaConnectionLimit": 9,
    "secretsFromFiles": {"enabled": True},
    "sessions": {"cacheTTL": 0, "socketCheckInterval": 5},
    "config": {"foo": "bar"},
    "autoscaling": {"enabled": True},
    "podDisruptionBudget": {"maxUnavailable": 2},
    "sessionSecretKeySecretName": "my-session-key",
    "proofSecretName": "my-proof",
}

# Houston-only inputs that must never reach the auth proxy pod.
HOUSTON_ONLY_INPUTS = {
    "global": {
        "authProxy": {"enabled": True},
        "plane": {"mode": "control"},
        "controlPlaneHA": {
            "enabled": True,
            "globalBaseDomain": "astro.example.com",
            "cpId": "00000000-0000-0000-0000-000000000001",
        },
        "nats": {"jetStream": {"enabled": True, "tls": True}},
        "privateCaCerts": ["private-ca"],
    },
    "astronomer": {
        "authProxy": {"sessionSecretKeySecretName": SHARED_SESSION_KEY},
        "houston": {
            "env": [{"name": "HOUSTON_ONLY", "value": "x"}],
            "secret": [{"envName": "AUTH__OPENID_CONNECT__OKTA__CLIENT_SECRET", "secretName": "okta-secret", "secretKey": "value"}],
        },
    },
}


def by_kind_and_name(docs):
    return {(doc["kind"], doc["metadata"]["name"]): doc for doc in docs}


def pod_secret_names(pod_spec):
    """Every Secret a pod can read, through env, volumes or projected volumes."""
    names = set()
    for container in pod_spec["containers"] + pod_spec.get("initContainers", []):
        for env in container.get("env") or []:
            ref = (env.get("valueFrom") or {}).get("secretKeyRef")
            if ref:
                names.add(ref["name"])
    for volume in pod_spec.get("volumes") or []:
        if "secret" in volume:
            names.add(volume["secret"]["secretName"])
        for source in (volume.get("projected") or {}).get("sources", []):
            if "secret" in source:
                names.add(source["secret"]["name"])
    return names


def selects(selector, labels):
    return selector.items() <= labels.items()


def all_features(plane_mode, enabled=False, auth_proxy=None):
    values = get_all_features()
    values["global"].setdefault("plane", {})["mode"] = plane_mode
    values["global"]["authProxy"] = {"enabled": enabled}
    if auth_proxy:
        values["astronomer"]["authProxy"] = auth_proxy
    return values


def comparable(docs):
    """Docs with the values the chart generates randomly on every render blanked out."""

    def scrub(node):
        if isinstance(node, dict):
            return {key: "<random>" if key.startswith("checksum/") else scrub(value) for key, value in node.items()}
        if isinstance(node, list):
            return [scrub(item) for item in node]
        return node

    def random_data(doc):
        return doc["kind"] == "Secret" or (doc["kind"], doc["metadata"]["name"]) == ("ConfigMap", "release-name-cluster-local-data")

    scrubbed = scrub([{**doc, "data": None, "stringData": None} if random_data(doc) else doc for doc in docs])
    for doc in scrubbed:
        for container in get_containers_by_name(doc).values() if doc["kind"] in ("Deployment", "StatefulSet") else []:
            for env in container.get("env") or []:
                if env["name"] == "REGISTRY_HTTP_SECRET":
                    env["value"] = "<random>"
    return sorted(scrubbed, key=lambda doc: (doc["kind"], doc["metadata"]["name"]))


@pytest.mark.parametrize("plane_mode", ["unified", "control"])
def test_settings_change_nothing_while_off(plane_mode):
    """Settings under astronomer.authProxy change no rendered object while the proxy is off."""
    baseline = render_chart(values=all_features(plane_mode))
    with_settings = render_chart(values=all_features(plane_mode, auth_proxy=EVERY_AUTH_PROXY_SETTING))

    assert comparable(with_settings) == comparable(baseline)


@pytest.mark.parametrize(
    "plane_mode,enabled",
    [("unified", False), ("control", False), ("data", True)],
    ids=["off-unified", "off-control", "on-data-plane"],
)
def test_nothing_renders_while_off(plane_mode, enabled):
    docs = render_chart(values=all_features(plane_mode, enabled=enabled))

    assert not [doc["metadata"]["name"] for doc in docs if "auth-proxy" in doc["metadata"]["name"]]
    docs_by_name = by_kind_and_name(docs)
    houston_config = docs_by_name.get(("ConfigMap", "release-name-houston-config"))
    if houston_config:
        production = yaml.safe_load(houston_config["data"]["production.yaml"])
        assert "authProxy" not in production
        assert "sessions" not in production["auth"]
    houston_policy = docs_by_name.get(("NetworkPolicy", "release-name-houston-policy"))
    if houston_policy:
        assert AUTH_PROXY_PEER not in houston_policy["spec"]["ingress"][0]["from"]


@pytest.mark.parametrize(
    "global_switch,template",
    [("podDisruptionBudgets", PDB), ("networkPolicy", NETWORKPOLICY)],
    ids=["pdb", "networkpolicy"],
)
@pytest.mark.parametrize("switch_on", [True, False], ids=["on", "off"])
def test_pdb_and_networkpolicy_follow_their_global_switches(global_switch, template, switch_on):
    docs = render_chart(
        values={"global": {"authProxy": {"enabled": True}, global_switch: {"enabled": switch_on}}},
        show_only=[template],
    )

    assert len(docs) == int(switch_on)


@pytest.mark.parametrize("secrets_from_files", [False, True], ids=["env", "files"])
def test_pod_gets_only_its_config_and_the_database(secrets_from_files):
    values = {
        **HOUSTON_ONLY_INPUTS,
        "astronomer": {
            **HOUSTON_ONLY_INPUTS["astronomer"],
            "authProxy": {**HOUSTON_ONLY_INPUTS["astronomer"]["authProxy"], "secretsFromFiles": {"enabled": secrets_from_files}},
        },
    }
    docs = render_chart(values=values, show_only=[DEPLOYMENT])

    assert len(docs) == 1
    pod_spec = docs[0]["spec"]["template"]["spec"]
    container = get_containers_by_name(docs[0])["houston-auth-proxy"]
    env = get_env_vars_dict(container["env"])

    secret_names = ["DATABASE_URL", "AUTH_PROXY_TOKEN", "AUTH_PROXY_SESSION_SECRET_KEY"]
    secret_env = {"HOUSTON_SECRETS_FROM_FILES", *(f"{n}_FILE" for n in secret_names)} if secrets_from_files else set(secret_names)
    assert set(env) == {"NODE_ENV", "PRISMA_CONNECTION_LIMIT", *secret_env}
    assert pod_secret_names(pod_spec) == {"release-name-houston-backend", "private-ca", PROOF_SECRET, SHARED_SESSION_KEY}
    assert {v["configMap"]["name"] for v in pod_spec["volumes"] if "configMap" in v} == {f"{NAME}-config"}
    assert {v["name"] for v in pod_spec["volumes"]} == {
        "etc-ssl-certs",
        "tmp",
        "auth-proxy-config",
        "auth-proxy-secrets",
        "private-ca",
    } - (set() if secrets_from_files else {"auth-proxy-secrets"})
    assert not [c["name"] for c in pod_spec["containers"] + pod_spec["initContainers"] if "envFrom" in c]
    assert {m["mountPath"] for m in container["volumeMounts"]} == {
        "/etc/ssl/certs",
        "/tmp",
        "/houston/node_modules/.cache",
        "/houston/config/production.yaml",
        "/houston/config/local-production.yaml",
        "/usr/local/share/ca-certificates/private-ca.pem",
        *({"/etc/astronomer/secrets"} if secrets_from_files else set()),
    }
    if secrets_from_files:
        secret_volume = next(v for v in pod_spec["volumes"] if v["name"] == "auth-proxy-secrets")
        assert [
            item["path"] for source in secret_volume["projected"]["sources"] for item in source["secret"]["items"]
        ] == secret_names
    assert pod_spec["serviceAccountName"] == "default"
    assert pod_spec["automountServiceAccountToken"] is False


def test_only_readiness_depends_on_the_database():
    """A database outage should take pods out of the Service, not restart them in a loop."""
    docs = render_chart(values=ENABLED, show_only=[DEPLOYMENT])
    container = get_containers_by_name(docs[0])["houston-auth-proxy"]

    assert {probe: container[probe]["httpGet"]["path"] for probe in ("startupProbe", "livenessProbe", "readinessProbe")} == {
        "startupProbe": "/bff/healthz",
        "livenessProbe": "/bff/healthz",
        "readinessProbe": "/bff/readyz",
    }


@pytest.mark.parametrize("probe", ["startupProbe", "livenessProbe", "readinessProbe"])
def test_probe_overrides_replace_the_defaults(probe):
    override = {"exec": {"command": ["/bin/true"]}, "periodSeconds": 7}
    docs = render_chart(values={**ENABLED, "astronomer": {"authProxy": {probe: override}}}, show_only=[DEPLOYMENT])

    assert get_containers_by_name(docs[0])["houston-auth-proxy"][probe] == override


def test_pod_rolls_when_the_database_url_changes():
    docs = by_kind_and_name(render_chart(values=ENABLED, show_only=[DEPLOYMENT, HOUSTON_DEPLOYMENT]))
    annotations = {name: doc["spec"]["template"]["metadata"]["annotations"] for (_, name), doc in docs.items()}

    assert (
        annotations[NAME]["checksum/houston-backend-secret"]
        == annotations["release-name-houston"]["checksum/houston-backend-secret"]
    )


@pytest.mark.parametrize("database_url,ready", [(SENTINEL, False), ("postgresql://u:p@db/houston", True)], ids=["sentinel", "real"])
def test_pod_waits_for_houston_to_bootstrap_the_database_url(database_url, ready):
    docs = render_chart(values=ENABLED, show_only=[DEPLOYMENT])
    containers = get_containers_by_name(docs[0], include_init_containers=True)
    gate = containers["wait-for-bootstrap"]
    database_env = [e for e in containers["houston-auth-proxy"]["env"] if e["name"] == "DATABASE_URL"]

    assert gate["env"] == database_env
    result = subprocess.run(gate["command"], env={"DATABASE_URL": database_url}, capture_output=True, check=False)
    assert (result.returncode == 0) is ready


@pytest.mark.parametrize("kube_version", supported_k8s_versions)
def test_houston_and_auth_proxy_selectors_never_overlap(kube_version):
    docs = render_chart(
        kube_version=kube_version,
        values=ENABLED,
        show_only=[DEPLOYMENT, SERVICE, PDB, HOUSTON_DEPLOYMENT, HOUSTON_SERVICE, HOUSTON_PDB],
    )
    docs_by_name = by_kind_and_name(docs)
    proxy_pod = docs_by_name[("Deployment", NAME)]["spec"]["template"]["metadata"]["labels"]
    houston_pod = docs_by_name[("Deployment", "release-name-houston")]["spec"]["template"]["metadata"]["labels"]
    proxy_selectors = [
        docs_by_name[("Deployment", NAME)]["spec"]["selector"]["matchLabels"],
        docs_by_name[("Service", NAME)]["spec"]["selector"],
        docs_by_name[("PodDisruptionBudget", f"{NAME}-pdb")]["spec"]["selector"]["matchLabels"],
    ]
    houston_selectors = [
        docs_by_name[("Service", "release-name-houston")]["spec"]["selector"],
        docs_by_name[("PodDisruptionBudget", "release-name-houston-pdb")]["spec"]["selector"]["matchLabels"],
    ]

    assert all(selects(s, proxy_pod) and not selects(s, houston_pod) for s in proxy_selectors)
    assert all(selects(s, houston_pod) and not selects(s, proxy_pod) for s in houston_selectors)
    assert docs_by_name[("PodDisruptionBudget", f"{NAME}-pdb")]["spec"]["maxUnavailable"] == 1


@pytest.mark.parametrize("kube_version", supported_k8s_versions)
@pytest.mark.parametrize("autoscaling", [False, True], ids=["fixed", "autoscaled"])
def test_replicas_belong_to_the_hpa_while_autoscaling(kube_version, autoscaling):
    docs = render_chart(
        kube_version=kube_version,
        values={**ENABLED, "astronomer": {"authProxy": {"autoscaling": {"enabled": autoscaling}}}},
        show_only=[DEPLOYMENT, HPA],
    )
    docs_by_name = by_kind_and_name(docs)
    deployment = docs_by_name[("Deployment", NAME)]
    hpa = docs_by_name.get(("HorizontalPodAutoscaler", NAME))

    if autoscaling:
        assert "replicas" not in deployment["spec"]
        assert hpa["apiVersion"] == "autoscaling/v2"
        assert hpa["spec"]["scaleTargetRef"] == {"apiVersion": "apps/v1", "kind": "Deployment", "name": NAME}
        assert (hpa["spec"]["minReplicas"], hpa["spec"]["maxReplicas"]) == (2, 6)
    else:
        assert deployment["spec"]["replicas"] == 2
        assert hpa is None


def test_houston_and_auth_proxy_find_each_other():
    docs = render_chart(values=ENABLED, show_only=[DEPLOYMENT, SERVICE, CONFIGMAP, HOUSTON_SERVICE, HOUSTON_CONFIGMAP])
    docs_by_name = by_kind_and_name(docs)
    proxy_service = docs_by_name[("Service", NAME)]
    proxy_port = proxy_service["spec"]["ports"][0]
    houston_service = docs_by_name[("Service", "release-name-houston")]
    houston_config = yaml.safe_load(docs_by_name[("ConfigMap", "release-name-houston-config")]["data"]["production.yaml"])
    proxy_config = yaml.safe_load(docs_by_name[("ConfigMap", f"{NAME}-config")]["data"]["production.yaml"])
    container_ports = get_containers_by_name(docs_by_name[("Deployment", NAME)])["houston-auth-proxy"]["ports"]

    assert houston_config["authProxy"] == {"enabled": True, "serviceName": NAME, "port": proxy_port["port"]}
    assert {
        "name": proxy_port["targetPort"],
        "containerPort": proxy_config["authProxy"]["port"],
        "protocol": "TCP",
    } in container_ports
    houston_port = houston_service["spec"]["ports"][0]["port"]
    assert proxy_config["authProxy"]["houstonUrl"] == f"http://{houston_service['metadata']['name']}:{houston_port}"


@pytest.mark.parametrize(
    "sessions,expected_sessions",
    [
        ({}, {"cacheTTL": 10, "socketCheckInterval": 30}),
        (
            {"cacheTTL": 0, "socketCheckInterval": 5, "ui": {"idle": 900}},
            {"cacheTTL": 0, "socketCheckInterval": 5, "ui": {"idle": 900}},
        ),
    ],
    ids=["defaults", "overridden"],
)
def test_config_shares_sessions_with_houston_and_takes_houston_cors_origins(sessions, expected_sessions):
    docs = render_chart(
        values={
            "global": {
                "authProxy": {"enabled": True},
                "controlPlaneHA": {"enabled": True, "globalBaseDomain": "astro.example.com", "cookieName": "cp1_auth"},
            },
            "astronomer": {
                "authProxy": {
                    "sessions": sessions,
                    "config": {"auth": {"sessions": {"cacheTTL": 1}}},
                    "sessionSecretKeySecretName": SHARED_SESSION_KEY,
                },
                "houston": {"config": {"cors": {"allowedOrigins": ["https://extra.example.com"]}}},
            },
        },
        show_only=[CONFIGMAP, HOUSTON_CONFIGMAP],
    )
    docs_by_name = by_kind_and_name(docs)
    proxy_data = docs_by_name[("ConfigMap", f"{NAME}-config")]["data"]
    proxy_config = yaml.safe_load(proxy_data["production.yaml"])
    houston_config = yaml.safe_load(docs_by_name[("ConfigMap", "release-name-houston-config")]["data"]["production.yaml"])

    assert proxy_config["auth"]["sessions"] == houston_config["auth"]["sessions"] == expected_sessions
    assert proxy_config["cors"]["allowedOrigins"] == ["https://extra.example.com"]
    assert proxy_config["helm"] == {
        key: houston_config["helm"][key] for key in ("baseDomain", "controlPlaneHA", "globalBaseDomain", "cookieName")
    }
    assert yaml.safe_load(proxy_data["local-production.yaml"]) == {"auth": {"sessions": {"cacheTTL": 1}}}


SOCKET_CHECK_INTERVAL_PROBLEM = "socketCheckInterval must be a positive integer (seconds)"
SOCKET_CHECK_INTERVAL_TOO_LONG = "socketCheckInterval must be at most 2147483 seconds, the longest interval Node's timers allow"


def session_values(sessions=None, overrides=None):
    auth_proxy = {"sessions": sessions or {}}
    if overrides:
        auth_proxy["config"] = {"auth": {"sessions": overrides}}
    return {**ENABLED, "astronomer": {"authProxy": auth_proxy}}


@pytest.mark.parametrize(
    "sessions,overrides,problems",
    [
        (
            {"ui": {"idle": 99999}},
            None,
            ["astronomer.authProxy.sessions.ui.idle (99999) must not be greater than houston-api's default ui.absolute (43200)"],
        ),
        (
            {"cli": {"idle": 7200, "absolute": 3600}},
            None,
            [
                "astronomer.authProxy.sessions.cli.idle (7200) must not be greater than astronomer.authProxy.sessions.cli.absolute (3600)"
            ],
        ),
        (
            {"ui": {"absolute": 86400}},
            {"ui": {"absolute": 600}},
            [
                "houston-api's default ui.idle (1800) must not be greater than "
                "astronomer.authProxy.config.auth.sessions.ui.absolute (600)"
            ],
        ),
        (
            {"ui": {"idle": 119}, "cli": {"idle": 60, "absolute": 30}},
            None,
            [
                "astronomer.authProxy.sessions.ui.idle (119) must be at least 120 seconds, "
                "because activity extends it at most once a minute",
                "astronomer.authProxy.sessions.cli.idle (60) must be at least 120 seconds, "
                "because activity extends it at most once a minute",
            ],
        ),
        (
            {"ui": {"idle": "15m", "absolute": 1.5}, "cli": {"absolute": 0}, "cacheTTL": -1},
            None,
            [
                "astronomer.authProxy.sessions.ui.idle must be a positive integer (seconds)",
                "astronomer.authProxy.sessions.ui.absolute must be a positive integer (seconds)",
                "astronomer.authProxy.sessions.cli.absolute must be a positive integer (seconds)",
                "astronomer.authProxy.sessions.cacheTTL must be an integer of 0 or more (seconds)",
            ],
        ),
        (
            None,
            {"cacheTTL": 2.5},
            ["astronomer.authProxy.config.auth.sessions.cacheTTL must be an integer of 0 or more (seconds)"],
        ),
        # A negative value fails the same check as 0, and a fraction the same isInteger as a string, which
        # not-whole-seconds covers in full. The override's name is shown by override-cache-ttl and the
        # override over the timer limit.
        ({"socketCheckInterval": 0}, None, [f"astronomer.authProxy.sessions.{SOCKET_CHECK_INTERVAL_PROBLEM}"]),
        ({"socketCheckInterval": "30s"}, None, [f"astronomer.authProxy.sessions.{SOCKET_CHECK_INTERVAL_PROBLEM}"]),
        ({"socketCheckInterval": 2147484}, None, [f"astronomer.authProxy.sessions.{SOCKET_CHECK_INTERVAL_TOO_LONG}"]),
        (None, {"socketCheckInterval": 2592000}, [f"astronomer.authProxy.config.auth.sessions.{SOCKET_CHECK_INTERVAL_TOO_LONG}"]),
    ],
    ids=[
        "idle-over-default-absolute",
        "idle-over-absolute",
        "override-wins",
        "idle-too-short-to-extend",
        "not-whole-seconds",
        "override-cache-ttl",
        "socket-check-interval-zero",
        "socket-check-interval-string",
        "socket-check-interval-over-timer-limit",
        "override-socket-check-interval-over-timer-limit",
    ],
)
def test_render_refuses_sessions_the_auth_proxy_would_refuse(sessions, overrides, problems):
    """Settings houston-api rejects at startup fail the render instead, naming where each value came from."""
    with pytest.raises(subprocess.CalledProcessError) as error:
        render_chart(values=session_values(sessions, overrides), show_only=[CONFIGMAP])

    assert f"the auth proxy would refuse to start: {'; '.join(problems)}" in error.value.stderr.decode()


@pytest.mark.parametrize(
    "sessions,overrides",
    [
        ({"ui": {"idle": 43200}, "cli": {"idle": 43200}}, None),
        ({"ui": {"idle": 120, "absolute": 120}}, None),
        ({"ui": {"idle": 1_000_000, "absolute": 1_000_000}, "cacheTTL": 0}, None),
        ({"ui": {"idle": 50000}}, {"ui": {"absolute": 86400}}),
        ({"ui": False}, {"ui": {"idle": 900, "absolute": 3600}}),
        ({"socketCheckInterval": 1}, None),
        ({"socketCheckInterval": 86400}, None),
        ({"socketCheckInterval": 2147483}, None),
        ({"socketCheckInterval": 0}, {"socketCheckInterval": 60}),
    ],
    ids=[
        "idle-equals-default-absolute",
        "shortest-idle",
        "large-values-and-no-cache",
        "override-raises-absolute",
        "override-replaces-a-non-map",
        "shortest-socket-check-interval",
        "long-socket-check-interval",
        "longest-socket-check-interval",
        "override-replaces-socket-check-interval",
    ],
)
def test_render_accepts_sessions_the_auth_proxy_accepts(sessions, overrides):
    docs = render_chart(values=session_values(sessions, overrides), show_only=[CONFIGMAP])

    assert yaml.safe_load(docs[0]["data"]["production.yaml"])["auth"]["sessions"] == {
        "cacheTTL": 10,
        "socketCheckInterval": 30,
        **sessions,
    }


@pytest.mark.parametrize(
    "auth_proxy,problems",
    [
        ({"config": {"auth": {"sessions": {"ui": False}}}}, ["astronomer.authProxy.config.auth.sessions.ui must be a map"]),
        ({"config": {"auth": {"sessions": False}}}, ["astronomer.authProxy.config.auth.sessions must be a map"]),
        ({"config": {"auth": False}}, ["astronomer.authProxy.config.auth must be a map"]),
        ({"config": "x"}, ["astronomer.authProxy.config must be a map"]),
        ({"sessions": "x"}, ["astronomer.authProxy.sessions must be a map"]),
        (
            {"sessions": {"cli": []}, "config": {"auth": {"sessions": {"ui": None}}}},
            ["astronomer.authProxy.config.auth.sessions.ui must be a map", "astronomer.authProxy.sessions.cli must be a map"],
        ),
        (
            {"sessions": {"ui": False}, "config": {"auth": {"sessions": {"ui": {"idle": 900}}}}},
            ["astronomer.authProxy.sessions.ui must be a map"],
        ),
    ],
    ids=["override-client", "override-sessions", "override-auth", "override-root", "sessions", "both-layers", "fallen-through-to"],
)
def test_render_refuses_session_settings_that_are_not_maps(auth_proxy, problems):
    """A value that is not a map where the path needs one replaces the whole object in node-config's
    merge, so the render fails instead of checking a lower layer's value. Each is named once, and the
    values beneath it are not checked. The last case sets ui.idle in the override but takes ui.absolute
    from authProxy.sessions, where ui is false."""
    with pytest.raises(subprocess.CalledProcessError) as error:
        render_chart(values={**ENABLED, "astronomer": {"authProxy": auth_proxy}}, show_only=[CONFIGMAP])

    reported = error.value.stderr.decode().split("the auth proxy would refuse to start: ", 1)[1].splitlines()[0]
    assert reported == "; ".join(problems)


@pytest.mark.parametrize(
    "plane_mode,enabled",
    [("unified", False), ("data", True)],
    ids=["off", "on-data-plane"],
)
def test_sessions_are_not_checked_without_an_auth_proxy(plane_mode, enabled):
    values = {
        "global": {"plane": {"mode": plane_mode}, "authProxy": {"enabled": enabled}},
        "astronomer": {"authProxy": {"sessions": {"ui": {"idle": 99999}, "cacheTTL": -1, "socketCheckInterval": 0}}},
    }

    assert render_chart(values=values)


MONITORING_SIDECARS_PEER = {
    "podSelector": {
        "matchLabels": {"tier": "monitoring", "release": "release-name"},
        "matchExpressions": [{"key": "component", "operator": "In", "values": ["grafana", "prometheus", "alertmanager"]}],
    }
}
AIRFLOW_SIDECARS_PEER = {
    "namespaceSelector": {},
    "podSelector": {
        "matchExpressions": [{"key": "component", "operator": "In", "values": ["webserver", "api-server", "flower", "dag-server"]}],
        "matchLabels": {"tier": "airflow"},
    },
}
MCP_SERVER_PEER = {"podSelector": {"matchLabels": {"tier": "astronomer", "component": "mcp-server", "release": "release-name"}}}


@pytest.mark.parametrize(
    "topology_values,astronomer_values,is_unified",
    [
        ({"plane": {"mode": "unified"}}, {}, True),
        ({"plane": {"mode": "control"}}, {}, False),
        (
            {
                "plane": {"mode": "control"},
                "controlPlaneHA": {
                    "enabled": True,
                    "globalBaseDomain": "astro.example.com",
                    "cpId": "00000000-0000-0000-0000-000000000001",
                },
            },
            {"authProxy": {"sessionSecretKeySecretName": SHARED_SESSION_KEY}},
            False,
        ),
    ],
    ids=["unified", "split", "cp-ha"],
)
@pytest.mark.parametrize(
    "auth_sidecar,ingress_peers",
    [
        (
            {"enabled": False},
            [{"podSelector": {"matchLabels": {"tier": "nginx", "component": "cp-ingress-controller", "release": "release-name"}}}],
        ),
        (
            {"enabled": True},
            [{"namespaceSelector": {"matchLabels": {"network.openshift.io/policy-group": "ingress"}}}],
        ),
        (
            {"enabled": True, "ingressAllowedNamespaces": ["astro", "ingress-namespace"]},
            [
                {"namespaceSelector": {"matchLabels": {"network.openshift.io/policy-group": "ingress"}}},
                {
                    "namespaceSelector": {
                        "matchExpressions": [
                            {"key": "kubernetes.io/metadata.name", "operator": "In", "values": ["astro", "ingress-namespace"]}
                        ]
                    }
                },
            ],
        ),
    ],
    ids=["ingress-nginx", "auth-sidecar", "auth-sidecar-allowed-namespaces"],
)
def test_ingress_reaches_the_auth_proxy_and_the_auth_proxy_reaches_houston(
    topology_values, astronomer_values, is_unified, auth_sidecar, ingress_peers
):
    values = {"global": {**topology_values, "authProxy": {"enabled": True}, "authSidecar": auth_sidecar}}
    if astronomer_values:
        values["astronomer"] = astronomer_values
    docs = render_chart(
        values=values,
        show_only=[NETWORKPOLICY, HOUSTON_NETWORKPOLICY],
    )
    docs_by_name = by_kind_and_name(docs)
    proxy_policy = docs_by_name[("NetworkPolicy", f"{NAME}-policy")]["spec"]
    houston_peers = docs_by_name[("NetworkPolicy", "release-name-houston-policy")]["spec"]["ingress"][0]["from"]

    expected_proxy_peers = list(ingress_peers)
    if auth_sidecar["enabled"]:
        expected_proxy_peers.append(MONITORING_SIDECARS_PEER)
        if is_unified:
            expected_proxy_peers.append(AIRFLOW_SIDECARS_PEER)

    assert proxy_policy["podSelector"]["matchLabels"] == AUTH_PROXY_PEER["podSelector"]["matchLabels"]
    assert proxy_policy["ingress"] == [{"from": expected_proxy_peers, "ports": [{"protocol": "TCP", "port": 8872}]}]
    assert AUTH_PROXY_PEER in houston_peers
    for peer in ingress_peers:
        assert peer not in houston_peers


@pytest.mark.parametrize("auth_proxy_enabled", [False, True], ids=["bff-off", "bff-on"])
def test_houston_networkpolicy_renders_when_auth_proxy_on_even_if_global_network_policy_disabled(auth_proxy_enabled):
    docs = render_chart(
        values={"global": {"authProxy": {"enabled": auth_proxy_enabled}, "networkPolicy": {"enabled": False}}},
        show_only=[HOUSTON_NETWORKPOLICY],
    )
    assert len(docs) == int(auth_proxy_enabled)
    if auth_proxy_enabled:
        houston_peers = docs[0]["spec"]["ingress"][0]["from"]
        assert AUTH_PROXY_PEER in houston_peers
        assert {
            "podSelector": {"matchLabels": {"tier": "nginx", "component": "cp-ingress-controller", "release": "release-name"}}
        } not in houston_peers


@pytest.mark.parametrize("plane_mode", ["unified", "control"])
@pytest.mark.parametrize("auth_proxy_enabled", [False, True], ids=["bff-off", "bff-on"])
def test_mcp_server_moves_from_houston_to_auth_proxy_networkpolicy(plane_mode, auth_proxy_enabled):
    docs = render_chart(
        values={
            "global": {"plane": {"mode": plane_mode}, "authProxy": {"enabled": auth_proxy_enabled}},
            "astronomer": {"mcpServer": {"enabled": True}},
        },
        show_only=[NETWORKPOLICY, HOUSTON_NETWORKPOLICY],
    )
    docs_by_name = by_kind_and_name(docs)
    houston_peers = docs_by_name[("NetworkPolicy", "release-name-houston-policy")]["spec"]["ingress"][0]["from"]

    assert (MCP_SERVER_PEER in houston_peers) is (not auth_proxy_enabled)
    if auth_proxy_enabled:
        proxy_peers = docs_by_name[("NetworkPolicy", f"{NAME}-policy")]["spec"]["ingress"][0]["from"]
        assert MCP_SERVER_PEER in proxy_peers
    else:
        assert ("NetworkPolicy", f"{NAME}-policy") not in docs_by_name
