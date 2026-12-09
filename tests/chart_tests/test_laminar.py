from copy import deepcopy
from pathlib import Path

import jmespath
import pytest
from deepmerge import always_merger

from tests import git_root_dir, supported_k8s_versions
from tests.utils import get_containers_by_name, get_docs_by_kind_and_name, get_env_vars_dict, get_helm_lifecycle_annotations
from tests.utils.chart import generate_helm_release_name, render_chart


def _templates(subdir=""):
    root = Path(f"{git_root_dir}/charts/laminar/templates/{subdir}")
    found = sorted(str(x.relative_to(git_root_dir)) for x in root.glob("**/*.yaml") if not x.name.startswith("_"))
    assert found, f"no templates under {root}"
    return found


LAMINAR_TEMPLATES = _templates()
LAMINAR_HYPEVISOR_TEMPLATES = _templates("hypervisor")
LAMINAR_APISERVER_TEMPLATES = _templates("apiserver")
LAMINAR_BOOTSTRAPPER_TEMPLATES = _templates("bootstrapper")
LAMINAR_ENV_CONFIGMAP_TEMPLATE = "charts/laminar/templates/configmap.yaml"

APISERVER_DEPLOYMENT_TEMPLATE = "charts/laminar/templates/apiserver/apiserver-deployment.yaml"
HYPERVISOR_DEPLOYMENT_TEMPLATE = "charts/laminar/templates/hypervisor/hypervisor-deployment.yaml"
BOOTSTRAPPER_ROLEBINDING_TEMPLATE = "charts/laminar/templates/bootstrapper/laminar-bootstrapper-rolebinding.yaml"
APISERVER_NETWORKPOLICY_TEMPLATE = "charts/laminar/templates/apiserver/apiserver-networkpolicy.yaml"

# Long enough that "<release>-laminar-<component>" passes the 63 characters laminar.fullname
# truncates at, so resources end up with names no caller can spell by hand.
LONG_RELEASE_NAME_LENGTH = 50

# The two pods laminar runs. Anything shared between them is parametrized over the pair rather
# than checked on one of them: each deployment template includes the shared pieces itself, so a
# template is free to forget one and a single-template test would not notice.
LAMINAR_DEPLOYMENTS = [
    pytest.param(APISERVER_DEPLOYMENT_TEMPLATE, "laminar-apiserver", id="apiserver"),
    pytest.param(HYPERVISOR_DEPLOYMENT_TEMPLATE, "laminar-hypervisor", id="hypervisor"),
]

BYO_BACKEND_SECRET = {"laminar": {"databaseBootstrapper": {"backendSecretName": "my-secret"}}}

EXPECTED_CONTAINER_SECURITY_CONTEXT = {
    "allowPrivilegeEscalation": False,
    "capabilities": {"drop": ["ALL"]},
    "readOnlyRootFilesystem": True,
    "runAsNonRoot": True,
    "runAsUser": 65534,
}


def laminar_values(*overrides, plane_mode="data"):
    """Return values that render laminar, with any overrides deep merged on top."""
    values = {"global": {"laminar": {"enabled": True}, "plane": {"mode": plane_mode}}}
    for override in overrides:
        always_merger.merge(values, deepcopy(override))
    return values


@pytest.mark.parametrize(
    "kube_version",
    supported_k8s_versions,
)
class TestLaminar:
    def test_laminar_disabled_by_default(self, kube_version):
        """Test that laminar is disabled by default."""
        docs = render_chart(kube_version=kube_version)

        laminar_docs = [
            doc for doc in docs if str(doc.get("metadata", {}).get("labels", {}).get("chart", "")).startswith("laminar-")
        ]
        assert not laminar_docs

    @pytest.mark.parametrize("plane_mode", ["control", "unified"])
    def test_laminar_gated_by_plane_mode(self, kube_version, plane_mode):
        """Test that laminar renders only when the plane is data/unified."""
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"laminar": {"enabled": True}, "plane": {"mode": plane_mode}}},
            show_only=LAMINAR_TEMPLATES,
        )

        if plane_mode == "control":
            assert len(docs) == 0
        else:
            assert len(docs) > 0

    def test_laminar_removed_with_the_release(self, kube_version):
        """Test that laminar's objects are ordinary release objects, so a rollback to a chart without laminar deletes them.

        The database and backend secret the bootstrapper creates at runtime are not release objects and stay behind.
        """
        docs = render_chart(kube_version=kube_version, values=laminar_values(), show_only=LAMINAR_TEMPLATES)

        assert docs
        annotated = {
            f"{doc['kind']}/{doc['metadata']['name']}": get_helm_lifecycle_annotations(doc)
            for doc in docs
            if get_helm_lifecycle_annotations(doc)
        }
        assert not annotated

    @pytest.mark.parametrize("plane_mode", ["unified", "data"])
    def test_laminar_hypervisor_defaults_when_enabled(self, kube_version, plane_mode):
        """Test that laminar renders only when the plane is data or unified."""
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"laminar": {"enabled": True}, "plane": {"mode": plane_mode}}},
            show_only=[*LAMINAR_HYPEVISOR_TEMPLATES, LAMINAR_ENV_CONFIGMAP_TEMPLATE],
        )
        assert len(docs) == 11
        by_kind_and_name = get_docs_by_kind_and_name(docs)
        hypervisor_deployment = by_kind_and_name["deployment_laminar_hypervisor"]
        assert hypervisor_deployment["apiVersion"] == "apps/v1"
        assert hypervisor_deployment["metadata"]["name"] == "release-name-laminar-hypervisor"
        assert hypervisor_deployment["spec"]["template"]["spec"]["serviceAccountName"] == "release-name-laminar-hypervisor"
        c_by_name = get_containers_by_name(hypervisor_deployment, include_init_containers=True)
        assert set(c_by_name) == {"laminar-hypervisor", "laminar-bootstrapper"}
        assert c_by_name["laminar-hypervisor"]["securityContext"] == EXPECTED_CONTAINER_SECURITY_CONTEXT
        assert c_by_name["laminar-hypervisor"]["resources"] == {
            "requests": {"cpu": "200m", "memory": "256Mi"},
            "limits": {"cpu": "1", "memory": "1Gi"},
        }
        hypervisor_container_env = get_env_vars_dict(c_by_name["laminar-hypervisor"]["env"])
        assert hypervisor_container_env["LAMINAR_JWT_ISSUER"] == "local"
        assert hypervisor_container_env["LAMINAR_JWT_AUDIENCE"] == "astronomer-ee"
        jwks_ref = c_by_name["laminar-hypervisor"]["env"]
        laminar_jwks = next(e for e in jwks_ref if e["name"] == "LAMINAR_JWKS")
        assert laminar_jwks["valueFrom"]["secretKeyRef"] == {
            "name": "release-name-commander-signing-cert",
            "key": "tls.crt",
        }
        annotations = hypervisor_deployment["spec"]["template"]["metadata"]["annotations"]
        assert "checksum/commander-jwks-secret" in annotations

        hypervisor_service = by_kind_and_name["service_laminar_hypervisor"]
        assert hypervisor_service["kind"] == "Service"
        assert hypervisor_service["metadata"]["name"] == "release-name-laminar-hypervisor"
        assert hypervisor_service["metadata"]["labels"] == {
            "component": "hypervisor",
            "release": "release-name",
            "chart": "laminar-0.12.0",
            "heritage": "Helm",
            "tier": "laminar",
            "plane": plane_mode,
            "app.kubernetes.io/name": "hypervisor",
        }
        assert hypervisor_service["spec"]["type"] == "ClusterIP"
        assert hypervisor_service["spec"]["ports"] == [
            {"name": "http", "protocol": "TCP", "port": 8000, "targetPort": "http", "appProtocol": "http"},
        ]
        volume_mount_search_result = jmespath.search(
            "spec.template.spec.containers[*].volumeMounts[?name == 'laminar-env']",
            hypervisor_deployment,
        )
        expected_hypervisor_volume_mounts_result = [
            [
                {
                    "mountPath": "/laminar.env",
                    "name": "laminar-env",
                    "subPath": "laminar.env",
                    "readOnly": True,
                }
            ]
        ]
        assert volume_mount_search_result == expected_hypervisor_volume_mounts_result

        env_lines = by_kind_and_name["configmap_laminar_env"]["data"]["laminar.env"].strip().splitlines()
        env_vars = dict(line.split("=", 1) for line in env_lines)
        assert env_vars == {
            "laminar_scaling__dry_run_strategy": "NEVER",
            "laminar_apply_custom_ddl": "True",
            "laminar_hypervisor__enable_healers": "False",
            "laminar_hypervisor__enable_health_incidents": "False",
            "laminar_hypervisor__configmap_metrics_enabled": "False",
            "laminar_hypervisor__configmap_metrics_use_informer": "False",
            "laminar_hypervisor__queued_task_second_threshold": "480",
            "laminar_hypervisor__disabled_metrics_csv": '""',
            "laminar_hypervisor__dry_run_healers_csv": "CatatonicWorkerTerminator",
            "laminar_cluster_domain": "cluster.local",
            "laminar_remote_metadata__url": "https://houston.example.com/v1/updates/laminar",
            "laminar_remote_metadata__runtime_versions_url": "https://houston.example.com/v1/updates/astronomer-runtime",
        }

    @pytest.mark.parametrize("values", [{}, {"laminar": {"hypervisor": {"replicas": 3}}}], ids=["default", "override"])
    def test_laminar_hypervisor_replicas_is_always_one(self, kube_version, values):
        """Only ever one hypervisor: multiple would all try to scale all airflows, so
        replicas is hardcoded and user overrides must not take effect."""
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values(values),
            show_only=[HYPERVISOR_DEPLOYMENT_TEMPLATE],
        )
        assert len(docs) == 1
        assert docs[0]["spec"]["replicas"] == 1

    def test_laminar_apiserver_keeps_houston_auth(self, kube_version):
        """The shared laminar.env helper drives both deployments, so guard that the
        commander/local-issuer override applies to the hypervisor ONLY
        the api-server stays on the Houston user-facing JWT
        and gains no local-issuer LAMINAR_JWKS override."""
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values(),
            show_only=[APISERVER_DEPLOYMENT_TEMPLATE],
        )
        assert len(docs) == 1
        env = get_env_vars_dict(get_containers_by_name(docs[0])["laminar-apiserver"]["env"])
        assert env["LAMINAR_JWT_ISSUER"] == "https://houston.example.com/v2"
        assert env["LAMINAR_JWT_AUDIENCE"] == "laminar:api"
        assert "LAMINAR_JWKS" not in env

    @pytest.mark.parametrize("plane_mode", ["unified", "data"])
    def test_laminar_hypervisor_releasename_overrides_when_enabled(self, kube_version, plane_mode):
        """Test that a long release name truncates consistently across the hypervisor's resources."""
        release_name = generate_helm_release_name(length=LONG_RELEASE_NAME_LENGTH)
        expected_name = f"{release_name}-laminar-hypervisor"[:63]

        docs = render_chart(
            name=release_name,
            kube_version=kube_version,
            values={"global": {"laminar": {"enabled": True}, "plane": {"mode": plane_mode}}},
            show_only=LAMINAR_HYPEVISOR_TEMPLATES,
        )

        hypervisor_deployment = next(doc for doc in docs if doc["kind"] == "Deployment")
        assert hypervisor_deployment["metadata"]["name"] == expected_name
        assert hypervisor_deployment["spec"]["template"]["spec"]["serviceAccountName"] == expected_name

        hypervisor_service = next(doc for doc in docs if doc["kind"] == "Service")
        assert hypervisor_service["metadata"]["name"] == expected_name

    @pytest.mark.parametrize("plane_mode", ["unified", "data"])
    def test_laminar_bootstrapper_rbac_objects(self, kube_version, plane_mode):
        """Test the RBAC that lets the bootstrapper write the backend secret.

        Helm installs a Role and a RoleBinding ahead of a Deployment, and an init container that
        starts before them simply retries, so these need no hook ordering of their own.
        """
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values(plane_mode=plane_mode),
            show_only=LAMINAR_BOOTSTRAPPER_TEMPLATES,
        )
        assert len(docs) == len(LAMINAR_BOOTSTRAPPER_TEMPLATES)
        by_kind = {doc["kind"]: doc for doc in docs}
        assert set(by_kind) == {"Role", "RoleBinding"}
        assert by_kind["Role"]["metadata"]["name"] == "release-name-laminar-bootstrapper-role"
        assert by_kind["Role"]["rules"] == [
            {"apiGroups": [""], "resources": ["secrets"], "verbs": ["list", "get", "create", "patch"]}
        ]

    @pytest.mark.parametrize(
        "template,expected_init_containers",
        [
            pytest.param(
                APISERVER_DEPLOYMENT_TEMPLATE,
                ["laminar-bootstrapper", "etc-ssl-certs-copier"],
                id="apiserver",
            ),
            pytest.param(HYPERVISOR_DEPLOYMENT_TEMPLATE, ["laminar-bootstrapper"], id="hypervisor"),
        ],
    )
    def test_laminar_bootstrapper_init_container(self, kube_version, template, expected_init_containers):
        """Test the bootstrapper init container that creates the laminar database.

        It runs on every pod start rather than once per release, so it has to stay idempotent, and
        it must not carry a startupProbe: Kubernetes rejects one on a non-sidecar init container,
        and the hook Job this replaced did define one.
        """
        docs = render_chart(kube_version=kube_version, values=laminar_values(), show_only=[template])

        assert len(docs) == 1
        pod_spec = docs[0]["spec"]["template"]["spec"]
        assert [container["name"] for container in pod_spec["initContainers"]] == expected_init_containers
        bootstrapper = get_containers_by_name(docs[0], include_init_containers=True)["laminar-bootstrapper"]
        assert bootstrapper["image"].startswith("quay.io/astronomer/ap-db-bootstrapper:")
        assert bootstrapper["imagePullPolicy"] == "IfNotPresent"
        # Both pods size the bootstrapper from apiServer.resources, so on the hypervisor the init
        # container asks for more CPU (400m) than the hypervisor container it precedes (200m), and
        # the pod's effective request follows the larger of the two.
        assert bootstrapper["resources"] == {
            "requests": {"cpu": "400m", "memory": "256Mi"},
            "limits": {"cpu": "1", "memory": "1Gi"},
        }
        assert "startupProbe" not in bootstrapper
        assert get_env_vars_dict(bootstrapper["env"]) == {
            "BOOTSTRAP_DB": {"secretKeyRef": {"name": "astronomer-bootstrap", "key": "connection"}},
            "DB_NAME": "release-name-laminar",
            "SECRET_NAME": "release-name-laminar-backend",
            "NAMESPACE": "default",
            "IN_CLUSTER": "true",
        }

    @pytest.mark.parametrize("template,app_container", LAMINAR_DEPLOYMENTS)
    def test_laminar_bootstrapper_writes_the_secret_the_pod_reads(self, kube_version, template, app_container):
        """Test that the secret the bootstrapper creates is the one its own pod consumes.

        The two names are produced independently: SECRET_NAME on the init container, and the
        LAMINAR_DATABASE_URL secretKeyRef on the app container. Nothing in the chart forces them to
        agree. If they diverge the init container reports success and the app container waits on a
        secret that will never exist, so the pod sits in a CreateContainerConfigError loop with
        nothing in the release naming the cause.
        """
        docs = render_chart(kube_version=kube_version, values=laminar_values(), show_only=[template])

        assert len(docs) == 1
        c_by_name = get_containers_by_name(docs[0], include_init_containers=True)
        written = get_env_vars_dict(c_by_name["laminar-bootstrapper"]["env"])["SECRET_NAME"]
        read = get_env_vars_dict(c_by_name[app_container]["env"])["LAMINAR_DATABASE_URL"]["secretKeyRef"]["name"]
        assert written == read == "release-name-laminar-backend"

    def test_laminar_bootstrapper_rolebinding_names_the_running_service_accounts(self, kube_version):
        """Test that the RoleBinding grants the service accounts the component pods actually use.

        The bootstrapper has no pod, and so no service account, of its own any more: it inherits
        whichever one its host pod runs as. A subject naming anything else leaves it unable to
        create the backend secret, and the symptom is pods stuck in Init rather than a failed hook.
        """
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values(),
            show_only=[BOOTSTRAPPER_ROLEBINDING_TEMPLATE, APISERVER_DEPLOYMENT_TEMPLATE, HYPERVISOR_DEPLOYMENT_TEMPLATE],
        )

        assert len(docs) == 3
        rolebinding = next(doc for doc in docs if doc["kind"] == "RoleBinding")
        running = {doc["spec"]["template"]["spec"]["serviceAccountName"] for doc in docs if doc["kind"] == "Deployment"}
        assert {subject["name"] for subject in rolebinding["subjects"]} == running
        assert running == {"release-name-laminar-api-server", "release-name-laminar-hypervisor"}
        assert all(subject["kind"] == "ServiceAccount" for subject in rolebinding["subjects"])
        assert all(subject["namespace"] == "default" for subject in rolebinding["subjects"])
        assert rolebinding["roleRef"]["name"] == "release-name-laminar-bootstrapper-role"

    @pytest.mark.parametrize("template,app_container", LAMINAR_DEPLOYMENTS)
    def test_laminar_bootstrapper_skipped_with_byo_backend_secret(self, kube_version, template, app_container):
        """Test that a customer-supplied backend secret leaves no bootstrapper to run."""
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values(BYO_BACKEND_SECRET),
            show_only=[template],
        )

        assert len(docs) == 1
        assert "initContainers" not in docs[0]["spec"]["template"]["spec"]

    def test_laminar_bootstrapper_rbac_skipped_with_byo_backend_secret(self, kube_version):
        """Test that nothing is granted secret write in the namespace when nothing bootstraps.

        The hypervisor deployment is in show_only only to give helm a document to return: with the
        RBAC templates alone rendering empty, helm fails the whole command rather than returning
        nothing.
        """
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values(BYO_BACKEND_SECRET),
            show_only=[*LAMINAR_BOOTSTRAPPER_TEMPLATES, HYPERVISOR_DEPLOYMENT_TEMPLATE],
        )

        assert [doc["kind"] for doc in docs] == ["Deployment"]

    @pytest.mark.parametrize("template,app_container", LAMINAR_DEPLOYMENTS)
    def test_laminar_database_url_with_byo_backend_secret(self, kube_version, template, app_container):
        """Test that a supplied backend secret is the one laminar reads.

        A single value both skips the bootstrapper and names the secret. Were it only to do the
        first, laminar would go on reading the generated name that nothing now creates, and the
        pods would wait on a secret that never appears.
        """
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values(BYO_BACKEND_SECRET),
            show_only=[template],
        )

        assert len(docs) == 1
        c_by_name = get_containers_by_name(docs[0])
        env_vars = get_env_vars_dict(c_by_name[app_container]["env"])
        assert env_vars["LAMINAR_DATABASE_URL"]["secretKeyRef"] == {"name": "my-secret", "key": "connection"}

    @pytest.mark.parametrize(
        "extra_values,expected_pull_secrets",
        [
            ({}, None),
            (
                {"laminar": {"imagePullSecrets": [{"name": "quay-pull-secret"}]}},
                [{"name": "quay-pull-secret"}],
            ),
            (
                {
                    "global": {
                        "privateRegistry": {
                            "enabled": True,
                            "repository": "my.registry/astro",
                            "secretName": "private-registry-secret",
                        }
                    },
                    "laminar": {"imagePullSecrets": [{"name": "quay-pull-secret"}]},
                },
                [{"name": "private-registry-secret"}],
            ),
        ],
        ids=["unset", "explicit", "private-registry-wins"],
    )
    def test_laminar_image_pull_secrets(self, kube_version, extra_values, expected_pull_secrets):
        """Test that every laminar pod gets the pull secret, and that privateRegistry takes precedence.

        Both templates are rendered together because the pull secret comes from a shared helper:
        testing one would prove the helper works while leaving the other free to forget to call it.

        The precedence case sets both sources at once. That combination is the one that silently
        pulls the wrong image if it ever inverts, because privateRegistry also rewrites the
        repository, so the secret and the image have to agree on which source won.
        """
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values(extra_values),
            show_only=[APISERVER_DEPLOYMENT_TEMPLATE, HYPERVISOR_DEPLOYMENT_TEMPLATE],
        )

        assert len(docs) == 2
        for doc in docs:
            pod_spec = doc["spec"]["template"]["spec"]
            assert pod_spec.get("imagePullSecrets") == expected_pull_secrets, (
                f"unexpected imagePullSecrets on {doc['kind']}/{doc['metadata']['name']}"
            )

    @pytest.mark.parametrize(
        "extra_values,expected_image",
        [
            (
                {"laminar": {"images": {"laminar": {"repository": "quay.io/astronomer/laminar", "tag": "1.0.0-rc1"}}}},
                "quay.io/astronomer/laminar:1.0.0-rc1",
            ),
            (
                {
                    "global": {"privateRegistry": {"enabled": True, "repository": "my.registry/astro"}},
                    "laminar": {"images": {"laminar": {"repository": "quay.io/astronomer/laminar", "tag": "1.0.0-rc1"}}},
                },
                "my.registry/astro/ap-laminar:1.0.0-rc1",
            ),
        ],
        ids=["explicit-repository", "private-registry-wins"],
    )
    def test_laminar_image_repository(self, kube_version, extra_values, expected_image):
        """Test which source names the laminar image.

        The two differ in more than the registry. privateRegistry appends a fixed `ap-laminar`,
        so it cannot express a repository that is not named that way, which is why an explicit
        repository exists at all. Pinning both spellings keeps that distinction from being
        refactored away.
        """
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values(extra_values),
            show_only=[APISERVER_DEPLOYMENT_TEMPLATE],
        )

        assert len(docs) == 1
        c_by_name = get_containers_by_name(docs[0])
        assert c_by_name["laminar-apiserver"]["image"] == expected_image

    def test_apiserver_networkpolicy_refuses_keda_by_default(self, kube_version):
        """Test that the api-server admits only its fixed pod callers until autoscaling is on."""
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values(),
            show_only=[APISERVER_NETWORKPOLICY_TEMPLATE],
        )

        from_entries = docs[0]["spec"]["ingress"][0]["from"]
        assert [entry for entry in from_entries if "namespaceSelector" in entry] == []
        assert len(from_entries) == 4

    def test_apiserver_networkpolicy_admits_the_keda_namespace(self, kube_version):
        """Test that KEDA reaches the api-server on its serving port once autoscaling is on.

        Without this rule the polls are dropped at the network layer, KEDA gives up, and every
        queue holds at its minimum worker count. A queue with a minimum of zero then runs nothing,
        which looks like a configured Deployment that has stopped responding to load.
        """
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values({"global": {"keda": {"enabled": True}}}),
            show_only=[APISERVER_NETWORKPOLICY_TEMPLATE],
        )

        ingress = docs[0]["spec"]["ingress"][0]
        assert {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "keda"}}} in ingress["from"]
        # The pod callers that could already reach it are untouched.
        assert len([entry for entry in ingress["from"] if "podSelector" in entry]) == 4
        assert ingress["ports"] == [{"protocol": "TCP", "port": 8000}]

    def test_apiserver_networkpolicy_admits_where_keda_runs_not_where_its_objects_live(self, kube_version):
        """Test that the rule follows global.keda.namespace, not global.keda.clusterObjectNamespace.

        The two differ when KEDA resolves cluster-scoped objects outside its own namespace. A
        network policy matches the namespace of the pod sending the traffic, which is where KEDA
        runs. Selecting the other one produces an install whose identity is correct and whose
        polls are still dropped.
        """
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values(
                {"global": {"keda": {"enabled": True, "namespace": "keda-system", "clusterObjectNamespace": "keda-cluster"}}}
            ),
            show_only=[APISERVER_NETWORKPOLICY_TEMPLATE],
        )

        namespaces = [
            entry["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"]
            for entry in docs[0]["spec"]["ingress"][0]["from"]
            if "namespaceSelector" in entry
        ]
        assert namespaces == ["keda-system"]

    @pytest.mark.parametrize(
        "plane_mode, expected_controller",
        [("unified", "cp-ingress-controller"), ("data", "dp-ingress-controller")],
    )
    def test_apiserver_networkpolicy_admits_the_ingress_controller(self, kube_version, plane_mode, expected_controller):
        """Test that the in-cluster ingress controller reaches the api-server, matched to its plane.

        Houston's Laminar proxy calls the public baseDomain URL, so dag reads and writes arrive via
        the ingress controller, not from Houston's own pod. Without this rule they connect but get
        no response and time out after 30s - a silent drop, since the policy denies by omission
        rather than rejecting. The controller is dp on a split data plane and cp on unified, so a
        rule hardcoded to one plane leaves the other dropping all api-server traffic.
        """
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values(plane_mode=plane_mode),
            show_only=[APISERVER_NETWORKPOLICY_TEMPLATE],
        )

        assert {
            "podSelector": {"matchLabels": {"tier": "nginx", "component": expected_controller, "release": "release-name"}}
        } in docs[0]["spec"]["ingress"][0]["from"]

    def test_apiserver_networkpolicy_admits_commander(self, kube_version):
        """Test that Commander reaches the api-server for deployment lifecycle calls.

        Commander already has this rule on the hypervisor policy; the api-server needs the same, or
        its lifecycle traffic is dropped at the network layer the same way the ingress traffic was.
        """
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values(),
            show_only=[APISERVER_NETWORKPOLICY_TEMPLATE],
        )

        assert {"podSelector": {"matchLabels": {"component": "commander", "release": "release-name"}}} in docs[0]["spec"][
            "ingress"
        ][0]["from"]

    def test_apiserver_networkpolicy_absent_when_network_policies_are_off(self, kube_version):
        """Test that turning autoscaling on does not resurrect the policy where the customer disabled them."""
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values({"global": {"networkPolicy": {"enabled": False}, "keda": {"enabled": True}}}),
        )

        assert not [doc for doc in docs if doc["kind"] == "NetworkPolicy"]

    def test_env_configmap_omits_the_keda_identity_by_default(self, kube_version):
        """Test that nothing about KEDA is configured until worker autoscaling is turned on."""
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values(),
            show_only=[LAMINAR_ENV_CONFIGMAP_TEMPLATE],
        )

        assert "keda" not in docs[0]["data"]["laminar.env"]

    def test_env_configmap_names_the_identity_the_platform_creates(self, kube_version):
        """Test that the account the scaling endpoint trusts is the one the platform created.

        Three settings have to agree on one namespace, and each disagreement looks like the
        others: the identity is created in one, the network policy admits another, and this
        decides which subject is answered.
        """
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values({"global": {"keda": {"enabled": True}}}),
            show_only=[LAMINAR_ENV_CONFIGMAP_TEMPLATE],
        )
        env = docs[0]["data"]["laminar.env"]

        assert "laminar_scaling__keda_namespace=keda" in env
        assert "laminar_scaling__keda_metrics_service_account=metrics-api-worker-trigger" in env

    def test_env_configmap_trusts_where_the_identity_lives_not_where_keda_runs(self, kube_version):
        """Test that the trusted namespace follows clusterObjectNamespace, not namespace.

        The token KEDA presents is minted for the account the platform created, which sits in the
        namespace KEDA resolves cluster-scoped objects in. Trusting the namespace KEDA runs in
        instead refuses every request on a split install.
        """
        split_namespaces = {
            "global": {
                "keda": {
                    "enabled": True,
                    "namespace": "keda-system",
                    "clusterObjectNamespace": "keda-cluster",
                }
            }
        }
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values(split_namespaces),
            show_only=[LAMINAR_ENV_CONFIGMAP_TEMPLATE],
        )
        env = docs[0]["data"]["laminar.env"]

        assert "laminar_scaling__keda_namespace=keda-cluster" in env
        assert "keda-system" not in env

    def test_env_configmap_points_laminar_at_houston(self, kube_version):
        """Test that laminar reads laminar.json and the runtime list from Houston."""
        docs = render_chart(
            kube_version=kube_version,
            values=laminar_values(),
            show_only=[LAMINAR_ENV_CONFIGMAP_TEMPLATE],
        )
        lines = docs[0]["data"]["laminar.env"].splitlines()

        assert "laminar_remote_metadata__url=https://houston.example.com/v1/updates/laminar" in lines
        assert "laminar_remote_metadata__runtime_versions_url=https://houston.example.com/v1/updates/astronomer-runtime" in lines

    def test_env_configmap_follows_the_control_plane_ha_hostname(self, kube_version):
        """Test that under control plane HA laminar reads from the global hostname, not one control plane's."""
        docs = render_chart(
            kube_version=kube_version,
            baseDomain="cp01.example.com",
            values=laminar_values({"global": {"controlPlaneHA": {"enabled": True, "globalBaseDomain": "example.com"}}}),
            show_only=[LAMINAR_ENV_CONFIGMAP_TEMPLATE],
        )
        env = docs[0]["data"]["laminar.env"]

        assert "laminar_remote_metadata__url=https://houston.example.com/v1/updates/laminar" in env
        assert "cp01.example.com" not in env

    @pytest.mark.parametrize("template,app_container", LAMINAR_DEPLOYMENTS)
    def test_laminar_pods_roll_when_the_runtime_url_changes(self, kube_version, template, app_container):
        """Test that both pods restart when the URLs in laminar.env change, since laminar reads it only at start."""

        def env_checksum(base_domain):
            docs = render_chart(
                kube_version=kube_version,
                baseDomain=base_domain,
                values=laminar_values(),
                show_only=[template],
            )
            return docs[0]["spec"]["template"]["metadata"]["annotations"]["checksum/laminar-env"]

        assert env_checksum("one.example.com") != env_checksum("two.example.com")

    @pytest.mark.parametrize("plane_mode", ["unified", "data"])
    def test_laminar_apiserver_defaults_when_enabled(self, kube_version, plane_mode):
        """Test that laminar apiserver renders only when the plane is data or unified."""
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"laminar": {"enabled": True}, "plane": {"mode": plane_mode}}},
            show_only=[*LAMINAR_APISERVER_TEMPLATES, LAMINAR_ENV_CONFIGMAP_TEMPLATE],
        )
        assert len(docs) == 11
        by_kind_and_name = get_docs_by_kind_and_name(docs)
        apiserver_deployment = by_kind_and_name["deployment_laminar_api_server"]
        assert apiserver_deployment["apiVersion"] == "apps/v1"
        assert apiserver_deployment["metadata"]["name"] == "release-name-laminar-api-server"
        assert apiserver_deployment["spec"]["template"]["spec"]["serviceAccountName"] == "release-name-laminar-api-server"
        c_by_name = get_containers_by_name(apiserver_deployment, include_init_containers=True)
        assert set(c_by_name) == {"laminar-apiserver", "etc-ssl-certs-copier", "laminar-bootstrapper"}
        assert c_by_name["laminar-apiserver"]["securityContext"] == EXPECTED_CONTAINER_SECURITY_CONTEXT
        assert c_by_name["laminar-apiserver"]["resources"] == {
            "requests": {"cpu": "400m", "memory": "256Mi"},
            "limits": {"cpu": "1", "memory": "1Gi"},
        }
        apiserver_container_env = get_env_vars_dict(c_by_name["laminar-apiserver"]["env"])
        assert apiserver_container_env["LAMINAR_JWT_ISSUER"] == "https://houston.example.com/v2"
        assert apiserver_container_env["LAMINAR_JWT_AUDIENCE"] == "laminar:api"

        apiserver_service = by_kind_and_name["service_laminar_api_server"]
        assert apiserver_service["kind"] == "Service"
        assert apiserver_service["metadata"]["name"] == "release-name-laminar-api-server"
        assert apiserver_service["metadata"]["labels"] == {
            "component": "apiserver",
            "release": "release-name",
            "chart": "laminar-0.12.0",
            "heritage": "Helm",
            "tier": "laminar",
            "plane": plane_mode,
            "app.kubernetes.io/name": "apiserver",
        }
        assert apiserver_service["spec"]["type"] == "ClusterIP"
        assert apiserver_service["spec"]["ports"] == [
            {"name": "http", "protocol": "TCP", "port": 8000, "targetPort": "http", "appProtocol": "http"},
        ]
        volume_mount_search_result = jmespath.search(
            "spec.template.spec.containers[*].volumeMounts[?name == 'laminar-env']",
            apiserver_deployment,
        )
        expected_apiserver_volume_mounts_result = [
            [
                {
                    "mountPath": "/laminar.env",
                    "name": "laminar-env",
                    "subPath": "laminar.env",
                    "readOnly": True,
                }
            ]
        ]
        assert volume_mount_search_result == expected_apiserver_volume_mounts_result

        env_lines = by_kind_and_name["configmap_laminar_env"]["data"]["laminar.env"].strip().splitlines()
        env_vars = dict(line.split("=", 1) for line in env_lines)
        assert env_vars == {
            "laminar_scaling__dry_run_strategy": "NEVER",
            "laminar_apply_custom_ddl": "True",
            "laminar_hypervisor__enable_healers": "False",
            "laminar_hypervisor__enable_health_incidents": "False",
            "laminar_hypervisor__configmap_metrics_enabled": "False",
            "laminar_hypervisor__configmap_metrics_use_informer": "False",
            "laminar_hypervisor__queued_task_second_threshold": "480",
            "laminar_hypervisor__disabled_metrics_csv": '""',
            "laminar_hypervisor__dry_run_healers_csv": "CatatonicWorkerTerminator",
            "laminar_cluster_domain": "cluster.local",
            "laminar_remote_metadata__url": "https://houston.example.com/v1/updates/laminar",
            "laminar_remote_metadata__runtime_versions_url": "https://houston.example.com/v1/updates/astronomer-runtime",
        }

        apiserver_ingress = by_kind_and_name["ingress_laminar_ingress"]
        assert apiserver_ingress["apiVersion"] == "networking.k8s.io/v1"
        assert apiserver_ingress["kind"] == "Ingress"
        assert apiserver_ingress["metadata"]["name"] == "release-name-laminar-ingress"
        assert apiserver_ingress["metadata"]["labels"] == {
            "component": "laminar-ingress",
            "release": "release-name",
            "chart": "laminar-0.12.0",
            "heritage": "Helm",
            "tier": "laminar",
            "plane": plane_mode,
        }
        paths = apiserver_ingress["spec"]["rules"][0]["http"]["paths"]
        assert len(paths) == 1

    @pytest.mark.parametrize("plane_mode", ["unified", "data"])
    def test_laminar_privateca_enabled(self, kube_version, plane_mode):
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"privateCaCerts": ["private-root-ca"], "laminar": {"enabled": True}, "plane": {"mode": plane_mode}}},
            show_only=[*LAMINAR_APISERVER_TEMPLATES, LAMINAR_ENV_CONFIGMAP_TEMPLATE],
        )
        by_kind_and_name = get_docs_by_kind_and_name(docs)
        apiserver_deployment = by_kind_and_name["deployment_laminar_api_server"]
        c_by_name = get_containers_by_name(apiserver_deployment, include_init_containers=True)
        apiserver_container_env = get_env_vars_dict(c_by_name["laminar-apiserver"]["env"])
        volume_mount_search_result = jmespath.search(
            "spec.template.spec.containers[*].volumeMounts[?name == 'private-root-ca']",
            apiserver_deployment,
        )
        volume_search_result = jmespath.search(
            "spec.template.spec.volumes[?name == 'private-root-ca']",
            apiserver_deployment,
        )
        expected_volume_mounts_result = [
            [
                {
                    "mountPath": "/usr/local/share/ca-certificates/private-root-ca.crt",
                    "name": "private-root-ca",
                    "subPath": "cert.pem",
                }
            ]
        ]
        expected_volume_result = [{"name": "private-root-ca", "secret": {"secretName": "private-root-ca"}}]
        assert volume_mount_search_result == expected_volume_mounts_result
        assert volume_search_result == expected_volume_result
        assert apiserver_container_env["SSL_CERT_DIR"] == "/etc/ssl/certs"

    @pytest.mark.parametrize("plane_mode", ["unified", "data"])
    def test_laminar_hypervisor_privateca_enabled(self, kube_version, plane_mode):
        """The hypervisor mounts every global.privateCaCerts secret, like the apiserver."""
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"privateCaCerts": ["private-root-ca"], "laminar": {"enabled": True}, "plane": {"mode": plane_mode}}},
            show_only=[HYPERVISOR_DEPLOYMENT_TEMPLATE],
        )
        hypervisor_deployment = get_docs_by_kind_and_name(docs)["deployment_laminar_hypervisor"]
        volume_mounts = jmespath.search(
            "spec.template.spec.containers[?name == 'laminar-hypervisor'].volumeMounts[] | [?name == 'private-root-ca']",
            hypervisor_deployment,
        )
        volumes = jmespath.search("spec.template.spec.volumes[?name == 'private-root-ca']", hypervisor_deployment)
        assert volume_mounts == [
            {
                "mountPath": "/usr/local/share/ca-certificates/private-root-ca.crt",
                "name": "private-root-ca",
                "subPath": "cert.pem",
            }
        ]
        assert volumes == [{"name": "private-root-ca", "secret": {"secretName": "private-root-ca"}}]

    def test_laminar_hypervisor_privateca_trust_store_is_rebuilt(self, kube_version):
        """With a private CA the hypervisor rebuilds its trust store, also with a BYO backend secret."""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "global": {"privateCaCerts": ["private-root-ca"], "laminar": {"enabled": True}},
                "laminar": BYO_BACKEND_SECRET["laminar"],
            },
            show_only=[HYPERVISOR_DEPLOYMENT_TEMPLATE],
        )
        deployment = get_docs_by_kind_and_name(docs)["deployment_laminar_hypervisor"]
        c_by_name = get_containers_by_name(deployment, include_init_containers=True)
        assert "etc-ssl-certs-copier" in c_by_name
        assert "laminar-bootstrapper" not in c_by_name
        hypervisor = c_by_name["laminar-hypervisor"]
        assert hypervisor["command"][:2] == ["sh", "-c"]
        assert "update-ca-certificates" in hypervisor["command"][2]
        # exec makes Python PID 1, so it receives Kubernetes' SIGTERM and can shut down gracefully.
        assert hypervisor["command"][2].strip().endswith("exec python -m laminar hypervisor")
        assert get_env_vars_dict(hypervisor["env"])["SSL_CERT_DIR"] == "/etc/ssl/certs"

    def test_laminar_hypervisor_has_no_privateca_by_default(self, kube_version):
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"laminar": {"enabled": True}}},
            show_only=[HYPERVISOR_DEPLOYMENT_TEMPLATE],
        )
        deployment = get_docs_by_kind_and_name(docs)["deployment_laminar_hypervisor"]
        c_by_name = get_containers_by_name(deployment, include_init_containers=True)
        assert "etc-ssl-certs-copier" not in c_by_name
        assert c_by_name["laminar-hypervisor"]["command"] == ["python", "-m", "laminar", "hypervisor"]
        assert "SSL_CERT_DIR" not in get_env_vars_dict(c_by_name["laminar-hypervisor"]["env"])

    @pytest.mark.parametrize("plane_mode", ["unified", "data"])
    def test_laminar_database_name_override(self, kube_version, plane_mode):
        docs = render_chart(
            kube_version=kube_version,
            values={
                "global": {"laminar": {"enabled": True}, "plane": {"mode": plane_mode}},
                "laminar": {"databaseBootstrapper": {"dbName": "custom-db-name"}},
            },
            show_only=[*LAMINAR_APISERVER_TEMPLATES, LAMINAR_ENV_CONFIGMAP_TEMPLATE, *LAMINAR_HYPEVISOR_TEMPLATES],
        )
        by_kind_and_name = get_docs_by_kind_and_name(docs)

        # Laminar Api Server Deployment
        apiserver_deployment = by_kind_and_name["deployment_laminar_api_server"]
        c_by_name = get_containers_by_name(apiserver_deployment, include_init_containers=True)
        bootstrapper_apiserver_container_env = get_env_vars_dict(c_by_name["laminar-bootstrapper"]["env"])
        assert bootstrapper_apiserver_container_env["DB_NAME"] == "custom-db-name"

        # Laminar Hypervisor Deployment
        hypervisor_deployment = by_kind_and_name["deployment_laminar_hypervisor"]
        c_by_name = get_containers_by_name(hypervisor_deployment, include_init_containers=True)
        bootstrapper_hypervisor_container_env = get_env_vars_dict(c_by_name["laminar-bootstrapper"]["env"])
        assert bootstrapper_hypervisor_container_env["DB_NAME"] == "custom-db-name"
