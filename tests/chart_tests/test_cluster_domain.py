import base64
import json
import re

import pytest
import yaml

from tests.utils import get_all_features, get_containers_by_name, get_env_vars_dict
from tests.utils.chart import render_chart

CUSTOM_CLUSTER_DOMAIN = "cluster.example.net"


def scenario_values(plane_mode, global_overrides=None, astronomer_overrides=None):
    values = get_all_features()
    values["global"].update(
        {
            "clusterDomain": CUSTOM_CLUSTER_DOMAIN,
            "plane": {"mode": plane_mode, "domainPrefix": "dp01"},
            "postgresql": {"enabled": True},
            "istio": {"enabled": True, "gateway": {"enabled": True, "name": "istio-gateway"}},
        }
    )
    values["global"].update(global_overrides or {})
    values.setdefault("astronomer", {}).update(astronomer_overrides or {})
    return values


def rendered_text_by_object(values):
    rendered = {}
    for doc in render_chart(values=values, validate_objects=False):
        if doc["kind"] == "Secret" and doc.get("data"):
            doc["data"] = {key: base64.b64decode(value).decode(errors="replace") for key, value in doc["data"].items()}
        name = f"{doc['kind']}/{doc['metadata']['name']}"
        rendered[name] = rendered.get(name, "") + json.dumps(doc)
    return rendered


SCENARIOS = {
    "unified": (
        scenario_values("unified", global_overrides={"customLogging": {"enabled": False}}),
        {
            "Secret/astronomer-bootstrap",
            "ConfigMap/release-name-houston-config",
            "Deployment/release-name-commander",
            "Deployment/release-name-pilot",
            "StatefulSet/release-name-prometheus",
            "ConfigMap/release-name-laminar-env",
            "Certificate/release-name-airflow-operator-serving-cert",
            "Sidecar/default-sidecar-config",
            "VirtualService/release-name-alertmanager-virtualservice",
            "VirtualService/release-name-astroui-virtualservice",
            "VirtualService/release-name-grafana-virtualservice",
            "VirtualService/release-name-houston-virtualservice",
            "VirtualService/release-name-prometheus-virtualservice",
            "VirtualService/release-name-registry-virtualservice",
        },
    ),
    "unified-custom-logging": (
        scenario_values("unified"),
        {"Deployment/release-name-commander"},
    ),
    "data": (
        scenario_values("data", global_overrides={"customLogging": {"enabled": False}}),
        {
            "Secret/astronomer-bootstrap",
            "Deployment/release-name-commander",
            "Deployment/release-name-pilot",
            "ConfigMap/release-name-laminar-env",
            "VirtualService/release-name-commander-api-virtualservice",
            "VirtualService/release-name-commander-metadata-virtualservice",
            "VirtualService/release-name-elasticsearch-virtualservice",
            "VirtualService/release-name-prometheus-federate-virtualservice",
        },
    ),
    "data-without-domain-prefix": (
        scenario_values(
            "data",
            global_overrides={"customLogging": {"enabled": False}, "plane": {"mode": "data", "domainPrefix": None}},
        ),
        {"Deployment/release-name-commander"},
    ),
    "control-mcp-server": (
        scenario_values(
            "control",
            global_overrides={"authSidecar": {"enabled": False}, "istio": {"enabled": True, "gateway": {"enabled": False}}},
            astronomer_overrides={"mcpServer": {"enabled": True}},
        ),
        {
            "ConfigMap/release-name-houston-config",
            "Deployment/release-name-mcp-server",
            "Ingress/release-name-mcp-server-ingress",
        },
    ),
}


@pytest.mark.parametrize("scenario", SCENARIOS.keys())
def test_custom_cluster_domain_replaces_cluster_local_everywhere(scenario):
    values, objects_using_cluster_domain = SCENARIOS[scenario]
    rendered = rendered_text_by_object(values)

    assert [name for name, text in rendered.items() if "cluster.local" in text] == []
    assert {name for name in objects_using_cluster_domain if CUSTOM_CLUSTER_DOMAIN not in rendered.get(name, "")} == set()


def test_yaml_ambiguous_cluster_domain_renders_as_string():
    docs = render_chart(
        values={"global": {"clusterDomain": "true"}},
        show_only=[
            "charts/astronomer/templates/commander/commander-deployment.yaml",
            "charts/astronomer/templates/houston/houston-configmap.yaml",
        ],
    )
    docs_by_kind = {doc["kind"]: doc for doc in docs}

    commander_env = get_env_vars_dict(get_containers_by_name(docs_by_kind["Deployment"])["commander"]["env"])
    houston_config = yaml.safe_load(docs_by_kind["ConfigMap"]["data"]["production.yaml"])

    assert commander_env["COMMANDER_CLUSTER_DOMAIN"] == "true"
    assert houston_config["helm"]["clusterDomain"] == "true"


def test_airflow_operator_manager_receives_cluster_domain():
    docs = render_chart(
        values={"global": {"airflowOperator": {"enabled": True}, "clusterDomain": CUSTOM_CLUSTER_DOMAIN}},
        show_only=["charts/airflow-operator/templates/manager/controller-manager-deployment.yaml"],
        validate_objects=False,
    )

    manager_env = get_env_vars_dict(get_containers_by_name(docs[0])["manager"]["env"])

    assert manager_env["CLUSTER_DOMAIN"] == CUSTOM_CLUSTER_DOMAIN


def test_filesd_reloader_receives_cluster_domain():
    docs = render_chart(
        values={"global": {"clusterDomain": CUSTOM_CLUSTER_DOMAIN}},
        show_only=["charts/prometheus/templates/prometheus-statefulset.yaml"],
        validate_objects=False,
    )

    reloader_env = get_env_vars_dict(get_containers_by_name(docs[0])["filesd-reloader"]["env"])

    assert reloader_env["CLUSTER_DOMAIN"] == CUSTOM_CLUSTER_DOMAIN


def test_laminar_receives_cluster_domain():
    docs = render_chart(
        values={"global": {"laminar": {"enabled": True}, "plane": {"mode": "data"}, "clusterDomain": CUSTOM_CLUSTER_DOMAIN}},
        show_only=["charts/laminar/templates/configmap.yaml"],
        validate_objects=False,
    )

    env_vars = dict(line.split("=", 1) for line in docs[0]["data"]["laminar.env"].strip().splitlines())

    assert env_vars["laminar_cluster_domain"] == CUSTOM_CLUSTER_DOMAIN


@pytest.mark.parametrize("cluster_domain", ["", None], ids=["empty", "missing"])
def test_unset_cluster_domain_falls_back_to_cluster_local(cluster_domain):
    # A null value drops the key, as `helm upgrade --reuse-values` does for a release that predates it.
    rendered = rendered_text_by_object(scenario_values("unified", global_overrides={"clusterDomain": cluster_domain}))

    assert [name for name, text in rendered.items() if re.search(r'\.svc\.[.:"]|%!s', text)] == []
    assert "svc.cluster.local" in rendered["Secret/astronomer-bootstrap"]


@pytest.mark.parametrize(
    "cluster_domain", ["cluster.local.", ".cluster.local", "cluster..local", "cluster local", "-cluster.local"]
)
def test_malformed_cluster_domain_is_rejected(cluster_domain):
    with pytest.raises(Exception) as err:
        render_chart(values={"global": {"clusterDomain": cluster_domain}})

    assert "global.clusterDomain must be a DNS domain" in err.value.stderr.decode()


@pytest.mark.parametrize("cluster_domain", ["k8s", "corp.example-1.net", "Cluster.Local"])
def test_valid_cluster_domain_is_accepted(cluster_domain):
    docs = render_chart(
        values={"global": {"clusterDomain": cluster_domain}},
        show_only=["charts/astronomer/templates/houston/houston-configmap.yaml"],
    )

    assert yaml.safe_load(docs[0]["data"]["production.yaml"])["helm"]["clusterDomain"] == cluster_domain
