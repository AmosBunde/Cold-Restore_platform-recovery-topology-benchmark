"""Build once, promote by digest, roll back by promoting the previous digest.

    python -m ops.promote build v1          # build, push, print the digest
    python -m ops.promote to arm-a sha256:… # make an environment run that digest

There is one deploy mechanism per environment and no separate rollback mechanism.
"""

from __future__ import annotations

import argparse
import json
import time
from typing import Literal, get_args

from ops.common import (
    COMPOSE,
    DATA,
    KUBECTL,
    REGISTRY_CLUSTER,
    REGISTRY_HOST,
    REPO,
    ROOT,
    http_json,
    http_ok,
    sh,
    wait_until,
)

Arm = Literal["arm-a", "arm-b", "arm-c"]
PORT_A = 18081
PORT_B_PROXY = 18082
PORTS_B = {"api1": 18091, "api2": 18092}
PORT_C = 18083
ENVIRONMENTS = DATA / "environments"
# How long a draining replica keeps serving before it is replaced. The proxy checks
# health every 500 ms, so this is three checks.
DRAIN_SECONDS = 1.5


def build(version: str) -> str:
    """Build the image for a version, push it, and return its digest."""
    tag = f"{REGISTRY_HOST}/{REPO}:{version}"
    sh("docker", "build", "--build-arg", f"VERSION={version}", "-t", tag, str(ROOT))
    sh("docker", "push", tag)
    ref = sh("docker", "inspect", "--format", "{{index .RepoDigests 0}}", tag).strip()
    return ref.split("@", 1)[1]


def version_of(digest: str) -> str:
    """The version label inside the image, read from the registry copy."""
    ref = f"{REGISTRY_HOST}/{REPO}@{digest}"
    sh("docker", "pull", "--quiet", ref)
    return sh(
        "docker",
        "inspect",
        "--format",
        '{{index .Config.Labels "org.opencontainers.image.version"}}',
        ref,
    ).strip()


def record(arm: Arm, digest: str) -> None:
    """Write down what an environment runs. The previous value is kept for rollback."""
    ENVIRONMENTS.mkdir(parents=True, exist_ok=True)
    current = ENVIRONMENTS / f"{arm}.digest"
    if current.exists() and current.read_text().strip() != digest:
        (ENVIRONMENTS / f"{arm}.previous").write_text(current.read_text())
    current.write_text(digest + "\n")


def previous(arm: Arm) -> str:
    return (ENVIRONMENTS / f"{arm}.previous").read_text().strip()


def _compose(arm: Arm, digest: str, *args: str) -> str:
    return sh(
        "docker",
        "compose",
        "-f",
        str(COMPOSE / "stack.yml"),
        "-f",
        str(COMPOSE / f"{arm}.yml"),
        *args,
        env={"IMAGE": f"{REGISTRY_HOST}/{REPO}@{digest}"},
    )


def _serves(port: int, version: str) -> bool:
    body = http_json(f"http://127.0.0.1:{port}/version")
    return bool(body and body.get("version") == version) and http_ok(
        f"http://127.0.0.1:{port}/readyz"
    )


def promote_a(digest: str, version: str) -> None:
    _compose("arm-a", digest, "up", "-d", "--no-deps", "api")
    wait_until(lambda: _serves(PORT_A, version), 120, what="arm-a api")


def promote_b(digest: str, version: str) -> None:
    for service, port in PORTS_B.items():
        # Tell the replica to report not ready, let the proxy notice, then replace it.
        _compose("arm-b", digest, "kill", "-s", "SIGUSR1", service)
        time.sleep(DRAIN_SECONDS)
        _compose("arm-b", digest, "up", "-d", "--no-deps", service)
        wait_until(lambda p=port: _serves(p, version), 120, what=f"arm-b {service}")  # type: ignore[misc]


def _pods() -> list[dict[str, object]]:
    out = sh(KUBECTL, "get", "pods", "-l", "app=api", "-o", "json")
    items: list[dict[str, object]] = json.loads(out)["items"]
    return items


def rollout_done(image: str, replicas: int = 2) -> bool:
    """True when exactly `replicas` pods exist, all on `image`, all ready."""
    pods = _pods()
    if len(pods) != replicas:
        return False
    for pod in pods:
        spec: dict = pod["spec"]  # type: ignore[type-arg,assignment]
        status: dict = pod["status"]  # type: ignore[type-arg,assignment]
        meta: dict = pod["metadata"]  # type: ignore[type-arg,assignment]
        if meta.get("deletionTimestamp") or spec["containers"][0]["image"] != image:
            return False
        ready = [c for c in status.get("conditions", []) if c["type"] == "Ready"]
        if not ready or ready[0]["status"] != "True":
            return False
    return True


def promote_c(digest: str, version: str) -> None:
    image = f"{REGISTRY_CLUSTER}/{REPO}@{digest}"
    manifest = (
        (ROOT / "deploy" / "k3s" / "api.yaml")
        .read_text()
        .replace("image: IMAGE", f"image: {image}")
    )
    sh(KUBECTL, "apply", "-f", "-", input_text=manifest)
    wait_until(lambda: rollout_done(image), 300, interval=0.2, what="arm-c rollout")


def promote(arm: Arm, digest: str) -> float:
    """Make an environment run a digest. Returns the seconds it took."""
    version = version_of(digest)
    started = time.monotonic()
    {"arm-a": promote_a, "arm-b": promote_b, "arm-c": promote_c}[arm](digest, version)
    elapsed = time.monotonic() - started
    record(arm, digest)
    return elapsed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("version")
    t = sub.add_parser("to")
    t.add_argument("arm", choices=get_args(Arm))
    t.add_argument("digest")
    r = sub.add_parser("rollback")
    r.add_argument("arm", choices=get_args(Arm))
    args = parser.parse_args()
    if args.cmd == "build":
        print(build(args.version))
    elif args.cmd == "to":
        print(f"{promote(args.arm, args.digest):.2f} s")
    else:
        print(f"{promote(args.arm, previous(args.arm)):.2f} s")


if __name__ == "__main__":
    main()
