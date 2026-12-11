# diagnosis-holmes-dispatch

The diagnosis Job's image. [`../function-rollout-watcher`](../function-rollout-watcher)
composes a `batch/v1` Job running it when an app's Rollout goes `Degraded` or
`Error`. It makes one HTTP call to the cluster's
[HolmesGPT](https://github.com/robusta-dev/holmesgpt) service
(`POST /api/chat`) with an investigation brief, then posts the result to Slack
when the app turned notifications on.

The Job holds no model or GitHub credentials: Holmes has its own, along with its
own Kubernetes and GitHub tools. Holmes investigates and, when it finds a fix,
opens a pull request against the app's GitOps repo or source repo.

A separate Job, not a call from the function, because an investigation takes
minutes and a composition function has to return within a reconcile.

## Environment

Set by `build_diagnosis_job()` in the function's `fn.py`:

```
ROLLOUT_NAME, ROLLOUT_NAMESPACE
GITOPS_OWNER, GITOPS_REPO, GITOPS_BASE_BRANCH, GITOPS_MANIFEST_PATH
SRC_OWNER, SRC_REPO, SRC_BASE_BRANCH, SRC_PATH
NOTIFY_SLACK_ENABLED, NOTIFY_SLACK_CHANNEL, SLACK_WEBHOOK_URL  (only with notifications.slack.enabled)
```

Optional: `HOLMES_URL` (defaults to the in-cluster HolmesGPT Service),
`HOLMES_MODEL` (defaults to Holmes' configured model). `notify.py` also has a
PagerDuty backend that is a stub.

## RBAC

None. The Job's ServiceAccount, `diagnosis-dispatch`, has no grants: the Job
never calls the Kubernetes API.

## Build and push

A plain OCI image, referenced by tag in the RolloutWatch Composition's
`diagnosisJobImage` input. No workflow builds it; it is built and pushed by
hand:

```shell
docker build -t ghcr.io/jfillman/diagnosis-holmes-dispatch:<tag> .
docker push ghcr.io/jfillman/diagnosis-holmes-dispatch:<tag>
```
