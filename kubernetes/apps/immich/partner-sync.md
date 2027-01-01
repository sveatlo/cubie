# Immich Partner Sync rollout

The `immich` app includes a NetworkPolicy and a suspended dry-run CronJob. Argo updates the Job template on merge. It does not start a Job or install the separately managed Secret. The job must not have Kubernetes API privileges or mount the Immich library.

The job uses `ghcr.io/sveatlo/immich-partner-sync:0.2.1@sha256:a04cf89d09d4e0729c2ca70a55dadf542639b17425a121b460ef39a23ed24270` ([release source](https://github.com/sveatlo/immich-partner-sync/tree/05a84591b86b41fc8167547836ffd657ecc122df)). Both containers use this digest. The job selects each private album by its configured ID. The albums can have different names; neither needs to be called `Send`.

## Review before merge

From the repository root, run `python3 hack/test-immich-partner-sync.py` with PyYAML and the pinned image and `python:3.12-slim` already in local Docker. It runs on loopback with synthetic config and keys, without pulling images. Expect both route summaries in the rehearsal and no HTTP from the three rejected startup cases. The script prints only case totals on success.

The checker expects a baseline from before partner sync was added. Compare the reviewed commit (`HEAD` below) with `50915b17219ca1b5343c6e1c7425e318fa7bde68`. Use a private temporary directory and copy only tracked `.yaml` manifests. Use an inert domain instead of `hack/render.sh`, which decrypts domain values. This client-side render may fetch the public chart; the Helm wrapper skips only chart values schema validation for the synthetic domain. Do not share the raw renders.

```bash
(
  set -euo pipefail
  umask 077
  APP=kubernetes/apps/immich
  work=$(mktemp -d)
  trap 'rm -rf "$work"' EXIT
  export KUBECONFIG=/dev/null
  export HELM_REGISTRY_CONFIG="$work/registry.json"
  HELM_BIN=$(command -v helm)
  export HELM_BIN
  printf '%s\n' '#!/bin/sh' 'if [ "$1" = template ]; then' \
    '  exec "$HELM_BIN" "$@" --skip-schema-validation' \
    'fi' 'exec "$HELM_BIN" "$@"' > "$work/helm"
  chmod +x "$work/helm"
  render() {
    local ref=$1 label=$2
    mkdir "$work/$label"
    git archive "$ref" "$APP/*.yaml" | tar -xf - -C "$work/$label" --strip-components=3
    python3 - "$work/$label" <<'PY'
from pathlib import Path
import sys

for path in Path(sys.argv[1]).rglob('*.yaml'):
    path.write_text(path.read_text().replace('${DOMAIN_0}', 'example.invalid'))
PY
    if ! kubectl kustomize --enable-helm --helm-command "$work/helm" "$work/$label" \
        > "$work/$label.yaml" 2> "$work/render.stderr"; then
      printf '%s\n' 'Local render failed.' >&2
      return 1
    fi
  }
  render 50915b17219ca1b5343c6e1c7425e318fa7bde68 before
  render HEAD after
  python3 hack/check-immich-partner-sync.py "$work/before.yaml" "$work/after.yaml"
)
```

The checker must accept exactly the two additions and reject changes to existing resources. The rendered init command must match the standalone CronJob command used by the local rehearsal. This check does not establish live policy enforcement.

## Gate A: Prove isolation before installing credentials

- Confirm Argo synced only the reviewed delta and that the CronJob is suspended with no active Jobs, including manual ones. Check the `immich-server` Service, its endpoints and server pod labels, DNS endpoints and labels, and the job label `app.kubernetes.io/name: immich-partner-sync` against the policy.
- Review who can read Secrets, create pods or inspect logs in the shared `immich` namespace. Independently verify each account's dry-run grants: `user.read`, `album.read`, `asset.read`, and nothing else. Never grant `asset.delete`, even for apply.
- Flannel VXLAN alone does not enforce NetworkPolicy. Obtain separate approval for a short-lived credential-free probe pod with the job label and no service-account token. From that pod, verify DNS and HTTP to the intended Service on port `2283`. A controlled off-policy endpoint must be reachable from an otherwise comparable unselected control pod and unreachable from the selected pod. Check overlapping policies (allow rules are additive) and node traffic exceptions. Remove the probe and control pods. If enforcement is not demonstrated, stop before installing keys. Approval for internal HTTP is not approval to bypass isolation.

Record the synced revision, checks and pass/fail results without logs, private addresses, account identifiers or credentials.

## Gate B: One supervised dry-run

Obtain explicit authorization to install the live Secret and to use both accounts for one supervised dry-run. Verify the cluster context and `immich` namespace, each key's grants, and that each binding is to its account's private, owned Send album. Do not change the Secret while any Job is active: the ID and key projections can refresh at different times. Do not print the Secret.

If the reviewed Secret is not already provisioned, the authorized operator applies only its encrypted file. Stop if installation fails.

```bash
APP=kubernetes/apps/immich
KEYS=$APP/config/immich-partner-sync-keys.yaml.sops
hack/apply-secret.sh "$KEYS"
```

Confirm again that the CronJob is suspended and there are no active Jobs, then create one manual Job. `Forbid` does not serialize manual Jobs.

```bash
kubectl -n immich create job partner-sync-check-$(date +%s) --from=cronjob/immich-partner-sync
```

Inspect results privately: raw logs include asset IDs. Require Job completion, one summary for each direction, expected candidate and blocked counts, no skipped routes or errors, no album membership or library changes, and no journal. A candidate has not passed the media checks required for delivery. Record the approvals and the outcome without raw logs or identifiers. Leave scheduling suspended. On failure, stop and inspect before rerunning.

## Gate C: Approve apply and scheduling separately

This rollout adds no PVC, `--apply`, or unsuspension. Before a live apply, rehearse delivery and recovery on isolated disposable accounts. Review the storage and apply changes separately from scheduling.

1. Provision a dedicated durable local POSIX directory owned by UID/GID `65532` with mode `0700`. Verify locks and persistence on the selected node. Use a prebound `1Gi` `ReadWriteOnce` PV/PVC pair with a retained PV, node affinity, empty storage class, `claimRef.namespace: immich`, and Argo `Prune=false,Delete=false` protection. Verify the actual PV/PVC binding, including the claim UID; Argo ignores PVC `spec.volumeName` and `spec.storageClassName`. Do not use NFS or the Immich library.
2. Add `journal_path: /var/lib/immich-partner-sync/delivery.sqlite` to the init-generated JSON and mount the persistent volume at `/var/lib/immich-partner-sync`. Keep the `900`-second upload admission budget and `1200`-second Job deadline. Use separate apply keys: retain the three read grants and add only `asset.download`, `asset.edit.get`, `asset.upload`, `asset.view`, and `albumAsset.delete` to each account. No `asset.delete`.
3. Drill an interrupted apply with an uncertain receipt. Leave scheduling suspended, preserve the original journal and binding, and reconcile the uncertain transfer before retrying. Before restarting an existing installation, reject a missing or empty journal or an unexpected claim UID. If `journal: initialized new delivery history` appears unexpectedly, stop and check for transfers that may already have run. The CLI can initialize an empty journal when it starts new history; do not rely on it to detect loss.
4. Obtain approval for one supervised manual apply. It processes **both entire eligible queues**. Review both inputs before launch. Afterward, verify the recipient copies are independent, sender originals remain in their libraries, and cleanup removed only Send album membership. Keep the rehearsal results, private binding and journal checks, and transfer checks as evidence for the apply decision. Record approval and pass/fail separately from any private evidence.
5. Enable scheduling only with separate approval and a separate PR after supervised apply and recovery checks pass. Unsuspending can start a missed run immediately. Verify no active manual or scheduled Job before that change.

## Rollback

Suspend in Git and confirm reconciliation. Suspension does not stop running Jobs. Do not start manual Jobs during rollback. For urgent containment, revoke the dedicated keys with operator approval, then reconcile any uncertain transfers.

Confirm that all manual and scheduled sync Jobs have finished and their pods have terminated before pruning the NetworkPolicy, taking a quiesced backup, or changing storage. Keep the policy in place while any sync pod is pending, running, or terminating. Removing it can lift egress isolation while a pod still has credentials.

Preserve the journal and bindings. Never retry by replacing the journal, deleting recipient assets, or restoring stale history.

For the initial dry-run rollout, revert only the added CronJob and NetworkPolicy and their Kustomize references through Git. Withdraw the separately managed Secret with separate approval.

## References

- [Cubie ApplicationSet](https://github.com/sveatlo/cubie/blob/f471f9ee1126ef8ed7be8c290fa1dad3179943b0/kubernetes/argocd/applicationset.yaml)
- Kubernetes: [Secret volumes](https://kubernetes.io/docs/concepts/configuration/secret/#using-secrets-as-files-from-a-pod), [NetworkPolicy](https://kubernetes.io/docs/concepts/services-networking/network-policies/), [CronJob scheduling](https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/), [persistent volumes](https://kubernetes.io/docs/concepts/storage/persistent-volumes/)
- [Flannel](https://github.com/flannel-io/flannel/blob/v0.27.4/README.md), [SQLite on network filesystems](https://www.sqlite.org/useovernet.html), [Argo sync options](https://argo-cd.readthedocs.io/en/stable/user-guide/sync-options/)
