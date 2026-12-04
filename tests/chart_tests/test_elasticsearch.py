import json

import pytest
import yaml

from tests import git_root_dir, supported_k8s_versions
from tests.utils import (
    get_containers_by_name,
)
from tests.utils.chart import render_chart


@pytest.mark.parametrize(
    "kube_version",
    supported_k8s_versions,
)
class TestElasticSearch:
    def test_elasticsearch_defaults(self, kube_version):
        """Test ElasticSearch default behaviors."""
        docs = render_chart(
            kube_version=kube_version,
            show_only=[
                "charts/elasticsearch/templates/curator/es-curator-cronjob.yaml",
                "charts/elasticsearch/templates/client/es-client-deployment.yaml",
                "charts/elasticsearch/templates/data/es-data-statefulset.yaml",
                "charts/elasticsearch/templates/master/es-master-statefulset.yaml",
                "charts/elasticsearch/templates/nginx/nginx-es-deployment.yaml",
            ],
        )

        vm_max_map_count = "vm.max_map_count=262144"
        assert len(docs) == 5

        curator_doc, client_doc, data_doc, master_doc, nginx_doc = docs

        # elasticsearch curator
        assert curator_doc["kind"] == "CronJob"
        assert curator_doc["metadata"]["name"] == "release-name-elasticsearch-curator"
        assert curator_doc["spec"]["schedule"] == "0 1 * * *"

        curator_pod = curator_doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        assert not curator_pod.get("nodeSelector")
        assert not curator_pod.get("affinity")
        assert not curator_pod.get("tolerations")

        curator_containers = get_containers_by_name(curator_doc, include_init_containers=True)
        assert len(curator_containers) == 1

        curator_container = curator_containers["curator"]
        assert curator_container.get("volumeMounts") == [{"name": "config-volume", "mountPath": "/etc/config"}]
        assert curator_container["command"] == ["/bin/sh", "-c"]
        assert curator_container["args"] == [
            "sleep 5; /usr/bin/curator --config /etc/config/config.yml /etc/config/action_file.yml; exit_code=$?; wget --timeout=5 -O- --post-data='not=used' http://127.0.0.1:15020/quitquitquit; exit $exit_code;"
        ]
        assert curator_container["securityContext"] == {
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
            "readOnlyRootFilesystem": True,
            "runAsNonRoot": True,
            "runAsUser": 1000,
        }
        assert curator_container["resources"] == {
            "limits": {"cpu": "200m", "memory": "256Mi"},
            "requests": {"cpu": "100m", "memory": "128Mi"},
        }

        # elasticsearch master
        assert master_doc["kind"] == "StatefulSet"
        es_master_containers = get_containers_by_name(master_doc, include_init_containers=True)
        assert len(es_master_containers) == 3
        assert vm_max_map_count in es_master_containers["sysctl"]["command"]
        assert "persistentVolumeClaimRetentionPolicy" not in master_doc["spec"]
        assert es_master_containers["es-master"]["volumeMounts"] == [
            {"name": "tmp", "mountPath": "/tmp"},
            {"name": "es-config-dir", "mountPath": "/usr/share/elasticsearch/config"},
            {"name": "tmp", "subPath": "logs", "mountPath": "/usr/share/elasticsearch/logs"},
            {"name": "data", "mountPath": "/usr/share/elasticsearch/data"},
            {"name": "config", "subPath": "elasticsearch.yml", "mountPath": "/usr/share/elasticsearch/config/elasticsearch.yml"},
        ]
        # elasticsearch data
        assert data_doc["kind"] == "StatefulSet"
        es_data_containers = get_containers_by_name(data_doc, include_init_containers=True)
        assert len(es_data_containers) == 3
        assert vm_max_map_count in es_data_containers["sysctl"]["command"]
        assert "persistentVolumeClaimRetentionPolicy" not in data_doc["spec"]
        assert es_data_containers["es-data"]["volumeMounts"] == [
            {"name": "tmp", "mountPath": "/tmp"},
            {"name": "es-config-dir", "mountPath": "/usr/share/elasticsearch/config"},
            {"name": "tmp", "subPath": "logs", "mountPath": "/usr/share/elasticsearch/logs"},
            {"name": "data", "mountPath": "/usr/share/elasticsearch/data"},
            {"name": "config", "subPath": "elasticsearch.yml", "mountPath": "/usr/share/elasticsearch/config/elasticsearch.yml"},
        ]

        # elasticsearch client
        assert client_doc["kind"] == "Deployment"
        es_client_containers = get_containers_by_name(client_doc, include_init_containers=True)
        assert len(es_client_containers) == 3
        assert vm_max_map_count in es_client_containers["sysctl"]["command"]
        assert es_client_containers["es-client"]["volumeMounts"] == [
            {"mountPath": "/tmp", "name": "tmp"},
            {"mountPath": "/usr/share/elasticsearch/config", "name": "es-config-dir"},
            {"mountPath": "/usr/share/elasticsearch/data", "name": "es-data"},
            {"mountPath": "/usr/share/elasticsearch/logs", "name": "es-client-logs"},
            {"mountPath": "/usr/share/elasticsearch/config/elasticsearch.yml", "name": "config", "subPath": "elasticsearch.yml"},
        ]

        assert es_client_containers["es-config-dir-copier"]["volumeMounts"] == [
            {"name": "es-config-dir", "mountPath": "/usr/share/elasticsearch/config_copy"},
        ]

        assert es_client_containers["es-config-dir-copier"]["image"] == es_client_containers["es-client"]["image"]
        assert es_client_containers["es-client"]["image"].startswith("quay.io/astronomer/ap-elasticsearch:")

        # elasticsearch nginx
        assert nginx_doc["kind"] == "Deployment"
        esn_containers = get_containers_by_name(nginx_doc, include_init_containers=True)
        assert len(esn_containers) == 1
        assert esn_containers["nginx"]["volumeMounts"] == [
            {"name": "tmp", "mountPath": "/tmp"},
            {"name": "var-cache-nginx", "mountPath": "/var/cache/nginx"},
            {"name": "nginx-config-volume", "mountPath": "/etc/nginx"},
            {"name": "var-lib", "mountPath": "/var/lib/nginx/tmp"},
        ]

    def test_elasticsearch_with_sysctl_disabled(self, kube_version):
        """Test ElasticSearch master, data and client with sysctl
        config/values.yaml."""
        docs = render_chart(
            kube_version=kube_version,
            values={"elasticsearch": {"sysctlInitContainer": {"enabled": False}}},
            show_only=[
                "charts/elasticsearch/templates/master/es-master-statefulset.yaml",
                "charts/elasticsearch/templates/data/es-data-statefulset.yaml",
                "charts/elasticsearch/templates/client/es-client-deployment.yaml",
            ],
        )

        assert len(docs) == 3
        for doc in docs:
            assert all("sysctl" not in x["name"] for x in doc["spec"]["template"]["spec"].get("initContainers") or [])

    def test_elasticsearch_fsgroup_defaults(self, kube_version):
        """Test ElasticSearch master, data and client with fsGroup default
        values."""
        docs = render_chart(
            kube_version=kube_version,
            values={},
            show_only=[
                "charts/elasticsearch/templates/master/es-master-statefulset.yaml",
                "charts/elasticsearch/templates/data/es-data-statefulset.yaml",
                "charts/elasticsearch/templates/client/es-client-deployment.yaml",
            ],
        )
        assert len(docs) == 3
        for doc in docs:
            assert doc["spec"]["template"]["spec"]["securityContext"] == {
                "fsGroup": 1000,
                "seccompProfile": {"type": "RuntimeDefault"},
            }

    def test_elasticsearch_securitycontext_defaults(self, kube_version):
        """Test ElasticSearch master, data with securityContext default
        values."""
        docs = render_chart(
            kube_version=kube_version,
            values={},
            show_only=[
                "charts/elasticsearch/templates/master/es-master-statefulset.yaml",
                "charts/elasticsearch/templates/data/es-data-statefulset.yaml",
            ],
        )
        assert len(docs) == 2
        for doc in docs:
            pod_data = doc["spec"]["template"]["spec"]["containers"][0]
            assert pod_data["securityContext"]["capabilities"]["drop"] == ["ALL"]
            assert pod_data["securityContext"]["runAsNonRoot"] is True
            assert pod_data["securityContext"]["runAsUser"] == 1000

    def test_elasticsearch_master_securitycontext_overrides(self, kube_version):
        """Test ElasticSearch client with securityContext custom values."""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "elasticsearch": {
                    "master": {
                        "securityContext": {
                            "snoopy": "dog",
                            "woodstock": "bird",
                        },
                    },
                    "securityContext": {
                        "denver": "colorado",
                        "detroit": "michigan",
                    },
                }
            },
            show_only=[
                "charts/elasticsearch/templates/master/es-master-statefulset.yaml",
            ],
        )
        assert len(docs) == 1
        doc = docs[0]
        pod_data = doc["spec"]["template"]["spec"]["containers"][0]
        assert pod_data["securityContext"] == {
            "readOnlyRootFilesystem": True,
            "snoopy": "dog",
            "woodstock": "bird",
        }

    def test_elasticsearch_data_securitycontext_overrides(self, kube_version):
        """Test ElasticSearch client with securityContext custom values."""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "elasticsearch": {
                    "data": {
                        "securityContext": {
                            "snoopy": "dog",
                            "woodstock": "bird",
                        },
                    },
                    "securityContext": {
                        "denver": "colorado",
                        "detroit": "michigan",
                    },
                }
            },
            show_only=[
                "charts/elasticsearch/templates/data/es-data-statefulset.yaml",
            ],
        )
        assert len(docs) == 1
        doc = docs[0]
        pod_data = doc["spec"]["template"]["spec"]["containers"][0]
        assert pod_data["securityContext"] == {"readOnlyRootFilesystem": True, "snoopy": "dog", "woodstock": "bird"}

    def test_elasticsearch_client_securitycontext_overrides(self, kube_version):
        """Test ElasticSearch client with securityContext custom values."""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "elasticsearch": {
                    "client": {
                        "securityContext": {
                            "snoopy": "dog",
                            "woodstock": "bird",
                        },
                    },
                    "securityContext": {
                        "denver": "colorado",
                        "detroit": "michigan",
                    },
                }
            },
            show_only=[
                "charts/elasticsearch/templates/client/es-client-deployment.yaml",
            ],
        )
        assert len(docs) == 1
        doc = docs[0]
        pod_data = doc["spec"]["template"]["spec"]["containers"][0]
        assert pod_data["securityContext"] == {"readOnlyRootFilesystem": True, "snoopy": "dog", "woodstock": "bird"}

    def test_elasticsearch_securitycontext_overrides(self, kube_version):
        """Test ElasticSearch master, data with securityContext custom
        values."""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "elasticsearch": {
                    "securityContext": {
                        "denver": "colorado",
                        "detroit": "michigan",
                        "allowPrivilegeEscalation": False,
                    }
                }
            },
            show_only=[
                "charts/elasticsearch/templates/master/es-master-statefulset.yaml",
                "charts/elasticsearch/templates/data/es-data-statefulset.yaml",
            ],
        )
        assert len(docs) == 2
        for doc in docs:
            container_data = doc["spec"]["template"]["spec"]["containers"][0]
            # Assert that container_data["securityContext"] contains at least the listed dict items
            assert (
                container_data["securityContext"].items()
                >= {
                    "readOnlyRootFilesystem": True,
                    "capabilities": {"drop": ["ALL"]},
                    "denver": "colorado",
                    "detroit": "michigan",
                    "runAsNonRoot": True,
                    "runAsUser": 1000,
                    "allowPrivilegeEscalation": False,
                }.items()
            )

    def test_nginx_es_client_network_selector_defaults(self, kube_version):
        """Test Nginx ES Service with NetworkPolicy defaults."""
        docs = render_chart(
            kube_version=kube_version,
            values={},
            show_only=[
                "charts/elasticsearch/templates/nginx/nginx-es-networkpolicy.yaml",
            ],
        )

        assert len(docs) == 1
        doc = docs[0]
        assert "NetworkPolicy" == doc["kind"]
        assert [
            {
                "namespaceSelector": {},
                "podSelector": {"matchLabels": {"tier": "airflow", "component": "webserver"}},
            },
            {
                "namespaceSelector": {},
                "podSelector": {"matchLabels": {"tier": "airflow", "component": "api-server"}},
            },
        ] == doc["spec"]["ingress"][0]["from"]

    def test_nginx_es_client_network_selector_with_logging_sidecar_enabled(self, kube_version):
        """Test Nginx ES Service with NetworkPolicies."""
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"logging": {"loggingSidecar": {"enabled": True}}}},
            show_only=[
                "charts/elasticsearch/templates/nginx/nginx-es-networkpolicy.yaml",
            ],
        )

        assert len(docs) == 1
        doc = docs[0]
        assert "NetworkPolicy" == doc["kind"]
        assert [
            {"namespaceSelector": {}, "podSelector": {"matchLabels": {"tier": "airflow", "component": "webserver"}}},
            {"namespaceSelector": {}, "podSelector": {"matchLabels": {"tier": "airflow", "component": "api-server"}}},
            {
                "namespaceSelector": {},
                "podSelector": {
                    "matchExpressions": [
                        {
                            "key": "component",
                            "operator": "In",
                            "values": [
                                "dag-server",
                                "metacleanup",
                                "airflow-downgrade",
                                "git-sync-relay",
                                "dag-processor",
                                "triggerer",
                                "worker",
                                "scheduler",
                            ],
                        }
                    ],
                    "matchLabels": {"tier": "airflow"},
                },
            },
            {
                "namespaceSelector": {},
                "podSelector": {
                    "matchExpressions": [
                        {
                            "key": "component",
                            "operator": "In",
                            "values": ["db-migration-job", "dag-reserialize-job"],
                        }
                    ],
                    "matchLabels": {"app": "airflow"},
                },
            },
        ] == doc["spec"]["ingress"][0]["from"]

    def test_nginx_es_client_network_selector_admits_operator_job_pods(self, kube_version):
        """The airflow-operator's DB migration and DAG re-serialize job pods can reach Elasticsearch.

        The operator labels those pods `app: airflow` and `component: <job>`. Unlike the
        Helm-mode and operator component pods they carry no `tier: airflow` label, so the
        `tier`-based selector never matches them and their sidecar cannot ship logs.
        """
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"logging": {"loggingSidecar": {"enabled": True}}}},
            show_only=[
                "charts/elasticsearch/templates/nginx/nginx-es-networkpolicy.yaml",
            ],
        )

        peers = docs[0]["spec"]["ingress"][0]["from"]
        job_peers = [peer for peer in peers if "db-migration-job" in str(peer["podSelector"].get("matchExpressions", ""))]
        assert len(job_peers) == 1
        selector = job_peers[0]["podSelector"]
        # Matched on the labels the pods really carry, so no `tier` requirement.
        assert selector["matchLabels"] == {"app": "airflow"}
        assert "tier" not in selector["matchLabels"]
        assert selector["matchExpressions"][0]["values"] == ["db-migration-job", "dag-reserialize-job"]
        # Narrow: only these two components, not every `app: airflow` pod.
        assert selector["matchExpressions"][0]["key"] == "component"

    def test_nginx_es_client_network_selector_has_no_job_pods_without_logging_sidecar(self, kube_version):
        """Without the sidecar nothing ships from the jobs, so the policy does not open for them."""
        docs = render_chart(
            kube_version=kube_version,
            values={},
            show_only=[
                "charts/elasticsearch/templates/nginx/nginx-es-networkpolicy.yaml",
            ],
        )

        assert "db-migration-job" not in str(docs[0]["spec"]["ingress"])

    def test_elastic_nginx_config_pattern_defaults(self, kube_version):
        """Test External Elasticsearch Service Index Pattern Search defaults."""
        docs = render_chart(
            kube_version=kube_version,
            values={},
            show_only=[
                "charts/elasticsearch/templates/nginx/nginx-es-configmap.yaml",
            ],
        )

        assert len(docs) == 1
        doc = docs[0]
        assert doc["kind"] == "ConfigMap"

        nginx_config = " ".join(doc["data"]["nginx.conf"].split())
        assert all(
            x in nginx_config
            for x in [
                "location ~* /_bulk$ { proxy_pass http://elasticsearch/fluentd.$es_scope.*/_bulk$is_args$args; proxy_read_timeout 300s; proxy_send_timeout 300s; }",
                "location ~* /_count$ { proxy_pass http://elasticsearch/fluentd.$es_scope.*/_count$is_args$args; proxy_read_timeout 300s; proxy_send_timeout 300s; }",
                "location ~* /_search$ { proxy_pass http://elasticsearch/fluentd.$es_scope.*/_search$is_args$args; proxy_read_timeout 300s; proxy_send_timeout 300s; }",
                "location = /_cluster/health { proxy_pass http://elasticsearch; }",
                "location = /_cluster/state/version { proxy_pass http://elasticsearch; }",
                "location ~ ^/ { deny all; } } }",
            ]
        )

    @pytest.mark.parametrize(
        "plane_mode,expected_url",
        [
            ("unified", "http://release-name-houston.default:8871/v2/elasticsearch"),
            ("data", "https://houston.example.com/v2/elasticsearch"),
        ],
    )
    def test_elastic_nginx_scope_comes_from_houston_not_the_url(self, kube_version, plane_mode, expected_url):
        """The proxy authorizes with /v2/elasticsearch and builds the index from Houston's answer.

        nginx rewrite directives run before auth_request, so the scope Houston returns is used in proxy_pass, which
        is evaluated afterwards. The index must never come from the client's URL or from $remote_user.
        """
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"baseDomain": "example.com", "plane": {"mode": plane_mode}}},
            show_only=["charts/elasticsearch/templates/nginx/nginx-es-configmap.yaml"],
        )
        nginx_config = " ".join(docs[0]["data"]["nginx.conf"].split())
        assert "auth_request_set $es_scope $upstream_http_x_elasticsearch_index_scope;" in nginx_config
        assert "location = /auth { internal;" in nginx_config
        assert f"proxy_pass {expected_url};" in nginx_config
        assert "rewrite /" not in nginx_config, "an index built by a rewrite directive cannot use the scope Houston returns"
        assert "proxy_set_header X-ES-Original-URI $scheme://$host$request_uri;" in nginx_config, (
            "the control plane's ingress overwrites X-Original-URI, so Houston needs its own header for the real URL, host included"
        )
        assert "proxy_set_header X-Original-URI" not in nginx_config, "nothing reads it: the ingress controller overwrites it"
        assert "$remote_user." not in nginx_config, "the index must not be built from the caller-supplied user name"

    def test_elastic_nginx_auth_cache_is_keyed_on_the_path_and_the_whole_credential(self, kube_version):
        """Houston's answer depends on the path and on who is asking, so the cache key must carry both.

        * Path: if the key were Authorization alone, a read-only credential that had searched once would inherit
          the cached 'allowed' for a later _bulk. Verified against a real nginx: with that key _bulk returned 200
          for a read-only caller, with the path in the key it returns 403.
        * Cookie: Houston also identifies a caller by session cookie, which sends no Authorization header. Without the
          cookie in the key, one session's cached 'allowed' (and its deployment scope) was served to every other
          cookie-only or anonymous request for the same URI. Verified against a real nginx: after an allowed session,
          an anonymous request and a session that was not allowed both got 200.
        """
        docs = render_chart(
            kube_version=kube_version,
            values={},
            show_only=["charts/elasticsearch/templates/nginx/nginx-es-configmap.yaml"],
        )
        nginx_config = " ".join(docs[0]["data"]["nginx.conf"].split())
        assert 'proxy_cache_key "$http_authorization|$http_cookie|$host|$request_uri";' in nginx_config
        assert 'proxy_cache_key "$http_authorization";' not in nginx_config
        assert 'proxy_cache_key "$http_authorization|$request_uri";' not in nginx_config
        assert 'proxy_cache_key "$http_authorization|$http_cookie|$request_uri";' not in nginx_config, (
            "the host must be in the key: Houston treats the same credential differently on the public host"
        )

    def test_elastic_nginx_auth_cache_skips_requests_with_no_credential(self, kube_version):
        """A request with neither an Authorization header nor a cookie is never stored in or served from the auth cache."""
        docs = render_chart(
            kube_version=kube_version,
            values={},
            show_only=["charts/elasticsearch/templates/nginx/nginx-es-configmap.yaml"],
        )
        nginx_config = " ".join(docs[0]["data"]["nginx.conf"].split())
        assert 'map "$http_authorization$http_cookie" $es_auth_uncacheable { default 0; "" 1; }' in nginx_config
        assert "proxy_cache_bypass $es_auth_uncacheable;" in nginx_config
        assert "proxy_no_cache $es_auth_uncacheable;" in nginx_config

    def test_elastic_nginx_upstream_timeouts_match_the_public_routes(self, kube_version):
        """The public Ingress and VirtualService allow 300s, so the proxy behind them must not cut a slow search at
        nginx's 60s default."""
        docs = render_chart(
            kube_version=kube_version,
            values={},
            show_only=["charts/elasticsearch/templates/nginx/nginx-es-configmap.yaml"],
        )
        nginx_config = " ".join(docs[0]["data"]["nginx.conf"].split())
        assert nginx_config.count("proxy_read_timeout 300s; proxy_send_timeout 300s;") == 3

    def test_elasticsearch_ingress_relies_on_the_proxy_for_authentication(self, kube_version):
        """The Ingress points at the nginx proxy, which authenticates every request itself, so it adds no auth-url of
        its own (that would make a second authorization call for every request)."""
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"plane": {"mode": "data"}}},
            show_only=["charts/elasticsearch/templates/es-ingress.yaml"],
        )
        assert len(docs) == 1
        assert not any(key.endswith("/auth-url") for key in docs[0]["metadata"]["annotations"])
        backend = docs[0]["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]["name"]
        assert backend == "release-name-elasticsearch-nginx"

    def test_elastic_nginx_config_custom_max_body_size(self, kube_version):
        """Test that custom max body size is properly set."""
        docs = render_chart(
            kube_version=kube_version,
            values={"elasticsearch": {"nginx": {"maxBodySize": "123456789M"}}},
            show_only=[
                "charts/elasticsearch/templates/nginx/nginx-es-configmap.yaml",
            ],
        )

        assert len(docs) == 1
        doc = docs[0]
        nginx_config = " ".join(doc["data"]["nginx.conf"].split())
        assert "client_max_body_size 123456789M" in nginx_config

    def test_elastic_nginx_config_pattern_defaults_and_index_prefix_overrides(self, kube_version):
        """Test External Elasticsearch Service Index Pattern Search with index prefix overrides."""
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"logging": {"indexNamePrefix": "astronomer"}}},
            show_only=[
                "charts/elasticsearch/templates/nginx/nginx-es-configmap.yaml",
            ],
        )

        assert len(docs) == 1
        doc = docs[0]
        assert doc["kind"] == "ConfigMap"

        nginx_config = " ".join(doc["data"]["nginx.conf"].split())
        assert all(
            x in nginx_config
            for x in [
                "location ~* /_bulk$ { proxy_pass http://elasticsearch/astronomer.$es_scope.*/_bulk$is_args$args; proxy_read_timeout 300s; proxy_send_timeout 300s; }",
                "location ~* /_count$ { proxy_pass http://elasticsearch/astronomer.$es_scope.*/_count$is_args$args; proxy_read_timeout 300s; proxy_send_timeout 300s; }",
                "location ~* /_search$ { proxy_pass http://elasticsearch/astronomer.$es_scope.*/_search$is_args$args; proxy_read_timeout 300s; proxy_send_timeout 300s; }",
                "location = /_cluster/health { proxy_pass http://elasticsearch; }",
                "location = /_cluster/state/version { proxy_pass http://elasticsearch; }",
                "location ~ ^/ { deny all; } } }",
            ]
        )

    def test_elasticsearch_nginx_config_pattern_with_sidecar_logging_enabled(self, kube_version):
        """Test Nginx ES Service Index Pattern Search with sidecar logging."""
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"logging": {"loggingSidecar": {"enabled": True}}}},
            show_only=[
                "charts/elasticsearch/templates/nginx/nginx-es-configmap.yaml",
            ],
        )

        assert len(docs) == 1
        doc = docs[0]
        assert doc["kind"] == "ConfigMap"

        nginx_config = " ".join(doc["data"]["nginx.conf"].split())
        assert all(
            x in nginx_config
            for x in [
                "location ~* /_bulk$ { proxy_pass http://elasticsearch/vector.$es_scope.*/_bulk$is_args$args; proxy_read_timeout 300s; proxy_send_timeout 300s; }",
                "location ~* /_count$ { proxy_pass http://elasticsearch/vector.$es_scope.*/_count$is_args$args; proxy_read_timeout 300s; proxy_send_timeout 300s; }",
                "location ~* /_search$ { proxy_pass http://elasticsearch/vector.$es_scope.*/_search$is_args$args; proxy_read_timeout 300s; proxy_send_timeout 300s; }",
                "location = /_cluster/health { proxy_pass http://elasticsearch; }",
                "location = /_cluster/state/version { proxy_pass http://elasticsearch; }",
                "location ~ ^/ { deny all; } } }",
            ]
        )

    def test_elasticsearch_nginx_config_pattern_with_sidecar_logging_enabled_and_index_prefix_overrides(self, kube_version):
        """Test Nginx ES Service Index Pattern Search with sidecar logging."""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "global": {
                    "logging": {"loggingSidecar": {"enabled": True}, "indexNamePrefix": "astronomer"},
                }
            },
            show_only=[
                "charts/elasticsearch/templates/nginx/nginx-es-configmap.yaml",
            ],
        )

        assert len(docs) == 1
        doc = docs[0]
        assert doc["kind"] == "ConfigMap"

        nginx_config = " ".join(doc["data"]["nginx.conf"].split())
        assert all(
            x in nginx_config
            for x in [
                "location ~* /_bulk$ { proxy_pass http://elasticsearch/astronomer.$es_scope.*/_bulk$is_args$args; proxy_read_timeout 300s; proxy_send_timeout 300s; }",
                "location ~* /_count$ { proxy_pass http://elasticsearch/astronomer.$es_scope.*/_count$is_args$args; proxy_read_timeout 300s; proxy_send_timeout 300s; }",
                "location ~* /_search$ { proxy_pass http://elasticsearch/astronomer.$es_scope.*/_search$is_args$args; proxy_read_timeout 300s; proxy_send_timeout 300s; }",
                "location = /_cluster/health { proxy_pass http://elasticsearch; }",
                "location = /_cluster/state/version { proxy_pass http://elasticsearch; }",
                "location ~ ^/ { deny all; } } }",
            ]
        )

    def test_elasticsearch_exporter_securitycontext_defaults(self, kube_version):
        """Test ElasticSearch Exporter with securityContext default values."""
        docs = render_chart(
            kube_version=kube_version,
            values={},
            show_only=["charts/elasticsearch/templates/exporter/es-exporter-deployment.yaml"],
        )
        assert len(docs) == 1
        doc = docs[0]
        pod_data = doc["spec"]["template"]["spec"]

        assert pod_data["securityContext"] == {"seccompProfile": {"type": "RuntimeDefault"}}

        assert pod_data["containers"][0]["securityContext"] == {
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
            "readOnlyRootFilesystem": True,
            "runAsNonRoot": True,
            "runAsUser": 65534,
        }

    def test_elasticsearch_exporter_securitycontext_overrides(self, kube_version):
        """Test ElasticSearch Exporter with securityContext default values."""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "elasticsearch": {
                    "exporter": {
                        "podSecurityContext": {
                            "denver": "colorado",
                            "detroit": "michigan",
                        },
                        "securityContext": {
                            "snoopy": "dog",
                            "woodstock": "bird",
                        },
                    }
                }
            },
            show_only=["charts/elasticsearch/templates/exporter/es-exporter-deployment.yaml"],
        )
        assert len(docs) == 1
        doc = docs[0]
        pod_data = doc["spec"]["template"]["spec"]
        assert pod_data["securityContext"] == {
            "denver": "colorado",
            "detroit": "michigan",
            "seccompProfile": {"type": "RuntimeDefault"},
        }
        assert pod_data["containers"][0]["securityContext"] == {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "runAsNonRoot": True,
            "runAsUser": 65534,
            "capabilities": {"drop": ["ALL"]},
            "snoopy": "dog",
            "woodstock": "bird",
        }

    def test_elasticsearch_role_defaults(self, kube_version):
        """Test ElasticSearch master, data and client with default roles"""
        docs = render_chart(
            kube_version=kube_version,
            values={},
            show_only=[
                "charts/elasticsearch/templates/master/es-master-statefulset.yaml",
                "charts/elasticsearch/templates/data/es-data-statefulset.yaml",
                "charts/elasticsearch/templates/client/es-client-deployment.yaml",
            ],
        )
        assert len(docs) == 3
        node_master_roles_env = {
            "name": "node.roles",
            "value": "master,ml,remote_cluster_client,",
        }
        assert node_master_roles_env in docs[0]["spec"]["template"]["spec"]["containers"][0]["env"]
        node_data_roles_env = {
            "name": "node.roles",
            "value": "data,data_cold,data_content,data_frozen,data_hot,data_warm,ml,remote_cluster_client,transform,",
        }
        assert node_data_roles_env in docs[1]["spec"]["template"]["spec"]["containers"][0]["env"]
        node_client_roles_env = {
            "name": "node.roles",
            "value": "ingest,ml,remote_cluster_client,",
        }
        assert node_client_roles_env in docs[2]["spec"]["template"]["spec"]["containers"][0]["env"]

    def test_elasticsearch_role_overrides(self, kube_version):
        """Test ElasticSearch master, data and client with custom roles"""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "elasticsearch": {
                    "master": {"roles": ["master"]},
                    "data": {"roles": ["data"]},
                    "client": {"roles": ["ingest"]},
                }
            },
            show_only=[
                "charts/elasticsearch/templates/master/es-master-statefulset.yaml",
                "charts/elasticsearch/templates/data/es-data-statefulset.yaml",
                "charts/elasticsearch/templates/client/es-client-deployment.yaml",
            ],
        )
        assert len(docs) == 3
        node_master_roles_env = {
            "name": "node.roles",
            "value": "master,",
        }
        assert node_master_roles_env in docs[0]["spec"]["template"]["spec"]["containers"][0]["env"]
        node_data_roles_env = {
            "name": "node.roles",
            "value": "data,",
        }
        assert node_data_roles_env in docs[1]["spec"]["template"]["spec"]["containers"][0]["env"]
        node_client_roles_env = {
            "name": "node.roles",
            "value": "ingest,",
        }
        assert node_client_roles_env in docs[2]["spec"]["template"]["spec"]["containers"][0]["env"]

    def test_elasticsearch_curator_indexPatterns_override_with_loggingSidecar(self, kube_version):
        """Test ElasticSearch Curator IndexPattern Override with loggingSidecar"""
        indexPattern = "%Y.%m"
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"logging": {"loggingSidecar": {"enabled": True, "indexPattern": indexPattern}}}},
            show_only=["charts/elasticsearch/templates/curator/es-curator-configmap.yaml"],
        )
        assert len(docs) == 1
        LS = yaml.safe_load(docs[0]["data"]["action_file.yml"])
        assert indexPattern == LS["actions"][1]["filters"][0]["timestring"]

    def test_elasticsearch_curator_with_indexPatterns_defaults(self, kube_version):
        """Test ElasticSearch Curator IndexPattern with defaults"""
        indexPattern = "%Y.%m.%d"
        docs = render_chart(
            kube_version=kube_version,
            values={},
            show_only=["charts/elasticsearch/templates/curator/es-curator-configmap.yaml"],
        )
        assert len(docs) == 1
        LS = yaml.safe_load(docs[0]["data"]["action_file.yml"])
        assert indexPattern == LS["actions"][1]["filters"][0]["timestring"]

    def test_elasticsearch_curator_config_defaults(self, kube_version):
        """Test ElasticSearch Curator IndexPattern with defaults"""
        docs = render_chart(
            kube_version=kube_version,
            values={},
            show_only=["charts/elasticsearch/templates/curator/es-curator-configmap.yaml"],
        )
        assert len(docs) == 1
        LS = yaml.safe_load(docs[0]["data"]["config.yml"])
        assert "elasticsearch" in LS
        assert "http://release-name-elasticsearch:9200" in LS["elasticsearch"]["client"]["hosts"]

    def test_elasticsearch_curator_config_overrides(self, kube_version):
        """Test ElasticSearch Curator IndexPattern with defaults"""
        docs = render_chart(
            kube_version=kube_version,
            values={"elasticsearch": {"common": {"protocol": "https"}}},
            show_only=["charts/elasticsearch/templates/curator/es-curator-configmap.yaml"],
        )
        assert len(docs) == 1
        LS = yaml.safe_load(docs[0]["data"]["config.yml"])
        assert "elasticsearch" in LS
        assert "https://release-name-elasticsearch:9200" in LS["elasticsearch"]["client"]["hosts"]

    def test_elasticsearch_curator_cronjob_overrides(self, kube_version, global_platform_node_pool_config):
        """Test ElasticSearch Curator cron job with nodeSelector, affinity, tolerations and config overrides."""
        values = {
            "elasticsearch": {
                "curator": {
                    "schedule": "0 45 * * *",
                    "securityContext": {
                        "snoopy": "dog",
                        "woodstock": "bird",
                    },
                }
            },
            "global": {
                "platformNodePool": global_platform_node_pool_config,
            },
        }
        docs = render_chart(
            kube_version=kube_version,
            values=values,
            show_only=["charts/elasticsearch/templates/curator/es-curator-cronjob.yaml"],
        )
        assert len(docs) == 1
        assert docs[0]["kind"] == "CronJob"
        assert docs[0]["metadata"]["name"] == "release-name-elasticsearch-curator"
        assert docs[0]["spec"]["schedule"] == "0 45 * * *"
        spec = docs[0]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        assert spec["nodeSelector"]["role"] == "astro"
        assert len(spec["affinity"]) == 1
        assert len(spec["tolerations"]) > 0
        assert spec["tolerations"] == values["global"]["platformNodePool"]["tolerations"]
        c_by_name = get_containers_by_name(docs[0])
        assert len(c_by_name) == 1
        curator_container = c_by_name["curator"]
        assert curator_container["command"] == ["/bin/sh", "-c"]
        assert curator_container["args"] == [
            "sleep 5; /usr/bin/curator --config /etc/config/config.yml /etc/config/action_file.yml; exit_code=$?; wget --timeout=5 -O- --post-data='not=used' http://127.0.0.1:15020/quitquitquit; exit $exit_code;"
        ]
        assert curator_container["securityContext"] == {
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
            "readOnlyRootFilesystem": True,
            "runAsNonRoot": True,
            "runAsUser": 1000,
            "snoopy": "dog",
            "woodstock": "bird",
        }

    def test_elasticsearch_curator_cronjob_subchart_overrides(self, kube_version, global_platform_node_pool_config):
        """Test ElasticSearch Curator cron job with nodeSelector, affinity, tolerations and config overrides."""
        global_platform_node_pool_config["nodeSelector"] = {"role": "astroelasticsearch"}
        values = {
            "elasticsearch": {
                "curator": {
                    "schedule": "0 45 * * *",
                    "securityContext": {
                        "snoopy": "dog",
                        "woodstock": "bird",
                    },
                },
                "nodeSelector": global_platform_node_pool_config["nodeSelector"],
                "affinity": global_platform_node_pool_config["affinity"],
                "tolerations": global_platform_node_pool_config["tolerations"],
            },
        }
        docs = render_chart(
            kube_version=kube_version,
            values=values,
            show_only=["charts/elasticsearch/templates/curator/es-curator-cronjob.yaml"],
        )
        assert len(docs) == 1
        c_by_name = get_containers_by_name(docs[0])
        assert docs[0]["kind"] == "CronJob"
        assert docs[0]["metadata"]["name"] == "release-name-elasticsearch-curator"
        assert docs[0]["spec"]["schedule"] == "0 45 * * *"
        spec = docs[0]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        assert spec["nodeSelector"]["role"] == "astroelasticsearch"
        assert len(spec["affinity"]) == 1
        assert len(spec["tolerations"]) > 0
        assert spec["tolerations"] == values["elasticsearch"]["tolerations"]
        assert len(c_by_name) == 1
        curator_container = c_by_name["curator"]
        assert curator_container["command"] == ["/bin/sh", "-c"]
        assert curator_container["args"] == [
            "sleep 5; /usr/bin/curator --config /etc/config/config.yml /etc/config/action_file.yml; exit_code=$?; wget --timeout=5 -O- --post-data='not=used' http://127.0.0.1:15020/quitquitquit; exit $exit_code;"
        ]
        assert curator_container["securityContext"] == {
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
            "readOnlyRootFilesystem": True,
            "runAsNonRoot": True,
            "runAsUser": 1000,
            "snoopy": "dog",
            "woodstock": "bird",
        }

    def test_elasticsearch_nginx_deployment_defaults(self, kube_version):
        """Test ElasticSearch Nginx deployment default values."""
        docs = render_chart(
            kube_version=kube_version,
            values={},
            show_only=["charts/elasticsearch/templates/nginx/nginx-es-deployment.yaml"],
        )
        assert len(docs) == 1
        c_by_name = get_containers_by_name(docs[0])
        assert c_by_name["nginx"]["securityContext"] == {
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
            "readOnlyRootFilesystem": True,
            "runAsNonRoot": True,
            "runAsUser": 101,
        }

    def test_elasticsearch_nginx_deployment_overrides(self, kube_version):
        """Test ElasticSearch Nginx deployment default overrides."""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "elasticsearch": {
                    "nginx": {
                        "securityContext": {
                            "snoopy": "dog",
                            "woodstock": "bird",
                        }
                    }
                },
            },
            show_only=["charts/elasticsearch/templates/nginx/nginx-es-deployment.yaml"],
        )
        assert len(docs) == 1
        c_by_name = get_containers_by_name(docs[0])
        assert c_by_name["nginx"]["securityContext"] == {
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
            "readOnlyRootFilesystem": True,
            "runAsNonRoot": True,
            "runAsUser": 101,
            "snoopy": "dog",
            "woodstock": "bird",
        }

    def test_elasticsearch_persistentVolumeClaimRetentionPolicy(self, kube_version):
        test_persistentVolumeClaimRetentionPolicy = {
            "whenDeleted": "Delete",
            "whenScaled": "Retain",
        }
        docs = render_chart(
            kube_version=kube_version,
            values={
                "elasticsearch": {
                    "common": {
                        "persistence": {
                            "persistentVolumeClaimRetentionPolicy": test_persistentVolumeClaimRetentionPolicy,
                        },
                    },
                },
            },
            show_only=[
                "charts/elasticsearch/templates/master/es-master-statefulset.yaml",
                "charts/elasticsearch/templates/data/es-data-statefulset.yaml",
            ],
        )

        assert len(docs) == 2

        for doc in docs:
            assert "persistentVolumeClaimRetentionPolicy" in doc["spec"]
            assert test_persistentVolumeClaimRetentionPolicy == doc["spec"]["persistentVolumeClaimRetentionPolicy"]

    def test_elasticsearch_statefulset_with_scc_disabled(self, kube_version):
        """Test that helm renders scc template for astronomer
        elasticsearch with SA disabled."""
        docs = render_chart(
            kube_version=kube_version,
            values={},
            show_only=[
                "charts/elasticsearch/templates/es-scc.yaml",
            ],
        )
        assert len(docs) == 0

    def test_elasticsearch_statefulset_with_scc_enabled(self, kube_version):
        """Test that helm renders scc template for astronomer
        elasticsearch with SA disabled."""
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"scc": {"enabled": True}}},
            show_only=[
                "charts/elasticsearch/templates/es-scc.yaml",
            ],
        )
        assert len(docs) == 1
        assert docs[0]["kind"] == "SecurityContextConstraints"
        assert docs[0]["apiVersion"] == "security.openshift.io/v1"
        assert docs[0]["metadata"]["name"] == "release-name-elasticsearch-anyuid"
        assert docs[0]["users"] == ["system:serviceaccount:default:release-name-elasticsearch"]

    es_component_templates = [
        str(path.relative_to(git_root_dir)) for path in list(git_root_dir.glob("charts/elasticsearch/templates/*/*.yaml"))
    ]

    @pytest.mark.parametrize("doc", es_component_templates)
    @pytest.mark.parametrize("plane_mode,should_render", [("data", True), ("unified", True), ("control", False)])
    def test_elasticsearch_templates_render_in_data_and_unified_mode(self, kube_version, doc, plane_mode, should_render):
        """Test that elasticsearch templates are not rendered in control or unified plane modes."""
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"plane": {"mode": plane_mode}}, "elasticsearch": {"data": {"persistence": {"enabled": True}}}},
            show_only=[doc],
        )
        if should_render:
            assert len(docs) == 1, f"Document {doc} should render in {plane_mode} mode"
        else:
            assert len(docs) == 0, f"Document {doc} should not render in {plane_mode} mode"

    @pytest.mark.parametrize("doc", es_component_templates)
    @pytest.mark.parametrize(
        "plane_mode,shared_elasticsearch,should_render",
        [
            # unified: logging is always enabled regardless of sharedElasticsearch
            ("unified", False, True),
            ("unified", True, True),
            # control: logging is enabled only when sharedElasticsearch is enabled
            ("control", False, False),
            ("control", True, True),
            # data: logging is enabled only when sharedElasticsearch is disabled
            ("data", False, True),
            ("data", True, False),
        ],
    )
    def test_elasticsearch_logging_enabled_by_mode_and_shared_elasticsearch(
        self, kube_version, doc, plane_mode, shared_elasticsearch, should_render
    ):
        """Test that elasticsearch templates render according to the logging.enabled helper across plane mode and sharedElasticsearch."""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "global": {
                    "plane": {"mode": plane_mode},
                    "sharedElasticsearch": {"enabled": shared_elasticsearch},
                },
                "elasticsearch": {"data": {"persistence": {"enabled": True}}},
            },
            show_only=[doc],
        )
        if should_render:
            assert len(docs) == 1, (
                f"Document {doc} should render in {plane_mode} mode with sharedElasticsearch={shared_elasticsearch}"
            )
        else:
            assert len(docs) == 0, (
                f"Document {doc} should not render in {plane_mode} mode with sharedElasticsearch={shared_elasticsearch}"
            )

    def test_elasticsearch_ingress_control_mode_default(self, kube_version):
        """Test that helm renders a correct Elasticsearch ingress template in data plane mode"""
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"plane": {"mode": "control"}}},
            show_only=["charts/elasticsearch/templates/es-ingress.yaml"],
        )
        assert len(docs) == 0

    @pytest.mark.parametrize("plane_mode", ["unified", "control"])
    def test_elasticsearch_ingress_is_data_plane_only(self, kube_version, plane_mode):
        """Only the data plane renders the Ingress. A unified or control plane install reads ES through in-cluster
        Services and has no use for elasticsearch.<base-domain>, the same as external-es-proxy-ingress.yaml."""
        docs = render_chart(
            kube_version=kube_version,
            show_only=["charts/elasticsearch/templates/es-ingress.yaml"],
            values={"global": {"baseDomain": "example.com", "plane": {"mode": plane_mode}}},
        )
        assert docs == []

    def test_elasticsearch_nginx_network_policy_admits_no_ingress_controller_in_unified_mode(self, kube_version):
        """Without a published host there is no reason for any ingress controller, nor the OpenShift router, to reach
        the proxy in a unified install (a control plane renders no ES at all)."""
        docs = render_chart(
            kube_version=kube_version,
            show_only=["charts/elasticsearch/templates/nginx/nginx-es-networkpolicy.yaml"],
            values={
                "global": {
                    "baseDomain": "example.com",
                    "plane": {"mode": "unified"},
                    "authSidecar": {"enabled": True},
                    "openshift": {"enabled": True},
                }
            },
        )
        peers = json.dumps([peer for rule in docs[0]["spec"]["ingress"] for peer in rule["from"]])
        assert "ingress-controller" not in peers
        assert "policy-group" not in peers

    def test_elasticsearch_ingress(self, kube_version):
        """Test elasticsearch ingress configuration"""
        docs = render_chart(
            kube_version=kube_version,
            show_only=["charts/elasticsearch/templates/es-ingress.yaml"],
            values={"global": {"baseDomain": "example.com", "plane": {"mode": "data"}}},
        )

        assert len(docs) == 1
        assert docs[0]["kind"] == "Ingress"
        assert docs[0]["apiVersion"] == "networking.k8s.io/v1"
        annotations = docs[0]["metadata"]["annotations"]
        auth_annotations = ["nginx.ingress.kubernetes.io/auth-signin", "nginx.ingress.kubernetes.io/auth-response-headers"]
        for auth_annotation in auth_annotations:
            assert auth_annotation not in annotations
        rules = docs[0]["spec"]["rules"]
        assert len(rules) == 1
        paths = rules[0]["http"]["paths"]
        assert len(paths) == 1
        assert rules[0]["http"]["paths"] == [
            {
                "path": "/",
                "pathType": "Prefix",
                "backend": {
                    "service": {
                        "name": "release-name-elasticsearch-nginx",
                        "port": {"number": 9200},
                    }
                },
            }
        ]

    @pytest.mark.parametrize("plane_mode", ["data", "unified"])
    def test_elasticsearch_client_network_policy(self, kube_version, plane_mode):
        """Test elasticsearch ingress configuration"""
        docs = render_chart(
            kube_version=kube_version,
            show_only=["charts/elasticsearch/templates/client/es-client-networkpolicy.yaml"],
            values={"global": {"baseDomain": "example.com", "plane": {"mode": plane_mode}}},
        )
        assert len(docs) == 1, f"Document {docs} should render in {plane_mode} mode"
        assert docs[0]["kind"] == "NetworkPolicy"
        assert docs[0]["apiVersion"] == "networking.k8s.io/v1"
        podSelector = docs[0]["spec"]["podSelector"]
        assert podSelector == {
            "matchLabels": {"tier": "logging", "component": "elasticsearch", "release": "release-name", "role": "client"}
        }
        assert docs[0]["spec"]["policyTypes"] == ["Ingress"]
        # ingress controllers must never reach the unauthenticated ES client directly
        peers = [p["podSelector"]["matchLabels"]["component"] for p in docs[0]["spec"]["ingress"][0]["from"] if "podSelector" in p]
        assert "dp-ingress-controller" not in peers
        assert "cp-ingress-controller" not in peers
        assert not any("namespaceSelector" in p for p in docs[0]["spec"]["ingress"][0]["from"])

    def test_elasticsearch_nginx_network_policy_admits_ingress_controller(self, kube_version):
        """The nginx auth proxy is the only ES entry point for the data plane's ingress controller."""
        controller = "dp-ingress-controller"
        docs = render_chart(
            kube_version=kube_version,
            show_only=["charts/elasticsearch/templates/nginx/nginx-es-networkpolicy.yaml"],
            values={"global": {"baseDomain": "example.com", "plane": {"mode": "data"}}},
        )
        assert len(docs) == 1
        components = [
            p["podSelector"]["matchLabels"].get("component") for p in docs[0]["spec"]["ingress"][0]["from"] if "podSelector" in p
        ]
        assert controller in components

    def test_elasticsearch_nginx_auth_cache_enabled_by_default(self, kube_version):
        """Test that auth caching is enabled by default in nginx-es configmap."""
        docs = render_chart(
            kube_version=kube_version,
            show_only=[
                "charts/elasticsearch/templates/nginx/nginx-es-configmap.yaml",
            ],
        )

        assert len(docs) == 1
        doc = docs[0]
        assert doc["kind"] == "ConfigMap"

        nginx_config = doc["data"]["nginx.conf"]

        # Verify cache path is configured
        assert "proxy_cache_path /tmp/nginx-auth-cache" in nginx_config
        assert "levels=1:2" in nginx_config
        assert "keys_zone=auth_cache:10m" in nginx_config
        assert "max_size=100m" in nginx_config
        assert "inactive=5m" in nginx_config

        # Verify cache directives in /auth location
        assert "proxy_cache auth_cache" in nginx_config
        assert 'proxy_cache_key "$http_authorization|$http_cookie|$host|$request_uri"' in nginx_config
        assert "proxy_cache_valid 200 5m" in nginx_config
        assert "proxy_cache_valid 401 403 1m" in nginx_config
        assert "proxy_ignore_headers Cache-Control Expires" in nginx_config
        assert "add_header X-Auth-Cache-Status $upstream_cache_status always" in nginx_config

        # Verify proxy_pass_request_body optimization is present
        assert "proxy_pass_request_body off" in nginx_config

    def test_elasticsearch_nginx_auth_cache_disabled(self, kube_version):
        """Test that auth caching can be disabled in nginx-es configmap."""
        docs = render_chart(
            kube_version=kube_version,
            values={"elasticsearch": {"nginx": {"authCache": {"enabled": False}}}},
            show_only=[
                "charts/elasticsearch/templates/nginx/nginx-es-configmap.yaml",
            ],
        )

        assert len(docs) == 1
        doc = docs[0]
        assert doc["kind"] == "ConfigMap"

        nginx_config = doc["data"]["nginx.conf"]

        # Verify cache directives are NOT present when disabled
        assert "proxy_cache_path" not in nginx_config
        assert "proxy_cache auth_cache" not in nginx_config
        assert "proxy_cache_key" not in nginx_config
        assert "proxy_cache_bypass" not in nginx_config
        assert "proxy_no_cache" not in nginx_config
        assert "es_auth_uncacheable" not in nginx_config
        assert "proxy_cache_valid" not in nginx_config
        assert "X-Auth-Cache-Status" not in nginx_config

    def test_elasticsearch_nginx_auth_cache_custom_settings(self, kube_version):
        """Test that custom auth cache settings are properly rendered."""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "elasticsearch": {
                    "nginx": {
                        "authCache": {
                            "enabled": True,
                            "levels": "2:2",
                            "keysZone": "custom_cache:20m",
                            "maxSize": "200m",
                            "inactive": "10m",
                            "validSuccess": "10m",
                            "validFailure": "2m",
                        }
                    }
                }
            },
            show_only=[
                "charts/elasticsearch/templates/nginx/nginx-es-configmap.yaml",
            ],
        )

        assert len(docs) == 1
        doc = docs[0]
        assert doc["kind"] == "ConfigMap"

        nginx_config = doc["data"]["nginx.conf"]

        # Verify custom cache storage settings (path is always /tmp/nginx-auth-cache)
        assert "proxy_cache_path /tmp/nginx-auth-cache" in nginx_config
        assert "levels=2:2" in nginx_config
        assert "keys_zone=custom_cache:20m" in nginx_config
        assert "max_size=200m" in nginx_config
        assert "inactive=10m" in nginx_config

        # Verify custom TTL settings
        assert "proxy_cache_valid 200 10m" in nginx_config
        assert "proxy_cache_valid 401 403 2m" in nginx_config

    def test_elasticsearch_ingress_with_tls_secret(self, kube_version):
        """Test that elasticsearch ingress includes tls with hosts when tlsSecret is set."""
        docs = render_chart(
            kube_version=kube_version,
            show_only=["charts/elasticsearch/templates/es-ingress.yaml"],
            values={"global": {"baseDomain": "example.com", "tlsSecret": "my-tls-secret", "plane": {"mode": "data"}}},
        )

        assert len(docs) == 1
        tls = docs[0]["spec"]["tls"]
        assert len(tls) == 1
        assert tls[0]["secretName"] == "my-tls-secret"
        assert "hosts" in tls[0]
        assert len(tls[0]["hosts"]) == 1

    def test_elasticsearch_ingress_without_tls_secret(self, kube_version):
        """Test that elasticsearch ingress does not include tls when tlsSecret is empty."""
        docs = render_chart(
            kube_version=kube_version,
            show_only=["charts/elasticsearch/templates/es-ingress.yaml"],
            values={"global": {"baseDomain": "example.com", "tlsSecret": "", "plane": {"mode": "data"}}},
        )

        assert len(docs) == 1
        assert "tls" not in docs[0]["spec"]

    def test_elasticsearch_ingress_with_auth_sidecar_and_openshift_still_reaches_only_the_proxy(self, kube_version):
        """On OpenShift (routed by the OpenShift router, with the auth sidecar model) the Ingress carries no
        nginx-ingress annotations at all. It must still point at the authenticating proxy, never the raw ES Service."""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "global": {
                    "baseDomain": "example.com",
                    "plane": {"mode": "data"},
                    "authSidecar": {"enabled": True},
                    "openshift": {"enabled": True},
                },
            },
            show_only=["charts/elasticsearch/templates/es-ingress.yaml"],
        )
        assert len(docs) == 1
        assert not (docs[0]["metadata"].get("annotations") or {}).get("nginx.ingress.kubernetes.io/auth-url")
        backend = docs[0]["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]
        assert backend["name"] == "release-name-elasticsearch-nginx"
        assert backend["port"]["number"] == 9200

    @pytest.mark.parametrize(
        "gateway_name,expected_namespace",
        [("istio-system/default-gateway", "istio-system"), ("default-gateway", "default")],
        ids=["namespaced-gateway", "gateway-without-namespace"],
    )
    def test_elasticsearch_proxy_network_policy_admits_the_istio_gateway_namespace(
        self, kube_version, gateway_name, expected_namespace
    ):
        """With an Istio gateway the traffic comes from the gateway's namespace, which is not an ingress-controller pod and
        need not carry the OpenShift policy-group label, so the proxy policy has to admit it by name. A gateway named without a
        namespace lives in the release namespace."""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "global": {
                    "baseDomain": "example.com",
                    "plane": {"mode": "data"},
                    "authSidecar": {"enabled": True},
                    "istio": {"gateway": {"enabled": True, "name": gateway_name}},
                    "nginx": {"enabled": False},
                },
            },
            show_only=["charts/elasticsearch/templates/nginx/nginx-es-networkpolicy.yaml"],
        )
        peers = [peer for rule in docs[0]["spec"]["ingress"] for peer in rule["from"]]
        assert {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": expected_namespace}}} in peers

    def test_elasticsearch_proxy_network_policy_has_no_gateway_peer_without_istio(self, kube_version):
        """No gateway, no namespace peer: the proxy is reached by the platform's ingress controller only."""
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"baseDomain": "example.com", "plane": {"mode": "data"}}},
            show_only=["charts/elasticsearch/templates/nginx/nginx-es-networkpolicy.yaml"],
        )
        peers = json.dumps([peer for rule in docs[0]["spec"]["ingress"] for peer in rule["from"]])
        assert "kubernetes.io/metadata.name" not in peers

    def test_elasticsearch_ingress_limits_the_request_body(self, kube_version):
        """The public host carries searches only, so a small body limit is enough."""
        docs = render_chart(
            kube_version=kube_version,
            values={"global": {"baseDomain": "example.com", "plane": {"mode": "data"}}},
            show_only=["charts/elasticsearch/templates/es-ingress.yaml"],
        )
        assert docs[0]["metadata"]["annotations"]["nginx.ingress.kubernetes.io/proxy-body-size"] == "2m"

    def test_elasticsearch_proxy_network_policy_admits_the_openshift_router_with_auth_sidecar(self, kube_version):
        """The OpenShift router (not ingress-nginx) is the peer that must reach the proxy, and only the proxy."""
        docs = render_chart(
            kube_version=kube_version,
            values={
                "global": {
                    "baseDomain": "example.com",
                    "plane": {"mode": "data"},
                    "authSidecar": {"enabled": True},
                    "openshift": {"enabled": True},
                },
            },
            show_only=[
                "charts/elasticsearch/templates/nginx/nginx-es-networkpolicy.yaml",
                "charts/elasticsearch/templates/client/es-client-networkpolicy.yaml",
            ],
        )
        proxy_policy, client_policy = docs
        proxy_peers = json.dumps([peer for rule in proxy_policy["spec"]["ingress"] for peer in rule["from"]])
        client_peers = json.dumps([peer for rule in client_policy["spec"]["ingress"] for peer in rule["from"]])
        assert "network.openshift.io/policy-group" in proxy_peers
        assert "network.openshift.io/policy-group" not in client_peers, "the raw ES must not admit the router"
