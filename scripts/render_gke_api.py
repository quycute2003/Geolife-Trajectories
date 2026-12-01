"""Render Knative manifests for the internal GeoLife deployment on GKE."""

import argparse
import copy
from pathlib import Path
import re

import yaml


BASE_MANIFEST = Path(__file__).resolve().parents[1] / "infra/knative/geolife-postgres.yaml"
ASYNC_MANIFEST = Path(__file__).resolve().parents[1] / "infra/knative/geolife-async.yaml"
ASYNC_PUBSUB_MANIFEST = Path(__file__).resolve().parents[1] / "infra/knative/geolife-async-pubsub.yaml"
GHCR_IMAGE = re.compile(r"ghcr\.io/[a-z0-9][a-z0-9_.-]*/geolife-inference@sha256:[a-f0-9]{64}")
DIGEST_IMAGE = re.compile(
    r"(ghcr\.io/[a-z0-9][a-z0-9_.-]*|[a-z0-9-]+-docker\.pkg\.dev/[a-z][a-z0-9-]{4,28}[a-z0-9]/[a-z0-9_.-]+)"
    r"/geolife-inference@sha256:[a-f0-9]{64}"
)
PROJECT_ID = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")


def api_manifest(image):
    if not GHCR_IMAGE.fullmatch(image):
        raise ValueError("Use ghcr.io/<owner>/geolife-inference@sha256:<64 lowercase hex digits>.")
    resources = list(yaml.safe_load_all(BASE_MANIFEST.read_text(encoding="utf-8")))
    service = next(resource for resource in resources if resource["kind"] == "Service")
    template_spec = service["spec"]["template"]["spec"]
    api = next(container for container in template_spec["containers"] if container["name"] == "api")
    api["image"] = image
    template_spec["imagePullSecrets"] = [{"name": "geolife-ghcr"}]
    return resources


def async_manifest(image):
    if not GHCR_IMAGE.fullmatch(image):
        raise ValueError("Use ghcr.io/<owner>/geolife-inference@sha256:<64 lowercase hex digits>.")
    resources = list(yaml.safe_load_all(ASYNC_MANIFEST.read_text(encoding="utf-8")))
    deployment = next(resource for resource in resources if resource["kind"] == "Deployment")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    container["image"] = image
    return resources


def async_pubsub_manifest(image, project):
    """Gateway + worker Deployments for the Pub/Sub backend (immutable GHCR or Artifact Registry digest)."""
    if not DIGEST_IMAGE.fullmatch(image):
        raise ValueError("Use <ghcr.io/owner | REGION-docker.pkg.dev/PROJECT/REPO>/geolife-inference@sha256:<digest>.")
    if not PROJECT_ID.fullmatch(project):
        raise ValueError("Invalid Google Cloud project ID.")
    resources = list(yaml.safe_load_all(ASYNC_PUBSUB_MANIFEST.read_text(encoding="utf-8")))
    deployments = {r["metadata"]["name"]: r for r in resources if r["kind"] == "Deployment"}
    gateway = deployments["geolife-async"]["spec"]["template"]["spec"]["containers"][0]
    worker = deployments["geolife-async-worker"]["spec"]["template"]["spec"]["containers"][0]
    for env in gateway["env"]:
        if env["name"] == "PUBSUB_PROJECT":
            env["value"] = project
    worker["env"] = copy.deepcopy(gateway["env"])
    for env in worker["env"]:
        if env["name"] == "ASYNC_ROLE":
            env["value"] = "worker"
    gateway["image"] = worker["image"] = image
    return resources


def internal_kourier_manifest(path):
    resources = [resource for resource in yaml.safe_load_all(path.read_text(encoding="utf-8")) if resource]
    services = {
        resource["metadata"]["name"]: resource["spec"]
        for resource in resources
        if resource["kind"] == "Service" and resource["metadata"].get("namespace") == "kourier-system"
    }
    if (services.get("kourier", {}).get("type") not in {"LoadBalancer", "ClusterIP"}
            or services.get("kourier-internal", {}).get("type") != "ClusterIP"):
        raise ValueError("Expected a Kourier release manifest with kourier and kourier-internal Services.")
    services["kourier"]["type"] = "ClusterIP"
    return resources


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--image", help="Immutable GHCR image reference for Knative API Service")
    source.add_argument("--async-image", help="Immutable GHCR image reference for the CP3 async gateway Deployment")
    source.add_argument("--kourier-manifest", type=Path, help="Kourier release YAML to configure for internal access")
    source.add_argument("--async-pubsub-image",
                        help="Immutable image digest for the Pub/Sub async gateway and worker Deployments")
    parser.add_argument("--project", help="Google Cloud project ID (required with --async-pubsub-image)")
    args = parser.parse_args()
    try:
        if args.async_pubsub_image:
            if not args.project:
                raise ValueError("--project is required with --async-pubsub-image")
            resources = async_pubsub_manifest(args.async_pubsub_image, args.project)
        elif args.image:
            resources = api_manifest(args.image)
        elif args.async_image:
            resources = async_manifest(args.async_image)
        else:
            resources = internal_kourier_manifest(args.kourier_manifest)
    except (ValueError, OSError, yaml.YAMLError) as error:
        parser.error(str(error))
    print(yaml.safe_dump_all(resources, sort_keys=False), end="")


if __name__ == "__main__":
    main()
