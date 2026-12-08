"""Houston cleanup CronJobs must exit once their work is done.

cleanup-deploy-revisions imports global-deployment-config, which opens about ten NATS
JetStream connections and never closes them. The script does not call process.exit(), so
node stays alive on those sockets and the Job runs until Kubernetes kills it.

cleanup-deployments ends with process.exit(process.exitCode || 0), so it is the control:
if it fails too, the problem is this harness and not the bug.

The CronJob template sets no activeDeadlineSeconds, so a hung Job would run forever. This
test supplies its own deadline.
"""

import subprocess
import time

import pytest
from kubernetes import client as k8s_client

NAMESPACE = "astronomer"
NATS_PORT_HEX = f"{4222:04X}"
TCP_ESTABLISHED = "01"
COMPLETION_TIMEOUT_SECONDS = 300


def _kubectl(kubeconfig, *args):
    return subprocess.run(
        ["kubectl", f"--kubeconfig={kubeconfig}", f"--namespace={NAMESPACE}", *args],
        capture_output=True,
        text=True,
    )


def _wait_for_job(batch, job):
    """Return "succeeded", "failed" or "timed out"."""
    deadline = time.time() + COMPLETION_TIMEOUT_SECONDS
    while time.time() < deadline:
        status = batch.read_namespaced_job_status(job, NAMESPACE).status
        if status.succeeded:
            return "succeeded"
        if status.failed:
            return "failed"
        time.sleep(5)
    return "timed out"


def _nats_connections(kubeconfig, pod):
    """Established TCP connections from the pod to the NATS port, or None if unreadable."""
    result = _kubectl(kubeconfig, "exec", pod, "-c", "cleanup", "--", "cat", "/proc/net/tcp", "/proc/net/tcp6")
    if result.returncode != 0:
        return None
    count = 0
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) > 3 and fields[2].endswith(f":{NATS_PORT_HEX}") and fields[3] == TCP_ESTABLISHED:
            count += 1
    return count


def _describe_hang(kubeconfig, core_v1, job):
    pod = core_v1.list_namespaced_pod(NAMESPACE, label_selector=f"job-name={job}").items[0].metadata.name
    logs = _kubectl(kubeconfig, "logs", pod, "-c", "cleanup", "--tail=20").stdout
    return (
        f"pod {pod} was still running after {COMPLETION_TIMEOUT_SECONDS}s\n"
        f"established connections to NATS port 4222: {_nats_connections(kubeconfig, pod)}\n"
        f"last log lines:\n{logs}"
    )


@pytest.mark.parametrize(
    "cronjob",
    [
        "astronomer-houston-cleanup-deployments",
        "astronomer-houston-cleanup-deploy-revisions",
    ],
)
def test_cleanup_cronjob_exits_when_its_work_is_done(kubeconfig_file, k8s_core_v1_client, cronjob):
    batch = k8s_client.BatchV1Api(k8s_core_v1_client.api_client)
    job = f"exit-test-{cronjob}"[:63]
    _kubectl(kubeconfig_file, "delete", "job", job, "--ignore-not-found")
    created = _kubectl(kubeconfig_file, "create", "job", job, f"--from=cronjob/{cronjob}")
    assert created.returncode == 0, f"could not fire {cronjob}: {created.stderr}"

    try:
        outcome = _wait_for_job(batch, job)
        details = _describe_hang(kubeconfig_file, k8s_core_v1_client, job) if outcome == "timed out" else ""
    finally:
        _kubectl(kubeconfig_file, "delete", "job", job, "--ignore-not-found")

    assert outcome == "succeeded", f"{cronjob} {outcome}\n{details}"
