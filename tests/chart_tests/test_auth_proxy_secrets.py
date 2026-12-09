import base64
from subprocess import CalledProcessError

import pytest

from tests.chart_tests.test_secrets_from_files import ALL_CRONJOBS
from tests.utils import get_all_features
from tests.utils.chart import render_chart

AUTH_PROXY = "release-name-houston-auth-proxy"
HOUSTON = "release-name-houston"
PROOF = f"{AUTH_PROXY}-proof"
SESSION_KEY = f"{AUTH_PROXY}-session-key"
SESSION_KEY_ENV = "AUTH_PROXY_SESSION_SECRET_KEY"
PROOF_TEMPLATE = "charts/astronomer/templates/houston/auth-proxy/auth-proxy-proof-secret.yaml"
SESSION_KEY_TEMPLATE = "charts/astronomer/templates/houston/auth-proxy/auth-proxy-session-key-secret.yaml"
DEPLOYMENTS = [
    "charts/astronomer/templates/houston/auth-proxy/auth-proxy-deployment.yaml",
    "charts/astronomer/templates/houston/api/houston-deployment.yaml",
]
CP_HA = {
    "plane": {"mode": "control"},
    "controlPlaneHA": {"enabled": True, "globalBaseDomain": "astro.example.com", "cpId": "00000000-0000-0000-0000-000000000001"},
}


def pod_specs(docs):
    for doc in docs:
        if doc["kind"] in ("Deployment", "StatefulSet", "Job", "DaemonSet"):
            yield doc["metadata"]["name"], doc["spec"]["template"]["spec"]
        elif doc["kind"] == "CronJob":
            yield doc["metadata"]["name"], doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]


def containers(spec):
    return spec["containers"] + (spec.get("initContainers") or [])


def secret_reads(spec, names):
    """Every (Secret, key, how) a pod can read from the named Secrets, through env or a volume."""
    reads = set()
    for container in containers(spec):
        for env in container.get("env") or []:
            ref = (env.get("valueFrom") or {}).get("secretKeyRef")
            if ref and ref["name"] in names:
                reads.add((ref["name"], ref["key"], f"env {env['name']}{' optional' if ref.get('optional') else ''}"))
    for volume in spec.get("volumes") or []:
        sources = [volume["secret"] | {"name": volume["secret"]["secretName"]}] if "secret" in volume else []
        sources += [s["secret"] for s in (volume.get("projected") or {}).get("sources") or [] if "secret" in s]
        for source in sources:
            if source["name"] not in names:
                continue
            for item in source.get("items") or [{"key": "*", "path": "*"}]:
                optional = " optional" if source.get("optional") else ""
                reads.add((source["name"], item["key"], f"file {item['path']}{optional}"))
    return reads


def env_names(spec, prefix):
    return {env["name"] for container in containers(spec) for env in container.get("env") or [] if env["name"].startswith(prefix)}


def full_chart(plane, auth_proxy, secrets_from_files):
    values = get_all_features()
    values["global"]["plane"] = {"mode": plane}
    values["global"]["authProxy"] = {"enabled": auth_proxy}
    values["global"]["secretsFromFiles"] = {"enabled": secrets_from_files}
    values["astronomer"] = {**values.get("astronomer", {}), **ALL_CRONJOBS, "houston": {**ALL_CRONJOBS["houston"]}}
    return render_chart(values=values)


EXPECTED_READS = {
    False: {
        AUTH_PROXY: {
            (PROOF, "token", "env AUTH_PROXY_TOKEN"),
            (SESSION_KEY, "key", f"env {SESSION_KEY_ENV}"),
        },
        HOUSTON: {
            (PROOF, "token", "env AUTH_PROXY_TOKEN"),
            (PROOF, "previousToken", "env AUTH_PROXY_PREVIOUS_TOKEN optional"),
        },
    },
    True: {
        AUTH_PROXY: {
            (PROOF, "token", "file AUTH_PROXY_TOKEN"),
            (SESSION_KEY, "key", f"file {SESSION_KEY_ENV}"),
        },
        HOUSTON: {
            (PROOF, "token", "file AUTH_PROXY_TOKEN"),
            (PROOF, "previousToken", "file AUTH_PROXY_PREVIOUS_TOKEN optional"),
        },
    },
}

EXPECTED_ENV = {
    False: {AUTH_PROXY: {"AUTH_PROXY_TOKEN", SESSION_KEY_ENV}, HOUSTON: {"AUTH_PROXY_TOKEN", "AUTH_PROXY_PREVIOUS_TOKEN"}},
    # The previous value has no <VAR>_FILE: the loader would refuse to start whenever that optional file is absent.
    True: {AUTH_PROXY: {"AUTH_PROXY_TOKEN_FILE", f"{SESSION_KEY_ENV}_FILE"}, HOUSTON: {"AUTH_PROXY_TOKEN_FILE"}},
}


@pytest.mark.parametrize("secrets_from_files", [False, True], ids=["env", "files"])
@pytest.mark.parametrize("plane", ["unified", "control"])
@pytest.mark.parametrize("auth_proxy", [True, False], ids=["on", "off"])
def test_each_secret_reaches_only_its_pods(auth_proxy, plane, secrets_from_files):
    """The session key reaches only the auth proxy, and the proof secret only it and the Houston API: not
    Houston's worker, hooks or cronjobs, which share Houston's env and secret volume helpers."""
    docs = full_chart(plane, auth_proxy, secrets_from_files)

    reads = {name: r for name, spec in pod_specs(docs) if (r := secret_reads(spec, {PROOF, SESSION_KEY}))}
    envs = {name: e for name, spec in pod_specs(docs) if (e := env_names(spec, "AUTH_PROXY_"))}
    assert reads == (EXPECTED_READS[secrets_from_files] if auth_proxy else {})
    assert envs == (EXPECTED_ENV[secrets_from_files] if auth_proxy else {})
    assert {d["metadata"]["name"] for d in docs if d["kind"] == "Secret"} >= ({PROOF, SESSION_KEY} if auth_proxy else set())


@pytest.mark.parametrize("session_key_name", [None, "my-session-key"], ids=["generated-key", "supplied-key"])
@pytest.mark.parametrize("proof_name", [None, "my-proof"], ids=["generated-proof", "supplied-proof"])
def test_each_secret_is_generated_only_when_not_supplied(session_key_name, proof_name):
    auth_proxy = {}
    if session_key_name:
        auth_proxy["sessionSecretKeySecretName"] = session_key_name
    if proof_name:
        auth_proxy["proofSecretName"] = proof_name
    docs = render_chart(
        values={"global": {"authProxy": {"enabled": True}}, "astronomer": {"authProxy": auth_proxy}},
        show_only=[PROOF_TEMPLATE, SESSION_KEY_TEMPLATE, *DEPLOYMENTS],
    )

    session_key = session_key_name or SESSION_KEY
    proof = proof_name or PROOF
    assert {d["metadata"]["name"] for d in docs if d["kind"] == "Secret"} == {
        name for name, supplied in ((SESSION_KEY, session_key_name), (PROOF, proof_name)) if not supplied
    }
    specs = dict(pod_specs(docs))
    assert {s for s, _k, _how in secret_reads(specs[AUTH_PROXY], {proof, session_key, PROOF, SESSION_KEY})} == {proof, session_key}
    assert {s for s, _k, _how in secret_reads(specs[HOUSTON], {proof, session_key, PROOF, SESSION_KEY})} == {proof}


def generated_secrets():
    docs = render_chart(values={"global": {"authProxy": {"enabled": True}}}, show_only=[PROOF_TEMPLATE, SESSION_KEY_TEMPLATE])
    return {d["metadata"]["name"]: d["data"] for d in docs}


def test_generated_values_are_random_256_bit_values_in_the_agreed_format():
    first, second = generated_secrets(), generated_secrets()

    assert set(first[SESSION_KEY]) == {"key"}
    assert set(first[PROOF]) == {"token"}
    for secret, key in ((SESSION_KEY, "key"), (PROOF, "token")):
        value = base64.b64decode(first[secret][key]).decode()
        assert len(base64.b64decode(value, validate=True)) == 32, f"{secret}/{key} is not base64 of 32 bytes"
        assert first[secret][key] != second[secret][key], f"{secret}/{key} is the same on every install"
    assert first[SESSION_KEY]["key"] != first[PROOF]["token"]


def render_error(values):
    with pytest.raises(CalledProcessError) as error:
        render_chart(values=values, show_only=[PROOF_TEMPLATE])
    return error.value.stderr.decode()


def test_control_plane_ha_refuses_a_generated_session_key():
    """Every control plane decrypts the same session rows, so a key generated per control plane can't work."""
    stderr = render_error({"global": {**CP_HA, "authProxy": {"enabled": True}}})

    assert "astronomer.authProxy.sessionSecretKeySecretName must name a Secret shared by every control plane" in stderr


@pytest.mark.parametrize(
    "global_values,session_key_name",
    [
        ({**CP_HA, "authProxy": {"enabled": True}}, "shared-session-key"),
        ({**CP_HA, "authProxy": {"enabled": False}}, None),
        ({"authProxy": {"enabled": True}}, None),
    ],
    ids=["ha-with-supplied-key", "ha-with-auth-proxy-off", "single-control-plane"],
)
def test_session_key_is_only_required_under_control_plane_ha_with_the_auth_proxy_on(global_values, session_key_name):
    values = {"global": global_values}
    if session_key_name:
        values["astronomer"] = {"authProxy": {"sessionSecretKeySecretName": session_key_name}}
    docs = render_chart(values=values, show_only=[PROOF_TEMPLATE, SESSION_KEY_TEMPLATE])

    auth_proxy_on = global_values["authProxy"]["enabled"]
    expected = {PROOF, SESSION_KEY} if auth_proxy_on and not session_key_name else {PROOF} if auth_proxy_on else set()
    assert {d["metadata"]["name"] for d in docs} == expected


@pytest.mark.parametrize("env_name", ["AUTH_PROXY_TOKEN", "AUTH_PROXY_PREVIOUS_TOKEN"])
@pytest.mark.parametrize("auth_proxy", [True, False], ids=["on", "off"])
def test_an_operator_secret_cannot_shadow_the_proof_files(env_name, auth_proxy):
    """Two projected sources with one path would stop the Houston API pod from starting."""
    values = {
        "global": {"authProxy": {"enabled": auth_proxy}, "secretsFromFiles": {"enabled": True}},
        "astronomer": {"houston": {"secret": [{"envName": env_name, "secretName": "operator-secret"}]}},
    }
    if not auth_proxy:
        assert render_chart(values=values, show_only=[DEPLOYMENTS[1]])
        return

    with pytest.raises(CalledProcessError) as error:
        render_chart(values=values, show_only=[DEPLOYMENTS[1]])
    assert f"astronomer.houston.secret[0].envName is {env_name}, a secret the chart already delivers" in error.value.stderr.decode()
