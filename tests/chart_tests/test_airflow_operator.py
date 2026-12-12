from pathlib import Path
from subprocess import CalledProcessError

import pytest
import yaml

from tests import git_root_dir, supported_k8s_versions
from tests.utils import get_containers_by_name, get_env_vars_dict
from tests.utils.chart import render_chart


def _is_operator_doc(doc):
    """True if a rendered doc belongs to the airflow-operator subchart.

    The tier=operator label alone is insufficient — the CRDs and the webhook
    configurations don't carry it — so match on all three signals the operator
    resources use: the tier label, the CRD name suffix, and the name markers.
    """
    metadata = doc.get("metadata", {})
    name = metadata.get("name", "")
    labels = metadata.get("labels") or {}
    if labels.get("tier") == "operator":
        return True
    if doc.get("kind") == "CustomResourceDefinition" and name.endswith(".airflow.apache.org"):
        return True
    return any(marker in name for marker in ("airflow-operator", "aocm", "aom-config"))


@pytest.mark.parametrize(
    "kube_version",
    supported_k8s_versions,
)
class TestAirflowOperator:
    def test_airflow_operator_cert_manager(self, kube_version):
        """Test Airflow operator cert manager with flags."""
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "airflow-operator": {
                    "certManager": {"enabled": True},
                },
                "global": {
                    "airflowOperator": {"enabled": True},
                },
            },
            show_only=sorted(
                [
                    str(x.relative_to(git_root_dir))
                    for x in Path(f"{git_root_dir}/charts/airflow-operator/templates/certmanager").glob("*")
                ]
            ),
        )
        assert len(docs) == 2
        assert "Issuer" == docs[0]["kind"]
        assert "Certificate" == docs[1]["kind"]
        assert "cert-manager.io/v1" == docs[0]["apiVersion"]
        assert "cert-manager.io/v1" == docs[1]["apiVersion"]
        assert "release-name-airflow-operator-serving-cert" == docs[1]["metadata"]["name"]
        assert "release-name-airflow-operator-selfsigned-issuer" == docs[0]["metadata"]["name"]

    def test_airflow_operator_webhook_tls_default_uses_cert_manager(self, kube_version):
        """With shipped defaults (certManager.enabled=true) the manager mounts the cert-manager
        secret, not the broken empty custom-certs volume."""
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {"airflowOperator": {"enabled": True}},
            },
            show_only=["charts/airflow-operator/templates/manager/controller-manager-deployment.yaml"],
        )
        assert len(docs) == 1
        volumes = {v["name"]: v for v in docs[0]["spec"]["template"]["spec"]["volumes"]}
        assert "cert" in volumes
        assert volumes["cert"]["secret"]["secretName"] == "release-name-webhook-server-cert"
        assert "custom-certs" not in volumes

    def test_airflow_operator_webhook_tls_custom_certs(self, kube_version):
        """certManager off + useCustomTlsCerts on (with both required fields) mounts the
        user-supplied secret and points the manager at /tmp/custom-certs."""
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {"airflowOperator": {"enabled": True}},
                "airflow-operator": {
                    "certManager": {"enabled": False},
                    "webhooks": {
                        "useCustomTlsCerts": True,
                        "customCertsSecretName": "my-tls",
                        "caBundle": "dGVzdA==",
                    },
                },
            },
            show_only=["charts/airflow-operator/templates/manager/controller-manager-deployment.yaml"],
        )
        assert len(docs) == 1
        pod_spec = docs[0]["spec"]["template"]["spec"]
        volumes = {v["name"]: v for v in pod_spec["volumes"]}
        assert volumes["custom-certs"]["secret"]["secretName"] == "my-tls"
        env = {e["name"]: e.get("value") for e in get_containers_by_name(docs[0])["manager"]["env"]}
        assert env["WEBHOOK_CERT_DIRECTORY"] == "/tmp/custom-certs"

    def test_airflow_operator_webhook_tls_requires_a_cert_source(self, kube_version):
        """Disabling both certManager and useCustomTlsCerts fails the render with a clear message
        instead of emitting a custom-certs volume with an empty secret name."""
        with pytest.raises(CalledProcessError) as excinfo:
            render_chart(
                validate_objects=False,
                kube_version=kube_version,
                values={
                    "global": {"airflowOperator": {"enabled": True}},
                    "airflow-operator": {
                        "certManager": {"enabled": False},
                        "webhooks": {"useCustomTlsCerts": False},
                    },
                },
            )
        assert "the webhook needs a TLS certificate source" in excinfo.value.stderr.decode("utf-8")

    def test_airflow_operator_custom_certs_requires_secret_name(self, kube_version):
        """useCustomTlsCerts without customCertsSecretName fails the render with a clear message."""
        with pytest.raises(CalledProcessError) as excinfo:
            render_chart(
                validate_objects=False,
                kube_version=kube_version,
                values={
                    "global": {"airflowOperator": {"enabled": True}},
                    "airflow-operator": {
                        "certManager": {"enabled": False},
                        "webhooks": {"useCustomTlsCerts": True, "caBundle": "dGVzdA=="},
                    },
                },
            )
        assert "webhooks.customCertsSecretName is required" in excinfo.value.stderr.decode("utf-8")

    def test_airflow_operator_custom_certs_requires_ca_bundle(self, kube_version):
        """useCustomTlsCerts without caBundle fails the render with a clear message."""
        with pytest.raises(CalledProcessError) as excinfo:
            render_chart(
                validate_objects=False,
                kube_version=kube_version,
                values={
                    "global": {"airflowOperator": {"enabled": True}},
                    "airflow-operator": {
                        "certManager": {"enabled": False},
                        "webhooks": {"useCustomTlsCerts": True, "customCertsSecretName": "my-tls"},
                    },
                },
            )
        assert "webhooks.caBundle is required" in excinfo.value.stderr.decode("utf-8")

    def test_airflow_operator_webhook_tls_not_validated_on_control_plane(self, kube_version):
        """The TLS guard is gated on operator.enabled, so a both-disabled config on the control
        plane (where the operator does not render) must not fail the render."""
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {
                    "airflowOperator": {"enabled": True},
                    "plane": {"mode": "control"},
                },
                "airflow-operator": {
                    "certManager": {"enabled": False},
                    "webhooks": {"useCustomTlsCerts": False},
                },
            },
        )
        operator_docs = [f"{doc.get('kind')}/{doc.get('metadata', {}).get('name')}" for doc in docs if _is_operator_doc(doc)]
        assert operator_docs == [], f"control plane must not render operator resources, got: {operator_docs}"

    def test_airflow_operator_crd(self, kube_version):
        """Test Airflow Operator crd template"""
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "airflow-operator": {
                    "crd": {"create": True},
                },
                "global": {
                    "airflowOperator": {"enabled": True},
                },
            },
            show_only=sorted(
                [str(x.relative_to(git_root_dir)) for x in Path(f"{git_root_dir}/charts/airflow-operator/templates/crds").glob("*")]
            ),
        )
        assert len(docs) == 13
        for doc in docs:
            assert "apiextensions.k8s.io/v1" == doc["apiVersion"]
            assert "CustomResourceDefinition" == doc["kind"]
            assert "cert-manager.io/inject-ca-from" in doc["metadata"]["annotations"]
            assert "airflow.apache.org" in doc["metadata"]["name"]

    @pytest.mark.parametrize(
        "crd_name,keda_path",
        [
            ("airflows.airflow.apache.org", ["workers", "items", "properties", "keda"]),
            ("workers.airflow.apache.org", ["keda"]),
        ],
    )
    def test_airflow_operator_crds_declare_the_keda_triggers(self, kube_version, crd_name, keda_path):
        """Test that both CRDs declare every trigger field the platform writes.

        A structural CRD prunes an undeclared field on apply without an error, so a missing field
        leaves a worker on the operator's built-in database trigger instead of the scaling service.
        """
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={"airflow-operator": {"crd": {"create": True}}, "global": {"airflowOperator": {"enabled": True}}},
            show_only=["charts/airflow-operator/templates/crds/airflow.yaml", "charts/airflow-operator/templates/crds/worker.yaml"],
        )
        crd = next(doc for doc in docs if doc["metadata"]["name"] == crd_name)

        for version in crd["spec"]["versions"]:
            keda = version["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"]
            for key in keda_path:
                keda = keda[key]
            triggers = keda["properties"]["triggers"]
            assert triggers["type"] == "array"
            trigger = triggers["items"]["properties"]
            assert {"type", "metadata", "metricType", "authenticationRef"} <= set(trigger)
            assert "ClusterTriggerAuthentication" in trigger["authenticationRef"]["properties"]["kind"]["enum"]

    @pytest.mark.parametrize("crd_create", [True, False])
    def test_airflow_operator_crd_create_toggle(self, kube_version, crd_create):
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {
                    "airflowOperator": {"enabled": True},
                },
                "airflow-operator": {
                    "crd": {"create": crd_create},
                },
            },
        )
        crds = [doc for doc in docs if doc.get("kind") == "CustomResourceDefinition"]
        if crd_create:
            assert len(crds) == 13
            for doc in crds:
                assert doc["metadata"]["name"].endswith(".airflow.apache.org")
        else:
            assert crds == [], f"expected no CRDs when crd.create is false, got: {[c['metadata']['name'] for c in crds]}"

    @pytest.mark.parametrize(
        "plane_mode,should_render",
        [
            ("data", True),
            ("unified", True),
            ("control", False),
        ],
    )
    def test_airflow_operator_renders(self, kube_version, plane_mode, should_render):
        """Operator resources only render on planes (data, unified), not on the control plane."""
        crd_templates = sorted(
            str(x.relative_to(git_root_dir)) for x in Path(f"{git_root_dir}/charts/airflow-operator/templates/crds").glob("*")
        )
        values = {
            "airflow-operator": {
                "crd": {"create": True},
            },
            "global": {
                "airflowOperator": {"enabled": True},
                "plane": {"mode": plane_mode},
            },
        }
        if should_render:
            docs = render_chart(
                validate_objects=False,
                kube_version=kube_version,
                values=values,
                show_only=crd_templates,
            )
            assert len(docs) == 13
            for doc in docs:
                assert "CustomResourceDefinition" == doc["kind"]
        else:
            # On the control plane the operator templates render empty. helm errors with
            # "could not find template" when --show-only targets an all-empty template, so
            # render the full chart and assert no operator CRDs are emitted.
            docs = render_chart(
                validate_objects=False,
                kube_version=kube_version,
                values=values,
            )
            operator_docs = [f"{doc.get('kind')}/{doc.get('metadata', {}).get('name')}" for doc in docs if _is_operator_doc(doc)]
            assert operator_docs == [], f"control plane must not render operator resources, got: {operator_docs}"

    def test_airflow_operator_webhooks(self, kube_version):
        """Test Airflow Operator Webhook tls"""
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {
                    "airflowOperator": {"enabled": True},
                },
                "airflow-operator": {"webhooks": {"enabled": True}},
            },
            show_only=sorted(
                [
                    str(x.relative_to(git_root_dir))
                    for x in Path(f"{git_root_dir}/charts/airflow-operator/templates/webhooks").glob("*")
                ]
            ),
        )
        assert len(docs) == 2
        assert "admissionregistration.k8s.io/v1" == docs[0]["apiVersion"]
        assert "MutatingWebhookConfiguration" == docs[0]["kind"]
        assert "ValidatingWebhookConfiguration" == docs[1]["kind"]
        assert "release-name-airflow-operator-mutating-webhook-configuration" == docs[0]["metadata"]["name"]
        assert "release-name-airflow-operator-validating-webhook-configuration" == docs[1]["metadata"]["name"]

    @pytest.mark.parametrize("airgapped", [False, True])
    def test_airflow_operator_reads_runtime_versions_from_houston(self, kube_version, airgapped):
        """Test the manager reads the runtime list from Houston, with and without airgapped."""
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {"airflowOperator": {"enabled": True}},
                "airflow-operator": {"airgapped": airgapped},
            },
            show_only=["charts/airflow-operator/templates/manager/controller-manager-deployment.yaml"],
        )
        manager = get_containers_by_name(docs[0], include_init_containers=False)["manager"]
        env = get_env_vars_dict(manager["env"])

        assert env["RUNTIME_UPDATES_URL"] == "https://houston.example.com/v1/updates/astronomer-runtime"
        assert env["RUNTIME_METADATA_TTL"] == "1h"
        assert ("--airgapped" in manager["args"]) == airgapped

    def test_airflow_operator_runtime_url_follows_the_control_plane_ha_hostname(self, kube_version):
        """Test a data plane under control plane HA reads the runtime list from the global hostname."""
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            baseDomain="cp01.example.com",
            values={
                "global": {
                    "airflowOperator": {"enabled": True},
                    "plane": {"mode": "data"},
                    "controlPlaneHA": {"enabled": True, "globalBaseDomain": "example.com"},
                },
            },
            show_only=["charts/airflow-operator/templates/manager/controller-manager-deployment.yaml"],
        )
        manager = get_containers_by_name(docs[0], include_init_containers=False)["manager"]
        env = get_env_vars_dict(manager["env"])

        assert env["RUNTIME_UPDATES_URL"] == "https://houston.example.com/v1/updates/astronomer-runtime"

    @pytest.mark.parametrize(
        "global_values,base_domain,expected_issuer",
        [
            ({}, "example.com", "https://houston.example.com"),
            (
                {"plane": {"mode": "data"}, "controlPlaneHA": {"enabled": True, "globalBaseDomain": "global.example.com"}},
                "cp01.example.com",
                "https://houston.global.example.com",
            ),
        ],
        ids=["base-domain", "control-plane-ha-global-domain"],
    )
    def test_airflow_operator_manager_config_agent_token_settings(self, kube_version, global_values, base_domain, expected_issuer):
        """The manager config points at Houston's agent token issuer and JWKS endpoint."""
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            baseDomain=base_domain,
            values={"global": {"airflowOperator": {"enabled": True}, **global_values}},
            show_only=["charts/airflow-operator/templates/manager/manager-config-configmap.yaml"],
        )
        assert len(docs) == 1
        assert docs[0]["kind"] == "ConfigMap"
        config = yaml.safe_load(docs[0]["data"]["controller_manager_config.yaml"])

        assert config["agentTokenIssuer"] == expected_issuer
        assert config["agentTokenJWKS"] == f"{expected_issuer}/v2/.well-known/jwks.json"
        # The pre-existing controller-runtime settings are untouched.
        assert config["leaderElection"]["leaderElect"] is True
        assert config["webhook"]["port"] == 9443

    @pytest.mark.parametrize(
        "runtime_versions",
        [{"versionsJson": {"runtimeVersions": {}}}, {"configMapName": "my-runtime-versions"}],
        ids=["inline-json", "existing-configmap"],
    )
    def test_airflow_operator_runtime_versions_values_create_and_mount_nothing(self, kube_version, runtime_versions):
        """Test the retired runtimeVersions values still render, but no longer create or mount a ConfigMap."""
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {"airflowOperator": {"enabled": True}},
                "airflow-operator": {"airgapped": True, "runtimeVersions": runtime_versions},
            },
        )
        operator_docs = [doc for doc in docs if _is_operator_doc(doc)]
        deployment = next(doc for doc in operator_docs if doc["kind"] == "Deployment")
        pod_spec = deployment["spec"]["template"]["spec"]
        manager = get_containers_by_name(deployment, include_init_containers=False)["manager"]

        assert not [doc for doc in operator_docs if doc["kind"] == "ConfigMap" and "runtime-version" in doc["metadata"]["name"]]
        assert "versions" not in {v["name"] for v in pod_spec.get("volumes", [])}
        assert "my-runtime-versions" not in {v.get("configMap", {}).get("name") for v in pod_spec.get("volumes", [])}
        assert "/etc/config/astro-runtime/metadata/versions.json" not in {m["mountPath"] for m in manager.get("volumeMounts", [])}
        assert not [m for m in manager["volumeMounts"] if "astro-runtime" in m["mountPath"]]

    def test_airflow_operator_manager_defaults(self, kube_version):
        """Test Airflow Operator manager defaults"""
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {
                    "airflowOperator": {"enabled": True},
                },
                "airflow-operator": {
                    "manager": {
                        "metrics": {
                            "enabled": True,
                        }
                    },
                    "webhooks": {"enabled": True},
                },
            },
            show_only=sorted(
                [
                    str(x.relative_to(git_root_dir))
                    for x in Path(f"{git_root_dir}/charts/airflow-operator/templates/manager").glob("*")
                ]
            ),
        )
        assert len(docs) == 5
        assert docs[0]["apiVersion"] == "apps/v1"
        assert docs[0]["kind"] == "Deployment"
        assert docs[0]["metadata"]["name"] == "release-name-aocm"
        assert docs[1]["kind"] == "Service"
        assert docs[1]["metadata"]["name"] == "release-name-aocm-metrics-service"
        assert docs[2]["kind"] == "NetworkPolicy"
        assert docs[2]["metadata"]["name"] == "release-name-airflow-operator-policy"
        assert docs[3]["kind"] == "ConfigMap"
        assert docs[3]["metadata"]["name"] == "release-name-aom-config"
        assert docs[4]["kind"] == "Service"
        assert docs[4]["metadata"]["name"] == "release-name-airflow-operator-webhook-service"
        assert docs[0]["metadata"]["labels"]["component"] == "controller-manager"
        assert docs[1]["metadata"]["labels"]["component"] == "controller-manager"

        # Render the full chart (not --show-only): with webhooks disabled some manager
        # templates render empty, and helm errors when --show-only targets an all-empty
        # template. Assert the webhook service is simply absent from the output.
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {
                    "airflowOperator": {"enabled": True},
                },
                "airflow-operator": {
                    "webhooks": {"enabled": False},
                },
            },
        )
        webhook_services = [doc for doc in docs if "webhook" in doc.get("metadata", {}).get("name", "")]
        assert len(webhook_services) == 0

    def test_airflow_operator_manager_trusts_private_ca(self, kube_version):
        """The manager mounts every global.privateCaCerts secret and points SSL_CERT_DIR at them.

        The manager fetches the runtime list from Houston, whose certificate may be signed by the
        platform's private CA. SSL_CERT_DIR adds to the image's own CA bundle, so public CAs stay trusted.
        """
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={"global": {"airflowOperator": {"enabled": True}, "privateCaCerts": ["private-root-ca", "other-ca"]}},
            show_only=["charts/airflow-operator/templates/manager/controller-manager-deployment.yaml"],
        )
        assert len(docs) == 1
        pod_spec = docs[0]["spec"]["template"]["spec"]
        manager = get_containers_by_name(docs[0])["manager"]

        env = {e["name"]: e.get("value") for e in manager["env"]}
        assert env["SSL_CERT_DIR"] == "/usr/local/share/ca-certificates"

        mounts = {m["name"]: m for m in manager["volumeMounts"]}
        volumes = {v["name"]: v for v in pod_spec["volumes"]}
        for i, ca in enumerate(("private-root-ca", "other-ca")):
            assert mounts[f"private-ca-{i}"] == {
                "name": f"private-ca-{i}",
                "mountPath": f"/usr/local/share/ca-certificates/{ca}.pem",
                "subPath": "cert.pem",
                "readOnly": True,
            }
            assert volumes[f"private-ca-{i}"] == {"name": f"private-ca-{i}", "secret": {"secretName": ca}}

        # The webhook serving cert volume and mount are untouched.
        assert "cert" in volumes
        assert "cert" in mounts

    def test_airflow_operator_manager_trusts_private_ca_with_custom_webhook_certs(self, kube_version):
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {"airflowOperator": {"enabled": True}, "privateCaCerts": ["private-root-ca"]},
                "airflow-operator": {
                    "certManager": {"enabled": False},
                    "webhooks": {
                        "useCustomTlsCerts": True,
                        "customCertsSecretName": "custom-certs-secret",
                        "caBundle": "Y2E=",
                    },
                },
            },
            show_only=["charts/airflow-operator/templates/manager/controller-manager-deployment.yaml"],
        )
        volumes = {v["name"] for v in docs[0]["spec"]["template"]["spec"]["volumes"]}
        assert {"custom-certs", "private-ca-0"} <= volumes

    def test_airflow_operator_private_ca_volumes_do_not_collide_with_manager_volumes(self, kube_version):
        """A CA secret named like one of the manager's own volumes must not produce a duplicate volume name."""
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={"global": {"airflowOperator": {"enabled": True}, "privateCaCerts": ["cert", "custom-certs", "versions"]}},
            show_only=["charts/airflow-operator/templates/manager/controller-manager-deployment.yaml"],
        )
        pod_spec = docs[0]["spec"]["template"]["spec"]
        names = [v["name"] for v in pod_spec["volumes"]]
        assert len(names) == len(set(names))
        mount_names = [m["name"] for m in get_containers_by_name(docs[0])["manager"]["volumeMounts"]]
        assert len(mount_names) == len(set(mount_names))
        assert set(mount_names) <= set(names)

    def test_airflow_operator_manager_has_no_private_ca_by_default(self, kube_version):
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={"global": {"airflowOperator": {"enabled": True}}},
            show_only=["charts/airflow-operator/templates/manager/controller-manager-deployment.yaml"],
        )
        manager = get_containers_by_name(docs[0])["manager"]
        assert "SSL_CERT_DIR" not in {e["name"] for e in manager["env"]}
        assert not any("ca-certificates" in m["mountPath"] for m in manager["volumeMounts"])

    def test_airflow_operator_manager_metrics_enabled(self, kube_version):
        """Test Airflow Operator manager with metrics endpoints enabled"""
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {
                    "airflowOperator": {"enabled": True},
                },
                "airflow-operator": {
                    "manager": {
                        "metrics": {
                            "enabled": True,
                        }
                    }
                },
            },
            show_only=[
                "charts/airflow-operator/templates/manager/controller-manager-deployment.yaml",
                "charts/airflow-operator/templates/manager/controller-manager-metrics-service.yaml",
            ],
        )
        assert len(docs) == 2
        c_by_name = get_containers_by_name(docs[0], include_init_containers=False)
        assert "manager" in c_by_name["manager"]["name"]
        assert "--metrics-bind-address=:8080" in c_by_name["manager"]["args"]
        assert "/manager" in c_by_name["manager"]["command"]
        doc = docs[1]
        assert doc["kind"] == "Service"
        assert doc["metadata"]["name"] == "release-name-aocm-metrics-service"
        assert doc["spec"]["selector"]["component"] == "controller-manager"
        assert doc["spec"]["type"] == "ClusterIP"
        assert doc["spec"]["ports"] == [
            {
                "port": 8080,
                "targetPort": 8080,
                "protocol": "TCP",
                "name": "metrics",
                "appProtocol": "http",
            }
        ]
        assert doc["metadata"]["annotations"]["prometheus.io/port"] == "8080"
        assert doc["metadata"]["annotations"]["prometheus.io/scrape"] == "true"

    def test_airflow_operator_manager_environment_default(self, kube_version):
        """Test the manager container has AIRFLOW_OPERATOR_ENVIRONMENT set to 'apc'."""
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {
                    "airflowOperator": {"enabled": True},
                },
            },
            show_only=[
                "charts/airflow-operator/templates/manager/controller-manager-deployment.yaml",
            ],
        )
        assert len(docs) == 1
        c_by_name = get_containers_by_name(docs[0], include_init_containers=False)
        env = {e["name"]: e["value"] for e in c_by_name["manager"]["env"]}
        assert env["AIRFLOW_OPERATOR_ENVIRONMENT"] == "apc"

    def test_airflow_operator_manager_private_registry(self, kube_version):
        """Test the manager uses the private registry image and imagePullSecrets when global privateRegistry is enabled."""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "global": {
                    "airflowOperator": {"enabled": True},
                    "privateRegistry": {
                        "enabled": True,
                        "repository": "my.private.registry/astronomer",
                        "secretName": "my-registry-secret",
                    },
                },
            },
            show_only=[
                "charts/airflow-operator/templates/manager/controller-manager-deployment.yaml",
            ],
        )
        assert len(docs) == 1
        pod_spec = docs[0]["spec"]["template"]["spec"]
        assert pod_spec["imagePullSecrets"] == [{"name": "my-registry-secret"}]
        c_by_name = get_containers_by_name(docs[0], include_init_containers=False)
        image = c_by_name["manager"]["image"]
        # When privateRegistry is enabled the image is built from the private repo + the dev image name.
        assert image.startswith("my.private.registry/astronomer/airflow-operator")

    def test_airflow_operator_pod_annotations_merge(self, kube_version):
        """The controller pod merges global.podAnnotations with the operator-local podAnnotations.

        Distinct keys both survive; on a key collision the operator-local value wins because it
        is emitted after global (last-writer-wins) — here global sets ``shared: global`` but local
        overrides it to ``shared: local``.
        """
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {
                    "airflowOperator": {"enabled": True},
                    "podAnnotations": {"env": "production", "shared": "global"},
                },
                "airflow-operator": {
                    "podAnnotations": {"team": "platform", "shared": "local"},
                },
            },
            show_only=["charts/airflow-operator/templates/manager/controller-manager-deployment.yaml"],
        )
        assert len(docs) == 1
        annotations = docs[0]["spec"]["template"]["metadata"]["annotations"]
        assert annotations["env"] == "production"
        assert annotations["team"] == "platform"
        assert annotations["shared"] == "local"

    def test_airflow_operator_platform_node_pool(self, kube_version):
        """The controller pod inherits global.platformNodePool scheduling when no manager override is set."""
        node_selector = {"astronomer.io/nodepool": "platform"}
        tolerations = [{"key": "platform", "operator": "Exists", "effect": "NoSchedule"}]
        affinity = {
            "nodeAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": {
                    "nodeSelectorTerms": [
                        {"matchExpressions": [{"key": "astronomer.io/nodepool", "operator": "In", "values": ["platform"]}]}
                    ]
                }
            }
        }
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {
                    "airflowOperator": {"enabled": True},
                    "platformNodePool": {
                        "nodeSelector": node_selector,
                        "tolerations": tolerations,
                        "affinity": affinity,
                    },
                },
            },
            show_only=["charts/airflow-operator/templates/manager/controller-manager-deployment.yaml"],
        )
        assert len(docs) == 1
        pod_spec = docs[0]["spec"]["template"]["spec"]
        assert pod_spec["nodeSelector"] == node_selector
        assert pod_spec["tolerations"] == tolerations
        assert pod_spec["affinity"] == affinity

    def test_airflow_operator_manager_scheduling_overrides_platform_node_pool(self, kube_version):
        """manager.{nodeSelector,tolerations,affinity} take precedence over the platform node pool (default idiom)."""
        manager_selector = {"astronomer.io/nodepool": "dedicated-operator"}
        manager_tolerations = [{"key": "operator", "operator": "Exists", "effect": "NoSchedule"}]
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {
                    "airflowOperator": {"enabled": True},
                    "platformNodePool": {
                        "nodeSelector": {"astronomer.io/nodepool": "platform"},
                        "tolerations": [{"key": "platform", "operator": "Exists", "effect": "NoSchedule"}],
                        "affinity": {},
                    },
                },
                "airflow-operator": {
                    "manager": {
                        "nodeSelector": manager_selector,
                        "tolerations": manager_tolerations,
                    },
                },
            },
            show_only=["charts/airflow-operator/templates/manager/controller-manager-deployment.yaml"],
        )
        assert len(docs) == 1
        pod_spec = docs[0]["spec"]["template"]["spec"]
        assert pod_spec["nodeSelector"] == manager_selector
        assert pod_spec["tolerations"] == manager_tolerations

    @pytest.mark.parametrize(
        "operator_enabled,np_enabled,should_render",
        [
            (True, True, True),
            (True, False, False),
            (False, True, False),
            (False, False, False),
        ],
    )
    def test_airflow_operator_networkpolicy_renders(self, kube_version, operator_enabled, np_enabled, should_render):
        """The operator NetworkPolicy renders only when both the operator and global networkPolicy are enabled."""
        np_file = "charts/airflow-operator/templates/manager/controller-manager-networkpolicy.yaml"
        values = {
            "global": {
                "airflowOperator": {"enabled": operator_enabled},
                "networkPolicy": {"enabled": np_enabled},
            },
        }
        if should_render:
            docs = render_chart(
                validate_objects=False,
                kube_version=kube_version,
                values=values,
                show_only=[np_file],
            )
            assert len(docs) == 1
            assert docs[0]["kind"] == "NetworkPolicy"
            assert docs[0]["apiVersion"] == "networking.k8s.io/v1"
            assert docs[0]["metadata"]["name"] == "release-name-airflow-operator-policy"
        else:
            # When the policy is gated off the template renders empty; helm errors when
            # --show-only targets an all-empty template, so render the full chart and
            # assert no operator NetworkPolicy is emitted.
            docs = render_chart(
                validate_objects=False,
                kube_version=kube_version,
                values=values,
            )
            operator_policies = [
                doc
                for doc in docs
                if doc.get("kind") == "NetworkPolicy"
                and doc.get("metadata", {}).get("name", "") == "release-name-airflow-operator-policy"
            ]
            assert operator_policies == []

    def test_airflow_operator_networkpolicy_ingress_rules(self, kube_version):
        """The operator NetworkPolicy exposes the webhook port and allows prometheus to scrape the manager."""
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {
                    "airflowOperator": {"enabled": True},
                    "networkPolicy": {"enabled": True},
                },
            },
            show_only=["charts/airflow-operator/templates/manager/controller-manager-networkpolicy.yaml"],
        )
        assert len(docs) == 1
        doc = docs[0]
        assert doc["spec"]["policyTypes"] == ["Ingress"]
        assert doc["spec"]["podSelector"]["matchLabels"] == {
            "tier": "operator",
            "component": "controller-manager",
            "release": "release-name",
        }

        ingress = doc["spec"]["ingress"]
        assert len(ingress) == 2

        # First rule: webhook port open to any source (no "from" restriction).
        webhook_rule = ingress[0]
        assert "from" not in webhook_rule
        assert webhook_rule["ports"] == [{"protocol": "TCP", "port": 9443}]

        # Second rule: prometheus may scrape the manager upstream metrics port.
        prometheus_rule = ingress[1]
        assert prometheus_rule["ports"] == [{"protocol": "TCP", "port": 8080}]
        assert prometheus_rule["from"] == [
            {
                "podSelector": {
                    "matchLabels": {
                        "tier": "monitoring",
                        "component": "prometheus",
                        "release": "release-name",
                    }
                }
            }
        ]

    def test_operator_resource_names_within_dns_limits(self, kube_version):
        """Operator resource names must stay within k8s name limits with a long release name.

        The manager Deployment/Service/ConfigMap/ServiceAccount names were deliberately
        shortened (e.g. -aocm, -aom-config) so they don't consume a customer's release-name
        headroom against the 63-char DNS-label limit that k8s/helm enforce. This guards
        against an upstream chart sync silently re-lengthening them (see review on commit
        44e45982). The webhook Service keeps the longest release-prefixed suffix
        (-airflow-operator-webhook-service, 33 chars), so a 30-char release name must still
        leave its name <= 63 (33 + 30 = 63).
        """
        long_release_name = "a" * 30
        show_only = [
            "charts/airflow-operator/templates/manager/controller-manager-deployment.yaml",
            "charts/airflow-operator/templates/manager/controller-manager-metrics-service.yaml",
            "charts/airflow-operator/templates/manager/manager-config-configmap.yaml",
            "charts/airflow-operator/templates/manager/webhook-service.yaml",
            "charts/airflow-operator/templates/rbac/controller-manager-serviceaccount.yaml",
            "charts/airflow-operator/templates/rbac/leader-election-role.yaml",
            "charts/airflow-operator/templates/rbac/leader-election-rolebinding.yaml",
            "charts/airflow-operator/templates/certmanager/selfsigned-issuer.yaml",
            "charts/airflow-operator/templates/certmanager/serving-cert-certificate.yaml",
            "charts/airflow-operator/templates/webhooks/mutating-webhook-configuration.yaml",
            "charts/airflow-operator/templates/webhooks/validating-webhook-configuration.yaml",
        ]
        docs = render_chart(
            name=long_release_name,
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {
                    "airflowOperator": {"enabled": True},
                },
                "airflow-operator": {
                    "manager": {"metrics": {"enabled": True}},
                    "webhooks": {"enabled": True},
                    "certManager": {"enabled": True},
                },
            },
            show_only=show_only,
        )
        assert docs, "expected operator resources to render"
        for doc in docs:
            name = doc["metadata"]["name"]
            # Service names become DNS labels (63-char cap); other resource names are
            # DNS subdomains (253-char cap).
            limit = 63 if doc["kind"] == "Service" else 253
            assert len(name) <= limit, f"{doc['kind']}/{name} is {len(name)} chars, exceeds {limit}"

    def test_operator_resource_names_are_release_prefixed(self, kube_version):
        release = "custom-rel"
        show_only = [
            "charts/airflow-operator/templates/manager/controller-manager-deployment.yaml",
            "charts/airflow-operator/templates/manager/controller-manager-metrics-service.yaml",
            "charts/airflow-operator/templates/manager/webhook-service.yaml",
            "charts/airflow-operator/templates/rbac/manager-role-clusterrole.yaml",
            "charts/airflow-operator/templates/rbac/manager-rolebinding-clusterrole.yaml",
        ]
        docs = render_chart(
            name=release,
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {
                    "airflowOperator": {"enabled": True},
                    "rbac": {"enabled": True},
                },
                "airflow-operator": {
                    "manager": {"metrics": {"enabled": True}},
                    "webhooks": {"enabled": True},
                },
            },
            show_only=show_only,
        )
        names = {(doc["kind"], doc["metadata"]["name"]) for doc in docs}
        assert ("Deployment", f"{release}-aocm") in names
        assert ("Service", f"{release}-aocm-metrics-service") in names
        assert ("Service", f"{release}-airflow-operator-webhook-service") in names
        assert ("ClusterRole", f"{release}-airflow-operator-manager-role") in names
        assert ("ClusterRoleBinding", f"{release}-airflow-operator-manager-rolebinding") in names
        for kind, name in names:
            assert name.startswith(f"{release}-"), f"{kind}/{name} is not prefixed by the release name"
        binding = next(doc for doc in docs if doc["kind"] == "ClusterRoleBinding")
        assert binding["roleRef"]["name"] == f"{release}-airflow-operator-manager-role"

    @pytest.mark.parametrize("openshift_enabled", [True, False])
    def test_airflow_operator_openshift_flag(self, kube_version, openshift_enabled):
        """global.openshift.enabled must propagate to the manager as the --openshift arg."""
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {
                    "airflowOperator": {"enabled": True},
                    "openshift": {"enabled": openshift_enabled},
                },
            },
            show_only=["charts/airflow-operator/templates/manager/controller-manager-deployment.yaml"],
        )
        assert len(docs) == 1
        args = get_containers_by_name(docs[0], include_init_containers=False)["manager"]["args"]
        assert ("--openshift" in args) is openshift_enabled

    @pytest.mark.parametrize("keda_enabled", [True, False])
    def test_airflow_operator_keda_flag(self, kube_version, keda_enabled):
        """global.keda.enabled must propagate to the manager as the --keda arg.

        Without it the operator still creates scaling objects, it just stops noticing when one is
        changed or deleted underneath it, so drift goes uncorrected. Off by default, because the
        platform does not install KEDA and the flag means nothing where it is absent.
        """
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {
                    "airflowOperator": {"enabled": True},
                    "keda": {"enabled": keda_enabled},
                },
            },
            show_only=["charts/airflow-operator/templates/manager/controller-manager-deployment.yaml"],
        )
        assert len(docs) == 1
        args = get_containers_by_name(docs[0], include_init_containers=False)["manager"]["args"]
        assert ("--keda" in args) is keda_enabled

    @pytest.mark.parametrize(
        "sa_create,rbac_enabled,expected_sa_name,sa_object_rendered",
        [
            (True, True, "release-name-aocm", True),
            (True, False, "default", False),
            (False, True, "default", False),
            (False, False, "default", False),
        ],
    )
    def test_airflow_operator_serviceaccount_name(
        self, kube_version, sa_create, rbac_enabled, expected_sa_name, sa_object_rendered
    ):
        values = {
            "global": {
                "airflowOperator": {"enabled": True},
                "rbac": {"enabled": rbac_enabled},
            },
            "airflow-operator": {
                "serviceAccount": {"create": sa_create},
            },
        }
        # Full-chart render: when the SA template gates off it renders empty, and
        # --show-only errors on an all-empty template.
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values=values,
        )
        deployment = next(
            doc for doc in docs if doc.get("kind") == "Deployment" and doc.get("metadata", {}).get("name") == "release-name-aocm"
        )
        assert deployment["spec"]["template"]["spec"]["serviceAccountName"] == expected_sa_name

        operator_sas = [
            doc
            for doc in docs
            if doc.get("kind") == "ServiceAccount" and doc.get("metadata", {}).get("name") == "release-name-aocm"
        ]
        assert bool(operator_sas) is sa_object_rendered

    @pytest.mark.parametrize(
        "operator_values",
        [
            pytest.param({"global": {"airflowOperator": {"enabled": False}}}, id="explicitly-disabled"),
            pytest.param({}, id="default-unset"),
        ],
    )
    def test_airflow_operator_disabled_renders_nothing(self, kube_version, operator_values):
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values=operator_values,
        )
        operator_docs = [f"{doc.get('kind')}/{doc.get('metadata', {}).get('name')}" for doc in docs if _is_operator_doc(doc)]
        assert operator_docs == [], f"expected no operator resources when disabled, got: {operator_docs}"

    @pytest.mark.parametrize(
        "airflow_operator_values,global_enabled,should_render",
        [
            # subchart flag unset -> global flag decides
            pytest.param({}, True, True, id="subchart-unset-global-true"),
            pytest.param({}, False, False, id="subchart-unset-global-false"),
            # subchart flag set -> it wins over the global flag (first-found-wins condition)
            pytest.param({"enabled": True}, True, True, id="subchart-true-global-true"),
            pytest.param({"enabled": False}, True, False, id="subchart-false-global-true"),
            pytest.param({"enabled": True}, False, False, id="subchart-true-global-false"),
            pytest.param({"enabled": False}, False, False, id="subchart-false-global-false"),
        ],
    )
    def test_airflow_operator_subchart_flag_precedence(self, kube_version, airflow_operator_values, global_enabled, should_render):
        values = {
            "global": {
                "airflowOperator": {"enabled": global_enabled},
                "plane": {"mode": "unified"},
            },
        }
        if airflow_operator_values:
            values["airflow-operator"] = airflow_operator_values

        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values=values,
        )
        operator_docs = [doc for doc in docs if _is_operator_doc(doc)]
        if should_render:
            kinds = {doc["kind"] for doc in operator_docs}
            assert "Deployment" in kinds, f"operator rendered without the controller Deployment: {sorted(kinds)}"
            assert "CustomResourceDefinition" in kinds
        else:
            names = [f"{doc['kind']}/{doc['metadata']['name']}" for doc in operator_docs]
            assert names == [], f"expected no operator resources, got: {names}"

    @pytest.mark.parametrize(
        "plane_mode,should_render",
        [
            ("data", True),
            ("unified", True),
            ("control", False),
        ],
    )
    def test_airflow_operator_rbac(self, kube_version, plane_mode, should_render):
        """Operator rbac resources only render on planes (data, unified), not on the control plane when on global.rbac.enabled ."""
        rbac_templates = sorted(
            str(x.relative_to(git_root_dir)) for x in Path(f"{git_root_dir}/charts/airflow-operator/templates/rbac").glob("*")
        )
        values = {
            "global": {
                "airflowOperator": {"enabled": True},
                "plane": {"mode": plane_mode},
                "rbac": {"enabled": False},
            },
        }
        if should_render:
            docs = render_chart(
                kube_version=kube_version,
                values=values,
                show_only=rbac_templates,
            )
            assert len(docs) == 0
        else:
            # On the control plane the operator templates render empty. helm errors with
            # "could not find template" when --show-only targets an all-empty template, so
            # render the full chart and assert no operator CRDs are emitted.
            docs = render_chart(
                kube_version=kube_version,
                values=values,
            )
            operator_docs = [f"{doc.get('kind')}/{doc.get('metadata', {}).get('name')}" for doc in docs if _is_operator_doc(doc)]
            assert not operator_docs, f"control plane must not render operator resources, got: {operator_docs}"

    @pytest.mark.parametrize(
        "extra_args,expected",
        [
            ({"keda": ""}, "--keda"),
            ({"log-level": "debug"}, "--log-level=debug"),
        ],
    )
    def test_airflow_operator_extra_args(self, kube_version, extra_args, expected):
        """operator extraArgs render as manager args, valued and valueless."""
        docs = render_chart(
            validate_objects=False,
            kube_version=kube_version,
            values={
                "global": {"airflowOperator": {"enabled": True}},
                "airflow-operator": {"extraArgs": extra_args},
            },
            show_only=["charts/airflow-operator/templates/manager/controller-manager-deployment.yaml"],
        )
        assert len(docs) == 1
        args = get_containers_by_name(docs[0], include_init_containers=False)["manager"]["args"]
        assert expected in args
