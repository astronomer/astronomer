import pytest

from tests.utils.chart import render_chart

HOUSTON_INGRESS = "charts/astronomer/templates/houston/ingress.yaml"
HOUSTON_VS = "charts/astronomer/templates/houston/houston-virtualservice.yaml"
HOUSTON_SERVICE = "charts/astronomer/templates/houston/api/houston-service.yaml"
AUTH_PROXY_SERVICE = "charts/astronomer/templates/houston/auth-proxy/auth-proxy-service.yaml"

HOUSTON = ("release-name-houston", "houston-http", 8871)
AUTH_PROXY = ("release-name-houston-auth-proxy", "http", 8872)
CP_HA = {"enabled": True, "globalBaseDomain": "global.example.com"}
# CP-HA with the auth proxy on needs a session key every control plane shares.
SHARED_SESSION_KEY = {"authProxy": {"sessionSecretKeySecretName": "shared-session-key"}}
ISTIO_GATEWAY = {"istio": {"gateway": {"enabled": True, "name": "istio-system/gw"}}, "authSidecar": {"enabled": True}}
INGRESS_MODES = {
    "nginx": {},
    "auth-sidecar": {"authSidecar": {"enabled": True}},
    "istio": ISTIO_GATEWAY,
}


def ingress_routes(doc):
    return {
        (rule["host"], path["backend"]["service"]["name"], path["backend"]["service"]["port"]["name"])
        for rule in doc["spec"]["rules"]
        for path in rule.get("http", {}).get("paths", [])
    }


def virtualservice_destinations(doc):
    return [destination["destination"] for route in doc["spec"]["http"] for destination in route.get("route", [])]


@pytest.mark.parametrize("auth_proxy", [False, True], ids=["houston", "auth-proxy"])
@pytest.mark.parametrize("cp_ha", [False, True], ids=["single-host", "cp-ha"])
@pytest.mark.parametrize("ingress_mode", ["nginx", "auth-sidecar"])
def test_houston_ingress_sends_every_host_to_the_auth_proxy_only_when_it_is_on(auth_proxy, cp_ha, ingress_mode):
    global_values = {
        "authProxy": {"enabled": auth_proxy},
        "plane": {"mode": "control" if cp_ha else "unified"},
        "controlPlaneHA": CP_HA if cp_ha else {},
        **INGRESS_MODES[ingress_mode],
    }
    docs = render_chart(values={"global": global_values, "astronomer": SHARED_SESSION_KEY}, show_only=[HOUSTON_INGRESS])

    name, port_name, _ = AUTH_PROXY if auth_proxy else HOUSTON
    hosts = ["houston.example.com", "houston.global.example.com"] if cp_ha else ["houston.example.com"]
    assert len(docs) == 1
    assert ingress_routes(docs[0]) == {(host, name, port_name) for host in hosts}


@pytest.mark.parametrize("auth_proxy", [False, True], ids=["houston", "auth-proxy"])
@pytest.mark.parametrize("cluster_domain", [None, "cluster.example.net"], ids=["default-domain", "custom-domain"])
def test_houston_virtualservice_sends_every_route_to_the_auth_proxy_only_when_it_is_on(auth_proxy, cluster_domain):
    global_values = {
        "authProxy": {"enabled": auth_proxy},
        "plane": {"mode": "control"},
        "controlPlaneHA": CP_HA,
        **ISTIO_GATEWAY,
    }
    if cluster_domain:
        global_values["clusterDomain"] = cluster_domain
    docs = render_chart(values={"global": global_values, "astronomer": SHARED_SESSION_KEY}, show_only=[HOUSTON_VS])

    name, _, port = AUTH_PROXY if auth_proxy else HOUSTON
    expected = {"host": f"{name}.default.svc.{cluster_domain or 'cluster.local'}", "port": {"number": port}}
    assert len(docs) == 1
    assert docs[0]["spec"]["hosts"] == ["houston.example.com", "houston.global.example.com"]
    assert virtualservice_destinations(docs[0]) == [expected, expected]


@pytest.mark.parametrize("ingress_mode", list(INGRESS_MODES))
def test_houston_public_routes_resolve_to_a_rendered_auth_proxy_port(ingress_mode):
    docs = render_chart(
        values={"global": {"authProxy": {"enabled": True}, **INGRESS_MODES[ingress_mode]}},
        show_only=[HOUSTON_VS if ingress_mode == "istio" else HOUSTON_INGRESS, HOUSTON_SERVICE, AUTH_PROXY_SERVICE],
    )

    services = {doc["metadata"]["name"]: doc["spec"]["ports"] for doc in docs if doc["kind"] == "Service"}
    for route in (doc for doc in docs if doc["kind"] != "Service"):
        if route["kind"] == "Ingress":
            targets = {(name, "name", port_name) for _, name, port_name in ingress_routes(route)}
        else:
            targets = {
                (destination["host"].split(".")[0], "port", destination["port"]["number"])
                for destination in virtualservice_destinations(route)
            }
        assert targets
        for name, port_field, port in targets:
            assert name == AUTH_PROXY[0]
            assert port in [service_port[port_field] for service_port in services[name]]


@pytest.mark.parametrize("plane_mode", ["unified", "control"])
@pytest.mark.parametrize("ingress_mode", list(INGRESS_MODES))
def test_no_public_route_reaches_houston_directly_with_the_auth_proxy_on(plane_mode, ingress_mode):
    docs = render_chart(
        values={
            "global": {
                "authProxy": {"enabled": True},
                "plane": {"mode": plane_mode},
                "controlPlaneHA": CP_HA if plane_mode == "control" else {},
                **INGRESS_MODES[ingress_mode],
            },
            "astronomer": SHARED_SESSION_KEY,
        }
    )

    houston_hosts = {f"{HOUSTON[0]}.default.svc.cluster.local", f"{HOUSTON[0]}.default", HOUSTON[0]}
    routes = [doc for doc in docs if doc["kind"] in ("Ingress", "VirtualService")]
    assert routes
    assert [
        doc["metadata"]["name"]
        for doc in routes
        if (doc["kind"] == "Ingress" and any(name == HOUSTON[0] for _, name, _ in ingress_routes(doc)))
        or (doc["kind"] == "VirtualService" and any(d["host"] in houston_hosts for d in virtualservice_destinations(doc)))
    ] == []
