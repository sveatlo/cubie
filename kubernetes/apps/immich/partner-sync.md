# Immich Partner Sync rollout

The `immich` app includes a NetworkPolicy, a suspended `--apply` CronJob, and a dedicated journal claim. Argo updates the template and creates the claim on merge. It does not run a Job or install the separately managed apply Secret. The job has no Kubernetes API token and does not mount the Immich library.

The job uses `ghcr.io/sveatlo/immich-partner-sync:0.2.1@sha256:a04cf89d09d4e0729c2ca70a55dadf542639b17425a121b460ef39a23ed24270` ([release source](https://github.com/sveatlo/immich-partner-sync/tree/05a84591b86b41fc8167547836ffd657ecc122df)). Both containers use this digest. The job selects each private album by its configured ID. The albums can have different names; neither needs to be called `Send`.

## Review before merge

From the repository root, run `python3 hack/test-immich-partner-sync.py` with PyYAML and the pinned image and `python:3.12-slim` already in local Docker. It runs on loopback with synthetic config and keys, without pulling images. The rehearsal checks both dry-run route summaries, rejection of apply without its journal mount, and initialization and reopening of a journal on a local Docker bind mount. It does not test NFS. The script prints only case totals on success.

Compare the reviewed commit (`HEAD` below) with the suspended dry-run deployment at `00cfa0e937f5824ff5fb38bf9581672cabf9170e`. Use a private temporary directory and copy only tracked `.yaml` manifests. Use an inert domain instead of `hack/render.sh`, which decrypts domain values. This client-side render may fetch the public chart; the Helm wrapper skips only chart values schema validation for the synthetic domain. Do not share the raw renders.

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
  render 00cfa0e937f5824ff5fb38bf9581672cabf9170e before
  render HEAD after
  python3 hack/check-immich-partner-sync.py "$work/before.yaml" "$work/after.yaml"
)
```

The only render changes should be the CronJob and one new PVC. The NetworkPolicy, server, and library storage stay unchanged.

## Before the first real sync

1. Confirm Argo is synced, the CronJob is suspended, and there are no active sync Jobs or pending, running, or terminating sync Pods. Check that the job still targets the expected Immich Service. NetworkPolicy enforcement on Cubie has not been demonstrated; do not rely on the policy to isolate the credentials.
2. Confirm `immich-partner-sync-journal` is Bound to a PV with the `Retain` reclaim policy and a matching claim UID. Record that UID. The claim uses NFS at the operator's direction. [SQLite's NFS guidance](https://www.sqlite.org/useovernet.html) describes failures involving locking and durable writes; rollback-journal mode is not a guarantee. Before exposing credentials, check file permissions, write/sync/remount, and exclusive lock behavior on the actual claim using the job UID/GID `65532:65532`. Test with a disposable probe file, not `delivery.sqlite`. Do not loosen permissions on a shared NFS export to make this work.
3. Create and install a separate Opaque Secret named `immich-partner-sync-apply-keys` in `immich`. Use the same six field names and account/album bindings as the dry-run Secret. Use a new key from each account with `user.read`, `album.read`, `asset.read`, `asset.download`, `asset.edit.get`, `asset.upload`, `asset.view`, and `albumAsset.delete`. Do not grant `asset.delete`. Use the repository's SOPS workflow if storing the Secret in Git. Do not print the keys or change the Secret while any sync Pod is active.
4. Review both private album bindings and both queues. The real Job processes every eligible item in both directions. Set `CUBIE_CONTEXT` to the verified Cubie context. Immediately before launch, check that Argo is on the reviewed revision, the CronJob is suspended with the reviewed apply template, and no sync Job or Pod is active. `Forbid` does not serialize manual Jobs. Allow journal initialization only for the first apply; for every retry, first verify the existing journal is nonempty on the original claim. Create one supervised Job.

   ```bash
   kubectl --context="${CUBIE_CONTEXT:?Set the verified Cubie context}" -n immich \
     create job "partner-sync-apply-$(date +%s)" --from=cronjob/immich-partner-sync
   ```

5. Check both directions: recipient copies are independent, sender originals remain in the library, and cleanup removed only successfully delivered album entries. The first run should initialize the journal on the PVC. Treat subsequent journal errors or unexpected initialization as a stop condition. Preserve the journal and reconcile any uncertain transfers before retrying. Do not publish raw logs.

## Enable scheduling

Keep the schedule suspended until the supervised apply passes and the same journal is present on the same bound claim. Check recovery after an interrupted transfer on disposable accounts before switching on the recurring job. Enable scheduling in a separate PR that rejects a missing or empty journal before each apply. Unsuspending can immediately run a missed schedule; confirm no manual Job is active.

## Rollback

Suspend in Git and confirm reconciliation. Suspension does not stop running Jobs. Do not start manual Jobs during rollback. For urgent containment, revoke the dedicated keys with operator approval, then reconcile any uncertain transfers.

Confirm that all manual and scheduled sync Jobs have finished and their pods have terminated before pruning the NetworkPolicy, taking a quiesced backup, or changing storage. Keep the policy in place while any sync pod is pending, running, or terminating. Removing it can lift egress isolation while a pod still has credentials.

Preserve the journal and bindings. Never retry by replacing the journal, deleting recipient assets, or restoring stale history.

To return to dry-run, restore the dry-run template and its separate Secret reference through Git. Keep the claim and journal. `Retain` and the Argo prune/delete settings do not replace a tested backup.

## References

- [Cubie ApplicationSet](https://github.com/sveatlo/cubie/blob/f471f9ee1126ef8ed7be8c290fa1dad3179943b0/kubernetes/argocd/applicationset.yaml)
- Kubernetes: [Secret volumes](https://kubernetes.io/docs/concepts/configuration/secret/#using-secrets-as-files-from-a-pod), [NetworkPolicy](https://kubernetes.io/docs/concepts/services-networking/network-policies/), [CronJob scheduling](https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/), [persistent volumes](https://kubernetes.io/docs/concepts/storage/persistent-volumes/)
- [Flannel](https://github.com/flannel-io/flannel/blob/v0.27.4/README.md), [SQLite on network filesystems](https://www.sqlite.org/useovernet.html), [Argo sync options](https://argo-cd.readthedocs.io/en/stable/user-guide/sync-options/)
