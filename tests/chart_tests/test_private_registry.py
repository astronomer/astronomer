import subprocess

import jmespath
import pytest
import yaml

from tests.utils.chart import render_chart


def test_private_registry_repository_image_names_the_same_as_public_ones():
    """test that image names dont change when using a custom repo because that
    breaks pull-through caching proxies in use by various customers."""

    extra_globals = {
        "postgresql": {"enabled": True},
        "prometheusPostgresExporter": {"enabled": True},
    }

    repository = "quay.io/astronomer"
    public_repo_docs = render_chart(values={"global": extra_globals})
    private_repo_docs = render_chart(
        values={
            "global": {
                "privateRegistry": {"enabled": True, "repository": repository},
                **extra_globals,
            }
        },
    )

    # should be same number of images regardless of where they come from
    assert len(public_repo_docs) == len(private_repo_docs)

    search_string = "spec.template.spec.containers[*].image"
    differently_named_images = []
    for public_repo_doc, private_repo_doc in zip(public_repo_docs, private_repo_docs):
        public_repo_images = jmespath.search(search_string, public_repo_doc)
        private_repo_images = jmespath.search(search_string, private_repo_doc)
        if public_repo_images is not None or private_repo_images is not None:
            assert len(public_repo_images) == len(private_repo_images)
            for public_repo_image, private_repo_image in zip(public_repo_images, private_repo_images):
                if public_repo_image != private_repo_image:
                    print(
                        f"image name differs when using a private repo named same as public - {public_repo_image} vs {private_repo_image}"
                    )
                    differently_named_images.append((public_repo_image, private_repo_image))
    assert not differently_named_images, differently_named_images


def test_private_registry_repository_overrides_work():
    """image names should always contain the new repository when it is
    specified."""
    repository = "bob-the-registry"
    docs = render_chart(
        values={"global": {"privateRegistry": {"enabled": True, "repository": repository}}},
    )
    # there should be lots of image hits
    assert len(docs) > 50
    differently_named_images = []
    for doc in docs:
        doc_images = jmespath.search("spec.template.spec.containers[*].image", doc)
        if doc_images is not None:
            for image in doc_images:
                if not image.startswith(repository):
                    print(f"{image} did not begin with specified repository - {repository}")
                    differently_named_images.append(image)
    assert not differently_named_images, differently_named_images


def get_private_registry_docs_image_pull_secrets():
    repository = "bob-the-registry"
    secret_name = "bob-the-registry-secret"

    kubernetes_objects = {
        "Deployment": "spec.template.spec.imagePullSecrets",
        "StatefulSet": "spec.template.spec.imagePullSecrets",
        "Job": "spec.template.spec.imagePullSecrets",
        "DaemonSet": "spec.template.spec.imagePullSecrets",
        "Pod": "spec.template.spec.imagePullSecrets",
        "CronJob": "spec.jobTemplate.spec.template.spec.imagePullSecrets",
    }

    docs = render_chart(
        values={
            "global": {
                "privateRegistry": {
                    "enabled": True,
                    "repository": repository,
                    "secretName": secret_name,
                }
            }
        },
    )

    searched_docs = []
    for key, val in kubernetes_objects.items():
        searched_docs += jmespath.search(
            "[?kind == `%s`].{name: metadata.name, kind: kind, image_pull_secrets: %s}" % (key, val),
            docs,
        )

    return {f"{doc['name']}_{doc['kind']}": doc["image_pull_secrets"] for doc in searched_docs}


private_registry_docs_image_pull_secrets = get_private_registry_docs_image_pull_secrets()


@pytest.mark.parametrize(
    "image_pull_secrets",
    private_registry_docs_image_pull_secrets.values(),
    ids=private_registry_docs_image_pull_secrets.keys(),
)
def test_private_registry_repository_image_pull_secret(image_pull_secrets):
    """Specs must contain imagePullSecrets for private repository when it is
    specified."""
    assert image_pull_secrets is not None
    assert {"name": "bob-the-registry-secret"} in image_pull_secrets


PRIVATE_REGISTRY = "reg.example.com/astronomer"

# (values override, template that renders the image, expected image prefix)
IMAGE_OVERRIDES = [
    pytest.param(
        {"astronomer": {"images": {"houston": {"repository": "my.reg:5000/team/houston"}}}},
        "charts/astronomer/templates/houston/api/houston-deployment.yaml",
        "my.reg:5000/team/houston:",
        id="houston",
    ),
    pytest.param(
        {"astronomer": {"images": {"commander": {"repository": "my.reg/commander"}}}},
        "charts/astronomer/templates/commander/commander-deployment.yaml",
        "my.reg/commander:",
        id="commander",
    ),
    pytest.param(
        {"nginx": {"images": {"nginx": {"repository": "my.reg/nginx"}}}},
        "charts/nginx/templates/controlplane/nginx-cp-deployment.yaml",
        "my.reg/nginx:",
        id="nginx",
    ),
]


@pytest.mark.parametrize("override,template,expected_prefix", IMAGE_OVERRIDES)
def test_private_registry_honours_per_image_repository_override(override, template, expected_prefix):
    """PL-563: an explicit repository for one image wins over the private registry."""
    values = {"global": {"privateRegistry": {"enabled": True, "repository": PRIVATE_REGISTRY}}, **override}
    docs = render_chart(values=values, show_only=[template])
    images = jmespath.search("[].spec.template.spec.containers[].image", docs)
    assert any(image.startswith(expected_prefix) for image in images), images
    # Other containers in the same pod still come from the private registry.
    assert all(image.startswith((expected_prefix, PRIVATE_REGISTRY)) for image in images), images


def test_private_registry_override_leaves_other_images_on_private_registry():
    docs = render_chart(
        values={
            "global": {"privateRegistry": {"enabled": True, "repository": PRIVATE_REGISTRY}},
            "astronomer": {"images": {"houston": {"repository": "my.reg/houston"}}},
        }
    )
    images = [
        image
        for doc in docs
        for image in (jmespath.search("spec.template.spec.containers[*].image", doc) or [])
        if not image.startswith("my.reg/houston:")
    ]
    assert images
    assert all(image.startswith(f"{PRIVATE_REGISTRY}/") for image in images), [
        image for image in images if not image.startswith(f"{PRIVATE_REGISTRY}/")
    ]


def test_private_registry_trailing_slash_does_not_double_up():
    docs = render_chart(
        values={"global": {"privateRegistry": {"enabled": True, "repository": f"{PRIVATE_REGISTRY}/"}}},
        show_only=["charts/astronomer/templates/houston/api/houston-deployment.yaml"],
    )
    images = jmespath.search("[].spec.template.spec.containers[].image", docs)
    assert images
    assert not any("//" in image for image in images), images


def test_houston_config_image_repository_keeps_registry_port():
    """The Houston configmap used to split image strings on ':', which cut a registry port off."""
    docs = render_chart(
        values={
            "global": {
                "privateRegistry": {"enabled": True, "repository": "reg.example.com:5000/astronomer"},
                "authSidecar": {"enabled": True},
                "deployMechanisms": {"dagOnlyDeployment": {"enabled": True, "tag": "1.2.3"}},
            }
        },
        show_only=["charts/astronomer/templates/houston/houston-configmap.yaml"],
    )
    prod = yaml.safe_load(docs[0]["data"]["production.yaml"])
    sidecar = prod["deployments"]["authSideCar"]
    assert sidecar["repository"] == "reg.example.com:5000/astronomer/ap-auth-sidecar"
    dag_server = prod["deployments"]["dagDeploy"]["images"]["dagServer"]
    assert dag_server == {"repository": "reg.example.com:5000/astronomer/ap-dag-deploy", "tag": "1.2.3"}


def test_dag_deploy_repository_override_with_private_registry():
    docs = render_chart(
        values={
            "global": {
                "privateRegistry": {"enabled": True, "repository": PRIVATE_REGISTRY},
                "deployMechanisms": {"dagOnlyDeployment": {"enabled": True, "repository": "my.reg/dag-deploy"}},
            }
        },
        show_only=["charts/astronomer/templates/houston/houston-configmap.yaml"],
    )
    prod = yaml.safe_load(docs[0]["data"]["production.yaml"])
    assert prod["deployments"]["dagDeploy"]["images"]["dagServer"]["repository"] == "my.reg/dag-deploy"


def test_empty_image_tag_fails_render():
    with pytest.raises(subprocess.CalledProcessError) as error:
        render_chart(
            values={"astronomer": {"images": {"houston": {"tag": ""}}}},
            show_only=["charts/astronomer/templates/houston/api/houston-deployment.yaml"],
        )
    assert "an image tag is required for ap-houston-api" in error.value.stderr.decode()
