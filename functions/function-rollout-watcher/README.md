# function-rollout-watcher

A Crossplane composition function (Python), the only pipeline step of the
`RolloutWatch` composition ([`../../xrds/rolloutwatch.yaml`](../../xrds/rolloutwatch.yaml),
[`../../compositions/rolloutwatch`](../../compositions/rolloutwatch)).

The `airframe-application` chart renders an app's Argo `Rollout` and, next to
it, a `RolloutWatch` XR with the same name and namespace. On each reconcile the
function:

1. Asks for the live `Rollout` as a required resource (matched by name and
   namespace) and reads its observed `status.phase`.
2. Records it in `status.rolloutPhase`. While the phase is not known, the last
   one is kept.
3. Emits an event when the phase changes: `Warning` for `Degraded` or `Error`,
   `Normal` otherwise.

It composes nothing and marks the XR Ready itself. The Rollout is only read.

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
