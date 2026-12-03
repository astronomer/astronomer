import functools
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


MONITORING_SIDECAR_CONFIGMAPS = [
    "charts/alertmanager/templates/alertmanager-auth-sidecar-configmap.yaml",
    "charts/grafana/templates/grafana-auth-sidecar-configmap.yaml",
    "charts/prometheus/templates/prometheus-auth-sidecar-configmap.yaml",
]
MONITORING_WORKLOADS = [
    "charts/alertmanager/templates/alertmanager-statefulset.yaml",
    "charts/grafana/templates/grafana-deployment.yaml",
    "charts/prometheus/templates/prometheus-statefulset.yaml",
]
STRIP_DIRECTIVE = "proxy_set_header Cookie $apc_upstream_cookie;"
STRIP_IF_BLOCK = re.compile(r'if \(\$apc_upstream_cookie ~ "(.+)"\) \{\s*(.+?);\s*\}')
AUTH_PROXY_WITH_COOKIE_OVERRIDE = {"authProxy": {"enabled": True}, "controlPlaneHA": {"cookieName": "my-sess.cookie"}}


def sidecar_auth_location(conf):
    return re.split(r"location\s+=\s+/auth \{", conf)[1].split("}")[0]


def sidecar_root_location(conf):
    return conf.split("location / {")[1].split("location /healthz")[0]


@functools.cache
def rendered_strip_configs():
    ingresses = render_chart(values={"global": AUTH_PROXY_WITH_COOKIE_OVERRIDE}, show_only=MONITORING_INGRESSES)
    sidecars = render_chart(
        values={"global": {**AUTH_PROXY_WITH_COOKIE_OVERRIDE, "authSidecar": {"enabled": True}}},
        show_only=MONITORING_SIDECAR_CONFIGMAPS,
    )
    configs = {
        doc["metadata"]["name"]: doc["metadata"]["annotations"]["nginx.ingress.kubernetes.io/configuration-snippet"]
        for doc in ingresses
    }
    configs |= {doc["metadata"]["name"]: sidecar_root_location("".join(doc["data"].values())) for doc in sidecars}
    assert len(configs) == 6
    return configs


def strip_cookies_like_nginx(config, cookie_header):
    value = cookie_header
    for pattern, action in STRIP_IF_BLOCK.findall(config):
        match = re.search(pattern, value)
        if not match:
            continue
        if action == "return 400":
            return 400
        value = re.sub(r"\$(\d)", lambda ref: match.group(int(ref.group(1))), action.removeprefix("set $apc_upstream_cookie "))
    return value


LOOKALIKES = "xastronomer_a_auth=1; astronomer_a_auth_extra=2; my_astronomer_a_auth=3; my-sessXcookie=4"


@pytest.mark.parametrize(
    "cookie_header,expected",
    [
        ("a=1; astronomer_cp_example_com_auth=T; b=2", "a=1; b=2"),
        ("astronomer_cp_example_com_session=S; b=2", "b=2"),
        ("a=1; astronomer_cp_example_com_auth=T", "a=1"),
        ("astronomer_cp_example_com_auth=T", ""),
        ("a=1;astronomer_x_auth=T;b=2", "a=1;b=2"),
        (
            "grafana_session=g; astronomer_g_io_auth=1; astronomer_cp1_g_io_auth=2; x=y; astronomer_g_io_session=3",
            "grafana_session=g; x=y",
        ),
        ("my-sess.cookie=Z; a=1", "a=1"),
        (LOOKALIKES, LOOKALIKES),
        ("; ".join(f"astronomer_install{i}_auth={i}" for i in range(10)) + "; a=1", "a=1"),
        ("; ".join(f"astronomer_install{i}_auth={i}" for i in range(11)) + "; a=1", 400),
    ],
    ids=["middle", "start", "end", "only", "no-space", "ha-names", "override", "lookalikes", "ten", "eleven-refused"],
)
def test_monitoring_uis_strip_session_cookies_with_the_auth_proxy(cookie_header, expected):
    assert {
        name: strip_cookies_like_nginx(config, cookie_header) for name, config in rendered_strip_configs().items()
    } == dict.fromkeys(rendered_strip_configs(), expected)


def test_monitoring_ingresses_relay_auth_cookies_and_send_the_stripped_header_upstream():
    docs = render_chart(values={"global": {"authProxy": {"enabled": True}}}, show_only=MONITORING_INGRESSES)

    assert len(docs) == 3
    for doc in docs:
        assert doc["metadata"]["annotations"]["nginx.ingress.kubernetes.io/auth-always-set-cookie"] == "true"
        assert (
            doc["metadata"]["annotations"]["nginx.ingress.kubernetes.io/configuration-snippet"].rstrip().endswith(STRIP_DIRECTIVE)
        )


def test_monitoring_sidecars_strip_session_cookies_only_before_the_upstream():
    docs = render_chart(
        values={"global": {"authProxy": {"enabled": True}, "authSidecar": {"enabled": True}}},
        show_only=MONITORING_SIDECAR_CONFIGMAPS,
    )

    assert len(docs) == 3
    for doc in docs:
        conf = "".join(doc["data"].values())
        root_location = sidecar_root_location(conf)
        assert STRIP_DIRECTIVE not in sidecar_auth_location(conf)
        assert root_location.index(STRIP_DIRECTIVE) < root_location.index("proxy_pass")


def auth_sidecar_config_checksums(global_values):
    docs = render_chart(values={"global": global_values}, show_only=MONITORING_WORKLOADS)
    assert len(docs) == 3
    return {
        doc["metadata"]["name"]: (doc["spec"]["template"]["metadata"].get("annotations") or {}).get("checksum/auth-sidecar-config")
        for doc in docs
    }


def test_monitoring_workloads_roll_when_their_auth_sidecar_config_changes():
    with_auth_proxy = auth_sidecar_config_checksums({"authProxy": {"enabled": True}, "authSidecar": {"enabled": True}})
    with_cookie_override = auth_sidecar_config_checksums({**AUTH_PROXY_WITH_COOKIE_OVERRIDE, "authSidecar": {"enabled": True}})

    assert all(with_auth_proxy.values())
    assert all(with_auth_proxy[name] != with_cookie_override[name] for name in with_auth_proxy)


@pytest.mark.parametrize(
    "global_values",
    [{"authSidecar": {"enabled": True}}, {"authProxy": {"enabled": True}}],
    ids=["sidecar-without-auth-proxy", "auth-proxy-without-sidecar"],
)
def test_monitoring_workloads_have_no_auth_sidecar_checksum_unless_both_are_on(global_values):
    assert set(auth_sidecar_config_checksums(global_values).values()) == {None}


@pytest.mark.parametrize("auth_sidecar", [False, True], ids=["ingress", "sidecar"])
def test_monitoring_uis_render_nothing_new_without_the_auth_proxy(auth_sidecar):
    docs = render_chart(
        values={"global": {"authSidecar": {"enabled": auth_sidecar}}},
        show_only=MONITORING_SIDECAR_CONFIGMAPS if auth_sidecar else MONITORING_INGRESSES,
    )

    assert len(docs) == 3
    assert [
        doc["metadata"]["name"] for doc in docs if "apc_upstream_cookie" in str(doc) or "auth-always-set-cookie" in str(doc)
    ] == []


DATA_PLANE_WITH_AUTH_PROXY = {"authProxy": {"enabled": True}, "plane": {"mode": "data", "domainPrefix": "dp01"}}


def test_data_plane_prometheus_ingress_checks_auth_publicly_and_strips_session_cookies():
    docs = render_chart(values={"global": DATA_PLANE_WITH_AUTH_PROXY}, show_only=MONITORING_INGRESSES)

    assert len(docs) == 1
    annotations = docs[0]["metadata"]["annotations"]
    assert annotations["nginx.ingress.kubernetes.io/auth-url"] == "https://houston.example.com/v1/authorization"
    assert annotations["nginx.ingress.kubernetes.io/auth-always-set-cookie"] == "true"
    snippet = annotations["nginx.ingress.kubernetes.io/configuration-snippet"]
    assert strip_cookies_like_nginx(snippet, "a=1; astronomer_example_com_session=S") == "a=1"


def test_data_plane_prometheus_sidecar_strips_session_cookies_and_rolls_on_changes():
    docs = render_chart(
        values={"global": {**DATA_PLANE_WITH_AUTH_PROXY, "authSidecar": {"enabled": True}}},
        show_only=[
            "charts/prometheus/templates/prometheus-auth-sidecar-configmap.yaml",
            "charts/prometheus/templates/prometheus-statefulset.yaml",
        ],
    )

    by_kind = {doc["kind"]: doc for doc in docs}
    root_location = sidecar_root_location("".join(by_kind["ConfigMap"]["data"].values()))
    assert strip_cookies_like_nginx(root_location, "a=1; astronomer_example_com_session=S") == "a=1"
    assert by_kind["StatefulSet"]["spec"]["template"]["metadata"]["annotations"]["checksum/auth-sidecar-config"]


@pytest.mark.parametrize(
    "pod_annotations",
    [{"global": {"podAnnotations": {"team": "monitoring"}}}, {"grafana": {"podAnnotations": {"team": "monitoring"}}}],
    ids=["global", "grafana"],
)
def test_grafana_keeps_pod_annotations_beside_the_auth_sidecar_checksum(pod_annotations):
    values = {"global": {"authProxy": {"enabled": True}, "authSidecar": {"enabled": True}}}
    values["global"] |= pod_annotations.get("global", {})
    values |= {key: value for key, value in pod_annotations.items() if key != "global"}
    docs = render_chart(values=values, show_only=["charts/grafana/templates/grafana-deployment.yaml"])

    annotations = docs[0]["spec"]["template"]["metadata"]["annotations"]
    assert annotations["team"] == "monitoring"
    assert annotations["checksum/auth-sidecar-config"]
