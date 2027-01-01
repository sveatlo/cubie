from pathlib import Path
import sys

import yaml


NAME = "immich-partner-sync"
CRONJOB = ("batch/v1", "CronJob", "immich", NAME)
POLICY = ("networking.k8s.io/v1", "NetworkPolicy", "immich", NAME)
JOURNAL_CLAIM = f"{NAME}-journal"
JOURNAL_PVC = ("v1", "PersistentVolumeClaim", "immich", JOURNAL_CLAIM)
JOURNAL_DIR = f"/var/lib/{NAME}"
SERVER = ("v1", "Service", "immich", "immich-server")
SYNC_LABELS = {"app.kubernetes.io/name": NAME}
SERVER_LABELS = {
    "app.kubernetes.io/controller": "main",
    "app.kubernetes.io/instance": "immich",
    "app.kubernetes.io/name": "server",
}
IMAGE = (
    "ghcr.io/sveatlo/immich-partner-sync:0.2.1@sha256:"
    "a04cf89d09d4e0729c2ca70a55dadf542639b17425a121b460ef39a23ed24270"
)
CONFIG = "/etc/immich-partner-sync"
CREDENTIALS = "/run/secrets/immich-partner-sync"
SOURCE_CRONJOB = (Path(__file__).resolve().parents[1]
                  / "kubernetes/apps/immich/config/partner-sync-cronjob.yaml")


def index(path):
    resources = {}
    with open(path, encoding="utf-8") as render:
        for resource in yaml.safe_load_all(render):
            if resource is None:
                continue
            metadata = resource["metadata"]
            key = (resource["apiVersion"], resource["kind"],
                   metadata.get("namespace", ""), metadata["name"])
            assert all(isinstance(part, str) for part in key), "resource_identity"
            assert key not in resources, "duplicate_resource"
            resources[key] = resource
    return resources


def same_yaml(actual, expected):
    # Python considers equal-valued integers, floats and booleans equal.
    return yaml.safe_dump(actual) == yaml.safe_dump(expected)


def check_secret(volume, keys):
    assert same_yaml(volume, {
        "secret": {
            "secretName": "immich-partner-sync-apply-keys",
            "optional": False,
            "defaultMode": 0o440,
            "items": [{"key": key, "path": key} for key in keys],
        },
    }), "secret_projection"


def check_cronjob(job):
    assert job["suspend"] is True and job["concurrencyPolicy"] == "Forbid", "suspended_forbid"
    schedule = {k: v for k, v in job.items() if k != "jobTemplate"}
    assert same_yaml(schedule, {
        "schedule": "*/5 * * * *",
        "suspend": True,
        "concurrencyPolicy": "Forbid",
        "startingDeadlineSeconds": 60,
        "successfulJobsHistoryLimit": 1,
        "failedJobsHistoryLimit": 2,
    }), "cronjob_schedule"
    job_template = job["jobTemplate"]
    assert job_template.keys() == {"spec"}, "job_template"
    job_spec = job_template["spec"]
    assert job_spec.keys() == {"activeDeadlineSeconds", "backoffLimit", "template"}, "job_fields"
    limits = [job_spec["activeDeadlineSeconds"], job_spec["backoffLimit"]]
    assert same_yaml(limits, [1200, 0]), "job_limits"
    template = job_spec["template"]
    assert template.keys() == {"metadata", "spec"}, "pod_template"
    assert template["metadata"] == {"labels": SYNC_LABELS}, "pod_labels"
    pod = template["spec"]
    assert pod["automountServiceAccountToken"] is False, "service_account_token"
    containers = {"initContainers", "containers", "volumes"}
    restrictions = {k: v for k, v in pod.items() if k not in containers}
    assert same_yaml(restrictions, {
        "restartPolicy": "Never",
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        "terminationGracePeriodSeconds": 15,
        "nodeSelector": {"kubernetes.io/arch": "amd64"},
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": 65532,
            "runAsGroup": 65532,
            "fsGroup": 65532,
            "fsGroupChangePolicy": "OnRootMismatch",
            "seccompProfile": {"type": "RuntimeDefault"},
        },
    }), "pod_restrictions"

    assert [c["name"] for c in pod["initContainers"]] == ["configure"], "init_container"
    assert [c["args"] for c in pod["containers"]] == [
        ["--config", f"{CONFIG}/config.json", "--apply"],
    ], "apply_args"
    configure, = pod["initContainers"]
    sync, = pod["containers"]
    common = {"name", "image", "securityContext", "resources", "volumeMounts"}
    assert configure.keys() == common | {"command"}, "configure_fields"
    assert sync.keys() == common | {"args", "env"} and sync["name"] == "sync", "sync_fields"
    command = configure["command"]
    assert (len(command) == 4 and command[:3] == ["/usr/bin/perl", "-MJSON::PP", "-e"]
            and isinstance(command[3], str) and command[3].strip()), "configure_command"
    source = yaml.safe_load(SOURCE_CRONJOB.read_text(encoding="utf-8"))
    source_pod = source["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    assert command == source_pod["initContainers"][0]["command"], "configure_command"
    assert sync["env"] == [{"name": "TMPDIR", "value": "/scratch/media"}], "sync_env"
    for container in (configure, sync):
        assert container["image"] == IMAGE, "pinned_image"
        assert same_yaml(container["securityContext"], {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        }), "container_restrictions"
    assert configure["resources"] == {
        "requests": {"cpu": "10m", "memory": "16Mi"},
        "limits": {"cpu": "100m", "memory": "64Mi"},
    }, "configure_resources"
    assert sync["resources"] == {
        "requests": {"cpu": "250m", "memory": "256Mi", "ephemeral-storage": "1536Mi"},
        "limits": {"cpu": "1", "memory": "1Gi", "ephemeral-storage": "2Gi"},
    }, "sync_resources"

    assert same_yaml(configure["volumeMounts"], [
        {"name": "ids", "mountPath": "/ids", "readOnly": True},
        {"name": "config", "mountPath": CONFIG},
    ]), "configure_mounts"
    assert same_yaml(sync["volumeMounts"], [
        {"name": "config", "mountPath": CONFIG, "readOnly": True},
        {"name": "credentials", "mountPath": CREDENTIALS, "readOnly": True},
        {"name": "scratch", "mountPath": "/scratch"},
        {"name": "journal", "mountPath": JOURNAL_DIR},
    ]), "sync_mounts"
    volumes = {v["name"]: {k: val for k, val in v.items() if k != "name"} for v in pod["volumes"]}
    assert len(pod["volumes"]) == 5 and volumes.keys() == {
        "ids", "config", "credentials", "scratch", "journal",
    }, "volumes"
    assert same_yaml(volumes["journal"], {
        "persistentVolumeClaim": {"claimName": JOURNAL_CLAIM},
    }), "journal_volume"
    assert volumes["config"] == {"emptyDir": {"medium": "Memory", "sizeLimit": "1Mi"}}, "config_volume"
    assert volumes["scratch"] == {"emptyDir": {"sizeLimit": "1536Mi"}}, "scratch_volume"
    check_secret(volumes["ids"], ("user_id_a", "user_id_b", "send_album_id_a", "send_album_id_b"))
    check_secret(volumes["credentials"], ("a", "b"))


def check_policy(spec):
    assert spec.keys() == {"podSelector", "policyTypes", "ingress", "egress"}, "policy_fields"
    assert spec["podSelector"] == {"matchLabels": SYNC_LABELS}, "policy_pod_selector"
    assert spec["policyTypes"] == ["Ingress", "Egress"] and spec["ingress"] == [], "deny_ingress"
    assert same_yaml(spec["egress"], [
        {
            "to": [{
                "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "immich"}},
                "podSelector": {"matchLabels": SERVER_LABELS},
            }],
            "ports": [{"protocol": "TCP", "port": 2283}],
        },
        {
            "to": [{
                "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
            }],
            "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}],
        },
    ]), "policy_egress"


def main():
    if not __debug__:
        return "unoptimized_python"
    if len(sys.argv) != 3:
        return "arguments"
    try:
        before, after = map(index, sys.argv[1:])
        assert CRONJOB in before and before[CRONJOB]["spec"]["suspend"] is True, "baseline_cronjob"
        assert all(k in after and same_yaml(after[k], v) for k, v in before.items()
                   if k != CRONJOB), "unchanged_resources"
        assert after.keys() - before.keys() == {JOURNAL_PVC}, "new_resources"
        assert same_yaml(after[JOURNAL_PVC], {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": {
                "namespace": "immich",
                "name": JOURNAL_CLAIM,
                "annotations": {"argocd.argoproj.io/sync-options": "Prune=false,Delete=false"},
            },
            "spec": {
                "accessModes": ["ReadWriteOnce"],
                "storageClassName": "nfs",
                "volumeMode": "Filesystem",
                "resources": {"requests": {"storage": "1Gi"}},
            },
        }), "journal_claim"
        for key in (CRONJOB, POLICY):
            resource = after[key]
            assert resource.keys() == {"apiVersion", "kind", "metadata", "spec"} and (
                resource["metadata"] == {"namespace": "immich", "name": NAME}
            ), "resource_envelope"
        assert after[SERVER]["spec"]["selector"] == SERVER_LABELS, "server_service_selector"
        check_cronjob(after[CRONJOB]["spec"])
        check_policy(after[POLICY]["spec"])
    except AssertionError as error:
        return error.args[0]
    except (OSError, ValueError, RecursionError, yaml.YAMLError):
        return "read_render"
    except (AttributeError, KeyError, TypeError):
        return "render_structure"


if __name__ == "__main__":
    sys.exit(main())
