import pytest

from tests import supported_k8s_versions
from tests.utils import get_containers_by_name, get_env_vars_dict
from tests.utils.chart import render_chart

CONTROL_MODE = {"global": {"plane": {"mode": "control"}}}


@pytest.mark.parametrize(
    "kube_version",
    supported_k8s_versions,
)
class TestDpLinkDeployment:
    def test_dp_link_deployment_defaults(self, kube_version):
        """Test the default configuration of the DP-Link deployment.

        dp-link renders in control/unified mode, so the mode is requested explicitly here.
        """
        docs = render_chart(
            kube_version=kube_version,
            values=CONTROL_MODE,
            show_only=["charts/astronomer/templates/dp-link/dp-link-deployment.yaml"],
        )

        assert len(docs) == 1
        dp_link_deployment = docs[0]
        assert dp_link_deployment["kind"] == "Deployment"
        assert dp_link_deployment["metadata"]["name"] == "release-name-dp-link"

        assert dp_link_deployment["spec"]["replicas"] == 2
        assert dp_link_deployment["spec"]["selector"]["matchLabels"] == {
            "tier": "astronomer",
            "component": "dp-link",
            "release": "release-name",
        }

        # Ensure the core labels are in the pod template
        assert {
            "tier": "astronomer",
            "component": "dp-link",
            "release": "release-name",
            "app": "dp-link",
            "plane": "control",
        }.items() <= dp_link_deployment["spec"]["template"]["metadata"]["labels"].items()

        c_by_name = get_containers_by_name(dp_link_deployment)
        assert len(c_by_name) == 1
        dp_link_container = c_by_name["dp-link"]

        assert dp_link_container["image"].startswith("quay.io/astronomer/ap-houston-api:")
        assert dp_link_container["securityContext"]["readOnlyRootFilesystem"]
        assert dp_link_container["command"] == ["/houston/bin/entrypoint"]
        assert dp_link_container["args"] == ["yarn", "run", "dplink"]

        # Verify all environment variables are set with default values
        dp_link_env = get_env_vars_dict(dp_link_container["env"])
        assert dp_link_env["NAMESPACE"] == "default"
        assert dp_link_env["JWT__CERT_PATH"] == "/etc/houston/tls/self"

        # Check that houston environment variables are present (e.g., database, JWT config)
        # These come from houston_environment helper
        assert "DATABASE__CONNECTION" in dp_link_env or "DATABASE_URL" in dp_link_env
        assert dp_link_env["DB_NAME"] == "release-name-houston"

        # Verify DP-Link specific environment variables are set with default values
        assert dp_link_env["WORKERS__DPLINK__CLAIM_INTERVAL_SECONDS"] == "30"
        assert dp_link_env["WORKERS__DPLINK__LEASE_RENEWAL_INTERVAL_SECONDS"] == "15"
        assert dp_link_env["WORKERS__DPLINK__LEASE_DURATION_SECONDS"] == "60"
        assert dp_link_env["WORKERS__DPLINK__UNREACHABLE_THRESHOLD_SECONDS"] == "90"
        assert dp_link_env["WORKERS__DPLINK__DEGRADED_THRESHOLD_SECONDS"] == "30"
        assert dp_link_env["WORKERS__DPLINK__RECONNECT_MAX_ATTEMPTS"] == "10"
        assert dp_link_env["WORKERS__DPLINK__INITIAL_RECONNECT_DELAY_SECONDS"] == "1"
        assert dp_link_env["WORKERS__DPLINK__MAX_RECONNECT_DELAY_SECONDS"] == "30"
        assert dp_link_env["WORKERS__DPLINK__RECONNECT_DELAY_MULTIPLIER"] == "2"
        assert dp_link_env["WORKERS__DPLINK__JITTER_FRACTION"] == "0.2"
        # Houston's own defaults: the fallback pull is off, every 300s when on. APC-2197.
        assert dp_link_env["DPLINK_FALLBACK_PULL_ENABLED"] == "false"
        assert dp_link_env["DPLINK_FALLBACK_PULL_INTERVAL_SECONDS"] == "300"

        # Bare names are not bound to DP-Link config in houston (CLAIM_INTERVAL_SECONDS
        # belongs to workers.navigator), so they must not be emitted. APC-1958.
        # DPLINK_* is not bare: houston binds DPLINK_FALLBACK_PULL_* to workers.dplink.
        bare_tunables = {
            n
            for n in dp_link_env
            if n.endswith(("_SECONDS", "_ATTEMPTS", "_MULTIPLIER", "_FRACTION"))
            and not n.startswith(("WORKERS__DPLINK__", "DPLINK_"))
        }
        assert not bare_tunables

        volumes = {v["name"]: v for v in docs[0]["spec"]["template"]["spec"]["volumes"]}
        # Check required volumes
        assert "etc-ssl-certs" in volumes
        assert volumes["etc-ssl-certs"]["emptyDir"] == {}
        assert "tmp" in volumes
        assert volumes["tmp"]["emptyDir"] == {}

    def test_dp_link_deployment_with_custom_probes(self, kube_version):
        """Test dp-link deployment with custom liveness and readiness probes."""
        custom_probes = {
            "livenessProbe": {
                "httpGet": {"path": "/health", "port": 8080},
                "initialDelaySeconds": 30,
                "periodSeconds": 10,
            },
            "readinessProbe": {
                "httpGet": {"path": "/ready", "port": 8080},
                "initialDelaySeconds": 10,
                "periodSeconds": 5,
            },
        }
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"plane": {"mode": "control"}}, "astronomer": {"dpLink": custom_probes}},
            show_only=["charts/astronomer/templates/dp-link/dp-link-deployment.yaml"],
        )

        assert len(docs) == 1
        c_by_name = get_containers_by_name(docs[0])
        dp_link_container = c_by_name["dp-link"]

        assert "livenessProbe" in dp_link_container
        assert dp_link_container["livenessProbe"]["httpGet"]["path"] == "/health"
        assert dp_link_container["livenessProbe"]["initialDelaySeconds"] == 30

        assert "readinessProbe" in dp_link_container
        assert dp_link_container["readinessProbe"]["httpGet"]["path"] == "/ready"
        assert dp_link_container["readinessProbe"]["initialDelaySeconds"] == 10

    @pytest.mark.parametrize("plane_mode,docs_len", [("control", 1), ("data", 0), ("unified", 1)])
    def test_dp_link_deployment_control_plane_modes(self, kube_version, plane_mode, docs_len):
        """dp-link is a control-plane component: it renders in control and unified mode
        (both control-plane-enabled), never in data mode."""
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"plane": {"mode": plane_mode}}},
            show_only=["charts/astronomer/templates/dp-link/dp-link-deployment.yaml"],
        )

        assert len(docs) == docs_len
        if docs_len != 0:
            assert docs[0]["spec"]["template"]["metadata"]["labels"]["plane"] == plane_mode

    @pytest.mark.parametrize("plane_mode,docs_len", [("control", 1), ("data", 0), ("unified", 1)])
    def test_dp_link_serviceaccount_control_plane_modes(self, kube_version, plane_mode, docs_len):
        """The service account renders in the same modes as the deployment it belongs to."""
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"plane": {"mode": plane_mode}}},
            show_only=["charts/astronomer/templates/dp-link/dp-link-serviceaccount.yaml"],
        )

        assert len(docs) == docs_len

    def test_dp_link_deployment_not_rendered_in_data_mode(self, kube_version):
        """dp-link never renders in data mode, even if explicitly enabled -- a data plane
        has no cross-cluster claim/lease to manage."""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "global": {"plane": {"mode": "data"}},
                "astronomer": {"dpLink": {"enabled": True}},
            },
            show_only=["charts/astronomer/templates/dp-link/dp-link-deployment.yaml"],
        )

        assert len(docs) == 0

    def test_dp_link_deployment_renders_when_laminar_enabled(self, kube_version):
        """dp-link renders when laminar is enabled even if dpLink.enabled is false --
        it transports hibernation status for the laminar integration."""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "global": {"plane": {"mode": "control"}, "laminar": {"enabled": True}},
                "astronomer": {"dpLink": {"enabled": False}},
            },
            show_only=["charts/astronomer/templates/dp-link/dp-link-deployment.yaml"],
        )

        assert len(docs) == 1

    def test_dp_link_deployment_disabled(self, kube_version):
        """Test that dp-link is not deployed when disabled in control mode."""
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"plane": {"mode": "control"}}, "astronomer": {"dpLink": {"enabled": False}}},
            show_only=["charts/astronomer/templates/dp-link/dp-link-deployment.yaml"],
        )

        assert len(docs) == 0

    def test_dp_link_deployment_custom_values(self, kube_version):
        """Test dp-link deployment with custom configuration values."""
        custom_values = {
            "global": {"plane": {"mode": "control"}},
            "astronomer": {
                "dpLink": {
                    "claimIntervalSeconds": 60,
                    "leaseRenewalIntervalSeconds": 30,
                    "leaseDurationSeconds": 120,
                    "unreachableThresholdSeconds": 180,
                    "degradedThresholdSeconds": 60,
                    "reconnectMaxAttempts": 20,
                    "initialReconnectDelaySeconds": 2,
                    "maxReconnectDelaySeconds": 60,
                    "reconnectDelayMultiplier": 3,
                    "jitterFraction": 0.5,
                    "replicas": 5,
                    "fallbackPull": {"enabled": True, "intervalSeconds": 120},
                }
            },
        }
        docs = render_chart(
            kube_version=kube_version,
            values=custom_values,
            show_only=["charts/astronomer/templates/dp-link/dp-link-deployment.yaml"],
        )

        assert len(docs) == 1
        assert docs[0]["spec"]["replicas"] == 5
        c_by_name = get_containers_by_name(docs[0])
        dp_link_env = get_env_vars_dict(c_by_name["dp-link"]["env"])

        assert dp_link_env["WORKERS__DPLINK__CLAIM_INTERVAL_SECONDS"] == "60"
        assert dp_link_env["WORKERS__DPLINK__LEASE_RENEWAL_INTERVAL_SECONDS"] == "30"
        assert dp_link_env["WORKERS__DPLINK__LEASE_DURATION_SECONDS"] == "120"
        assert dp_link_env["WORKERS__DPLINK__UNREACHABLE_THRESHOLD_SECONDS"] == "180"
        assert dp_link_env["WORKERS__DPLINK__DEGRADED_THRESHOLD_SECONDS"] == "60"
        assert dp_link_env["WORKERS__DPLINK__RECONNECT_MAX_ATTEMPTS"] == "20"
        assert dp_link_env["WORKERS__DPLINK__INITIAL_RECONNECT_DELAY_SECONDS"] == "2"
        assert dp_link_env["WORKERS__DPLINK__MAX_RECONNECT_DELAY_SECONDS"] == "60"
        assert dp_link_env["WORKERS__DPLINK__RECONNECT_DELAY_MULTIPLIER"] == "3"
        assert dp_link_env["WORKERS__DPLINK__JITTER_FRACTION"] == "0.5"
        assert dp_link_env["DPLINK_FALLBACK_PULL_ENABLED"] == "true"
        assert dp_link_env["DPLINK_FALLBACK_PULL_INTERVAL_SECONDS"] == "120"
        # Rendered once each, so a strategic merge patch has no duplicate to trip on.
        names = [e["name"] for e in get_containers_by_name(docs[0])["dp-link"]["env"]]
        assert names.count("DPLINK_FALLBACK_PULL_ENABLED") == 1
        assert names.count("DPLINK_FALLBACK_PULL_INTERVAL_SECONDS") == 1

    def test_dp_link_deployment_with_pod_annotations(self, kube_version):
        """Test dp-link deployment with custom pod annotations."""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "global": {"plane": {"mode": "control"}},
                "astronomer": {"dpLink": {"podAnnotations": {"custom-key": "custom-value"}}},
            },
            show_only=["charts/astronomer/templates/dp-link/dp-link-deployment.yaml"],
        )

        assert len(docs) == 1
        annotations = docs[0]["spec"]["template"]["metadata"]["annotations"]
        assert "custom-key" in annotations
        assert annotations["custom-key"] == "custom-value"

    def test_dp_link_deployment_private_registry(self, kube_version):
        """Test dp-link deployment with private registry."""
        secret_name = "my-registry-secret"
        docs = render_chart(
            kube_version=kube_version,
            values={
                "global": {"plane": {"mode": "control"}, "privateRegistry": {"enabled": True, "secretName": secret_name}},
            },
            show_only=["charts/astronomer/templates/dp-link/dp-link-deployment.yaml"],
        )

        assert len(docs) == 1
        image_pull_secrets = docs[0]["spec"]["template"]["spec"].get("imagePullSecrets", [])
        assert any(secret["name"] == secret_name for secret in image_pull_secrets)

    def test_dp_link_deployment_init_container_copy_certs(self, kube_version):
        """Test that the init container properly copies SSL certificates."""
        docs = render_chart(
            kube_version=kube_version,
            values=CONTROL_MODE,
            show_only=["charts/astronomer/templates/dp-link/dp-link-deployment.yaml"],
        )

        assert len(docs) == 1
        init_containers = docs[0]["spec"]["template"]["spec"]["initContainers"]
        assert [c["name"] for c in init_containers] == ["etc-ssl-certs-copier", "wait-for-secret"]

        init_container = init_containers[0]
        assert init_container["name"] == "etc-ssl-certs-copier"
        assert "cp -r /etc/ssl/certs" in init_container["command"][2]

        # Verify volume mount
        volume_mounts = {vm["name"]: vm["mountPath"] for vm in init_container["volumeMounts"]}
        assert volume_mounts["etc-ssl-certs"] == "/etc/ssl/certs_copy"

    def test_dp_link_waits_for_bootstrapped_backend_secret_in_env_mode(self, kube_version):
        """on a fresh install houston-backend holds the sentinel until
        houston's bootstrapper replaces it. dp-link reads DATABASE_URL by
        secretKeyRef once at start and Prisma never re-reads it, so it must not
        start until the Secret is bootstrapped. The gate polls its own mount of the
        Secret, since a mount is refreshed in place and an env var is not."""
        docs = render_chart(
            kube_version=kube_version,
            values=CONTROL_MODE,
            show_only=["charts/astronomer/templates/dp-link/dp-link-deployment.yaml"],
        )

        assert len(docs) == 1
        spec = docs[0]["spec"]["template"]["spec"]
        gate = next(c for c in spec["initContainers"] if c["name"] == "wait-for-secret")
        assert gate["volumeMounts"] == [
            {"name": "dp-link-backend-secret", "mountPath": "/etc/astronomer/backend", "readOnly": True}
        ]
        script = gate["command"][-1]
        assert "/etc/astronomer/backend/DATABASE_URL" in script
        assert "__ASTRONOMER_NOT_BOOTSTRAPPED__" in script

        volume = next(v for v in spec["volumes"] if v["name"] == "dp-link-backend-secret")
        assert volume["secret"] == {
            "secretName": "release-name-houston-backend",
            "defaultMode": 0o444,
            "items": [{"key": "connection", "path": "DATABASE_URL"}],
        }

        # The dp-link container keeps reading the secret from env, not the gate's mount.
        dp_link = get_containers_by_name(docs[0])["dp-link"]
        assert "dp-link-backend-secret" not in {vm["name"] for vm in dp_link["volumeMounts"]}
        env_vars = get_env_vars_dict(dp_link["env"])
        assert env_vars["DATABASE_URL"] == {"secretKeyRef": {"name": "release-name-houston-backend", "key": "connection"}}

    def test_dp_link_gate_uses_custom_backend_secret_name(self, kube_version):
        """A customer-provided backend secret has no sentinel, so the gate passes at
        once, but it must still mount the secret dp-link actually reads."""
        docs = render_chart(
            kube_version=kube_version,
            values={**CONTROL_MODE, "astronomer": {"houston": {"backendSecretName": "my-backend"}}},
            show_only=["charts/astronomer/templates/dp-link/dp-link-deployment.yaml"],
        )

        volume = next(v for v in docs[0]["spec"]["template"]["spec"]["volumes"] if v["name"] == "dp-link-backend-secret")
        assert volume["secret"]["secretName"] == "my-backend"

    def test_dp_link_user_provided_env_vars_and_secret_vars(self, kube_version):
        """Test that user-provided env vars and secret vars are injected into the dp-link container."""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "global": {"plane": {"mode": "control"}},
                "astronomer": {
                    "dpLink": {
                        "env": [
                            {"name": "MY_CUSTOM_VAR", "value": "custom-value"},
                            {"name": "ANOTHER_VAR", "value": "another-value"},
                        ],
                        "secret": [
                            {"envName": "MY_SECRET_VAR", "secretName": "my-secret", "secretKey": "my-key"},
                            {"envName": "ANOTHER_SECRET", "secretName": "other-secret"},
                        ],
                    }
                },
            },
            show_only=["charts/astronomer/templates/dp-link/dp-link-deployment.yaml"],
        )
        assert len(docs) == 1
        c_by_name = get_containers_by_name(docs[0])
        env_vars = get_env_vars_dict(c_by_name["dp-link"]["env"])
        assert env_vars["MY_CUSTOM_VAR"] == "custom-value"
        assert env_vars["ANOTHER_VAR"] == "another-value"
        assert env_vars["MY_SECRET_VAR"] == {"secretKeyRef": {"name": "my-secret", "key": "my-key"}}
        assert env_vars["ANOTHER_SECRET"] == {"secretKeyRef": {"name": "other-secret", "key": "value"}}
