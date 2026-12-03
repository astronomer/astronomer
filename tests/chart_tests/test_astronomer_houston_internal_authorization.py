import re

import pytest

from tests import supported_k8s_versions
from tests.utils.chart import render_chart


@pytest.mark.parametrize(
    "kube_version",
    supported_k8s_versions,
)
class TestHoustonInternalAuthorization:
    def test_ingress_with_authorization_defaults(self, kube_version):
        """Test Alertmanager Service with authSidecar."""
        docs = render_chart(
            kube_version=kube_version,
            values={},
            show_only=[
                "charts/alertmanager/templates/ingress.yaml",
                "charts/grafana/templates/grafana-ingress.yaml",
                "charts/prometheus/templates/ingress.yaml",
            ],
        )

        for doc in docs:
            assert doc["kind"] == "Ingress"
            assert doc["apiVersion"] == "networking.k8s.io/v1"
            assert (
                "http://release-name-houston.default.svc.cluster.local:8871/v1/authorization"
                in doc["metadata"]["annotations"]["nginx.ingress.kubernetes.io/auth-url"]
            )

    def test_ingress_with_authorization_with_control_mode(self, kube_version):
        """Test Alertmanager Service with authSidecar."""
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"plane": {"mode": "control"}}},
            show_only=[
                "charts/alertmanager/templates/ingress.yaml",
                "charts/grafana/templates/grafana-ingress.yaml",
                "charts/prometheus/templates/ingress.yaml",
            ],
        )
        assert len(docs) == 3
        for doc in docs:
            assert doc["kind"] == "Ingress"
            assert doc["apiVersion"] == "networking.k8s.io/v1"
            assert (
                "http://release-name-houston.default.svc.cluster.local:8871/v1/authorization"
                in doc["metadata"]["annotations"]["nginx.ingress.kubernetes.io/auth-url"]
            )

    def test_ingress_with_authorization_with_dataplane_mode(self, kube_version):
        """Test Alertmanager Service with authSidecar."""
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"plane": {"mode": "data", "domainPrefix": "dp01"}}},
            show_only=[
                "charts/alertmanager/templates/ingress.yaml",
                "charts/grafana/templates/grafana-ingress.yaml",
                "charts/prometheus/templates/ingress.yaml",
            ],
        )

        assert len(docs) == 1
        for doc in docs:
            assert doc["kind"] == "Ingress"
            assert doc["apiVersion"] == "networking.k8s.io/v1"
            assert (
                "https://houston.example.com/v1/authorization"
                in doc["metadata"]["annotations"]["nginx.ingress.kubernetes.io/auth-url"]
            )


MONITORING_INGRESSES = [
    "charts/alertmanager/templates/ingress.yaml",
    "charts/grafana/templates/grafana-ingress.yaml",
    "charts/prometheus/templates/ingress.yaml",
]


@pytest.mark.parametrize(
    "global_values,expected_auth_url",
    [
        (
            {"plane": {"mode": "unified"}},
            "http://release-name-houston-auth-proxy.default.svc.cluster.local:8872/v1/authorization",
        ),
        (
            {"plane": {"mode": "control"}},
            "http://release-name-houston-auth-proxy.default.svc.cluster.local:8872/v1/authorization",
        ),
        (
            {"plane": {"mode": "unified"}, "clusterDomain": "cluster.example.net"},
            "http://release-name-houston-auth-proxy.default.svc.cluster.example.net:8872/v1/authorization",
        ),
    ],
    ids=["unified", "control", "custom-cluster-domain"],
)
def test_monitoring_ingresses_check_auth_through_the_auth_proxy(global_values, expected_auth_url):
    docs = render_chart(
        values={"global": {"authProxy": {"enabled": True}, **global_values}},
        show_only=MONITORING_INGRESSES,
    )

    assert len(docs) == 3
    assert {doc["metadata"]["annotations"]["nginx.ingress.kubernetes.io/auth-url"] for doc in docs} == {expected_auth_url}


def test_data_plane_monitoring_ingress_ignores_the_auth_proxy_flag():
    docs = render_chart(
        values={"global": {"authProxy": {"enabled": True}, "plane": {"mode": "data", "domainPrefix": "dp01"}}},
        show_only=MONITORING_INGRESSES,
    )

    assert [doc["metadata"]["annotations"]["nginx.ingress.kubernetes.io/auth-url"] for doc in docs] == [
        "https://houston.example.com/v1/authorization"
    ]


MONITORING_SIDECAR_CONFIGMAPS = [
    "charts/alertmanager/templates/alertmanager-auth-sidecar-configmap.yaml",
    "charts/grafana/templates/grafana-auth-sidecar-configmap.yaml",
    "charts/prometheus/templates/prometheus-auth-sidecar-configmap.yaml",
]
STRIPPED_COOKIES = "astronomer_[A-Za-z0-9_]+_(?:auth|session)"
STRIP_DIRECTIVE = "proxy_set_header Cookie $apc_upstream_cookie;"


def test_monitoring_ingresses_relay_auth_cookies_and_strip_session_cookies_with_the_auth_proxy():
    docs = render_chart(
        values={"global": {"authProxy": {"enabled": True}, "controlPlaneHA": {"cookieName": "my-sess.cookie"}}},
        show_only=MONITORING_INGRESSES,
    )

    assert len(docs) == 3
    for doc in docs:
        assert doc["metadata"]["annotations"]["nginx.ingress.kubernetes.io/auth-always-set-cookie"] == "true"
        snippet = doc["metadata"]["annotations"]["nginx.ingress.kubernetes.io/configuration-snippet"]
        assert f"(?:{STRIPPED_COOKIES}|my-sess\\.cookie)=" in snippet
        assert snippet.count("set $apc_upstream_cookie $1$2;") == 5
        assert snippet.index("return 400;") > snippet.rindex("set $apc_upstream_cookie $1$2;")
        assert snippet.rstrip().endswith(STRIP_DIRECTIVE)


def test_monitoring_sidecars_strip_session_cookies_only_before_the_upstream():
    docs = render_chart(
        values={"global": {"authProxy": {"enabled": True}, "authSidecar": {"enabled": True}}},
        show_only=MONITORING_SIDECAR_CONFIGMAPS,
    )

    assert len(docs) == 3
    for doc in docs:
        conf = "".join(doc["data"].values())
        auth_location = re.split(r"location\s+=\s+/auth \{", conf)[1].split("}")[0]
        root_location = conf.split("location / {")[1]
        assert STRIP_DIRECTIVE not in auth_location
        assert root_location.index(STRIP_DIRECTIVE) < root_location.index("proxy_pass")


@pytest.mark.parametrize("auth_sidecar", [False, True], ids=["ingress", "sidecar"])
def test_monitoring_ui_cookies_pass_through_without_the_auth_proxy(auth_sidecar):
    docs = render_chart(
        values={"global": {"authSidecar": {"enabled": auth_sidecar}}},
        show_only=MONITORING_SIDECAR_CONFIGMAPS if auth_sidecar else MONITORING_INGRESSES,
    )

    assert len(docs) == 3
    assert [
        doc["metadata"]["name"] for doc in docs if "apc_upstream_cookie" in str(doc) or "auth-always-set-cookie" in str(doc)
    ] == []


MONITORING_WORKLOADS = [
    "charts/alertmanager/templates/alertmanager-statefulset.yaml",
    "charts/grafana/templates/grafana-deployment.yaml",
    "charts/prometheus/templates/prometheus-statefulset.yaml",
]


def auth_sidecar_config_checksums(global_values):
    docs = render_chart(values={"global": {"authSidecar": {"enabled": True}, **global_values}}, show_only=MONITORING_WORKLOADS)
    assert len(docs) == 3
    return {
        doc["metadata"]["name"]: (doc["spec"]["template"]["metadata"].get("annotations") or {}).get("checksum/auth-sidecar-config")
        for doc in docs
    }


def test_monitoring_workloads_roll_when_their_auth_sidecar_config_changes():
    with_auth_proxy = auth_sidecar_config_checksums({"authProxy": {"enabled": True}})
    with_cookie_override = auth_sidecar_config_checksums(
        {"authProxy": {"enabled": True}, "controlPlaneHA": {"cookieName": "my-sess.cookie"}}
    )

    assert all(with_auth_proxy.values())
    assert all(with_auth_proxy[name] != with_cookie_override[name] for name in with_auth_proxy)


def test_monitoring_workloads_have_no_auth_sidecar_checksum_without_the_auth_proxy():
    assert set(auth_sidecar_config_checksums({}).values()) == {None}
