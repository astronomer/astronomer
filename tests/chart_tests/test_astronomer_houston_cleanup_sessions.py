"""The Houston CronJob that deletes old auth proxy (BFF) session rows.

It runs `yarn cleanup-sessions` in the Houston image, only while the auth proxy is on, and
needs only DATABASE_URL. It must never receive the session encryption key.
"""

import copy

import pytest
from deepmerge import always_merger

from tests import newest_supported_kube_version, supported_k8s_versions
from tests.utils import get_containers_by_name, get_env_vars_dict
from tests.utils.chart import render_chart

TEMPLATE = "charts/astronomer/templates/houston/cronjobs/houston-cleanup-sessions-cronjob.yaml"
NAME = "release-name-houston-cleanup-sessions"
SESSION_KEY_ENV = "AUTH_PROXY_SESSION_SECRET_KEY"
GENERATED_SESSION_KEY_SECRET = "release-name-houston-auth-proxy-session-key"

AUTH_PROXY_ON = {"global": {"authProxy": {"enabled": True}}}


def with_auth_proxy(values=None):
    """AUTH_PROXY_ON with values merged over it."""
    return always_merger.merge(copy.deepcopy(AUTH_PROXY_ON), values or {})


def render(values=None, kube_version=newest_supported_kube_version, show_only=(TEMPLATE,)):
    """Render with the auth proxy on, plus values."""
    return render_chart(kube_version=kube_version, values=with_auth_proxy(values), show_only=list(show_only))


def secret_names_in_volumes(spec):
    """Names of every Secret a pod mounts, directly or through a projected volume."""
    names = set()
    for volume in spec.get("volumes") or []:
        if "secret" in volume:
            names.add(volume["secret"]["secretName"])
        for source in (volume.get("projected") or {}).get("sources") or []:
            if "secret" in source:
                names.add(source["secret"]["name"])
    return names


def secret_names_in_env(container):
    """Names of every Secret a container's env reads with secretKeyRef or envFrom."""
    names = {
        env["valueFrom"]["secretKeyRef"]["name"]
        for env in container.get("env") or []
        if "secretKeyRef" in (env.get("valueFrom") or {})
    }
    names |= {source["secretRef"]["name"] for source in container.get("envFrom") or [] if "secretRef" in source}
    return names


@pytest.mark.parametrize("kube_version", supported_k8s_versions)
class TestHoustonCleanupSessionsCronJob:
    def test_defaults(self, kube_version):
        docs = render(kube_version=kube_version)

        assert len(docs) == 1
        doc = docs[0]
        assert doc["kind"] == "CronJob"
        assert doc["metadata"]["name"] == NAME
        assert doc["metadata"]["labels"]["component"] == "houston-cleanup"
        assert doc["spec"]["schedule"] == "17 1 * * *"
        assert doc["spec"]["concurrencyPolicy"] == "Forbid"

        template = doc["spec"]["jobTemplate"]["spec"]["template"]
        assert template["metadata"]["labels"]["component"] == "houston-cleanup"
        assert template["metadata"]["labels"]["app"] == "houston-cleanup-sessions"

        spec = template["spec"]
        assert spec["restartPolicy"] == "Never"
        assert spec["serviceAccountName"] == "release-name-houston-bootstrapper"
        cleanup = get_containers_by_name(doc)["cleanup"]
        assert cleanup["args"] == ["yarn", "cleanup-sessions", "--", "--older-than=7", "--batch-size=1000"]
        assert cleanup["securityContext"] == {
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
            "readOnlyRootFilesystem": True,
            "runAsNonRoot": True,
            "runAsUser": 1000,
        }
        assert "DATABASE_URL" in get_env_vars_dict(cleanup["env"])

    def test_custom_values_flow_through(self, kube_version):
        docs = render(
            {"astronomer": {"houston": {"cleanupSessions": {"schedule": "5 4 * * 0", "olderThan": 30, "batchSize": 250}}}},
            kube_version=kube_version,
        )

        assert len(docs) == 1
        doc = docs[0]
        assert doc["spec"]["schedule"] == "5 4 * * 0"
        assert get_containers_by_name(doc)["cleanup"]["args"] == [
            "yarn",
            "cleanup-sessions",
            "--",
            "--older-than=30",
            "--batch-size=250",
        ]


@pytest.mark.parametrize(
    "values",
    [
        pytest.param({}, id="auth-proxy-off-by-default"),
        pytest.param({"global": {"authProxy": {"enabled": False}}}, id="auth-proxy-off"),
        pytest.param(
            with_auth_proxy({"astronomer": {"houston": {"cleanupSessions": {"enabled": False}}}}), id="cleanup-sessions-off"
        ),
        pytest.param(with_auth_proxy({"global": {"plane": {"mode": "data", "domainPrefix": "dp01"}}}), id="data-plane"),
    ],
)
def test_not_rendered(values):
    assert render_chart(kube_version=newest_supported_kube_version, values=values, show_only=[TEMPLATE]) == []


@pytest.mark.parametrize("plane", [{"mode": "unified"}, {"mode": "control", "domainPrefix": "cp01"}], ids=["unified", "control"])
def test_rendered_on_every_control_plane_mode(plane):
    docs = render({"global": {"plane": plane}})
    assert [doc["metadata"]["name"] for doc in docs] == [NAME]


@pytest.mark.parametrize("secrets_from_files", [False, True], ids=["env", "secrets-from-files"])
@pytest.mark.parametrize("session_key_secret", [None, "my-session-key"], ids=["generated-key", "existing-key"])
def test_never_gets_the_session_key(secrets_from_files, session_key_secret):
    values = {"global": {"secretsFromFiles": {"enabled": secrets_from_files}}}
    if session_key_secret:
        values["astronomer"] = {"authProxy": {"sessionSecretKeySecretName": session_key_secret}}
    docs = render(values)

    assert len(docs) == 1
    spec = docs[0]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    # The bootstrapper service account can read every Secret, and mounts its token by default.
    assert spec["automountServiceAccountToken"] is False
    secret_name = session_key_secret or GENERATED_SESSION_KEY_SECRET
    assert secret_name not in secret_names_in_volumes(spec)
    for name, container in get_containers_by_name(docs[0], include_init_containers=True).items():
        assert SESSION_KEY_ENV not in get_env_vars_dict(container.get("env") or []), name
        assert secret_name not in secret_names_in_env(container), name


@pytest.mark.parametrize(
    "policy",
    [
        "charts/astronomer/templates/commander/commander-networkpolicy.yaml",
        "charts/astronomer/templates/registry/registry-networkpolicy.yaml",
    ],
)
def test_network_policies_admit_the_job(policy):
    """Houston's entrypoint waits for Commander and the registry, so their NetworkPolicies must admit
    the job's component label. Otherwise it waits forever, and Forbid skips every later run."""
    docs = render({"global": {"networkPolicy": {"enabled": True}}}, show_only=(TEMPLATE, policy))
    (cronjob,) = (doc for doc in docs if doc["kind"] == "CronJob")
    (network_policy,) = (doc for doc in docs if doc["kind"] == "NetworkPolicy")
    labels = cronjob["spec"]["jobTemplate"]["spec"]["template"]["metadata"]["labels"]
    selector = {"podSelector": {"matchLabels": {"tier": "astronomer", "release": "release-name", "component": labels["component"]}}}

    assert any(selector in rule.get("from", []) for rule in network_policy["spec"]["ingress"])
