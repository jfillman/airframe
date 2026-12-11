# function-rollout-watcher

A Crossplane composition function (Python), the only pipeline step of the
`RolloutWatch` composition ([`../../xrds/rolloutwatch.yaml`](../../xrds/rolloutwatch.yaml),
[`../../compositions/rolloutwatch`](../../compositions/rolloutwatch)).

The `airframe-application` chart renders an app's Argo `Rollout` and, next to
it, a `RolloutWatch` XR with the same name and namespace. On each reconcile the
function:

1. Asks for the live `Rollout` as a required resource (matched by name and
   namespace) and reads its observed `status.phase` and `status.currentPodHash`.
2. The first time the Rollout is `Degraded` or `Error` on a revision it has not
   handled, composes a diagnosis `Job` (see
   [`../diagnosis-holmes-dispatch`](../diagnosis-holmes-dispatch)) and records
   `status.lastDiagnosisRevision`, `lastDiagnosisJob` and `lastDiagnosisTime`.
   When the Rollout recovers it stops declaring the Job, so Crossplane prunes
   it, and clears those fields.

It also composes the `diagnosis-dispatch` ServiceAccount the Job runs as, with
no RBAC grants. The Rollout itself is only read, never composed.

The GitOps repo (`gitops-<appName>`, manifest `<cluster>/<env>/values.yaml`)
and source repo (`<appName>`) are derived from the XR's spec. The GitHub owner
is the cluster registry record's `scmOwner` (or the Composition input's
`gitopsOwner`); without one, no diagnosis is dispatched and the XR gets a
Warning event saying why.

## Test and lint

```shell
hatch test        # tests/test_fn.py
hatch fmt --check # ruff
```

## Build and release

The repository's `.github/workflows/function-rollout-watcher-ci.yaml` lints,
tests and builds an amd64 and arm64 package on pull requests. On `main` it
pushes `ghcr.io/jfillman/function-rollout-watcher` with a pseudo-version;
run it by hand (`workflow_dispatch`) with a `version` input to push a release
tag. The clusters pin the package version where they install functions.

The nested `.github/` folder and `example/` came with the Crossplane Python
function template and are not used: GitHub only runs workflows from the
repository root, and `example/` still holds the template's sample XR.
