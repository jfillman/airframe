"""function-rollout-watcher: the RolloutWatch composition's only step.

The airframe-application chart renders an app's Argo Rollout directly (Argo CD
applies it, Crossplane never composes it) and, next to it, a RolloutWatch XR
with the same name and namespace. For each reconcile this function:
  1. Asks for the live Rollout as a required resource (match_name = the XR's
     appName, same namespace) and reads its observed status.phase and
     status.currentPodHash.
  2. The first time the Rollout is Degraded or Error on a revision it has not
     handled yet, composes a batch/v1 Job that hands the investigation to
     HolmesGPT (functions/diagnosis-holmes-dispatch), and records the
     revision, Job name and time in the XR's status.

It runs on the cluster that hosts the Rollout. The GitOps and source repo
coordinates are derived from spec.appName/cluster/env the same way
ApplicationEnvironment lays out the repos (resolve_gitops_config,
resolve_src_config); the GitHub owner comes from this cluster's registry record.

Struct-like protobuf fields are read with [] (see safe_get) and desired
resources are written with .update(dict), as in Crossplane's Python function
guide.
"""

import datetime

import grpc
from crossplane.function import logging, request, response
from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from crossplane.function.proto.v1 import run_function_pb2_grpc as grpcv1

DEGRADED_PHASES = {"Degraded", "Error"}
ROLLOUT_REQUIREMENT_NAME = "rollout"

# The GitHub owner the app's repos live under. No default: it is the fleet's
# scm.owner, read from this cluster's registry record (crossplane-system ConfigMap
# named after spec.cluster, rendered by Airframe's cluster-registry chart as
# data.scmOwner). The Composition's function input (cfg.gitopsOwner) still wins
# when set, for a fleet that wants to pin it there instead. Neither: no diagnosis
# is dispatched and the XR says why (see RunFunction), rather than opening PRs
# against a guessed owner.
REGISTRY_REQUIREMENT_NAME = "cluster-registry-entry"


def safe_get(d, *keys, default=None):
    """Nested [] access that tolerates missing keys/None on Struct-like or dict objects.

    ValueError is included deliberately: the underlying protobuf Struct/Value
    wrapper raises "ValueError: Value not set" (not KeyError) when reading a
    field that exists in the schema but hasn't been populated yet — e.g. on
    an XR's very first reconcile, before any composed resource has real
    observed status. Treat that the same as "missing" rather than crashing.
    """
    cur = d
    for k in keys:
        try:
            cur = cur[k]
        except (KeyError, TypeError, IndexError, ValueError):
            return default
    return cur


def resolve_gitops_config(app_name, cluster, env, cfg, registry_owner=""):
    """Return the GitOps manifest-repo coordinates for app_name.

    The same layout ApplicationEnvironment writes: repo gitops-<appName>, base
    branch main (cfg.gitopsBaseBranch overrides it), manifest
    <cluster>/<env>/values.yaml. The owner is cfg.gitopsOwner when set,
    otherwise the cluster registry's scmOwner.
    """
    owner = safe_get(cfg, "gitopsOwner", default="") or registry_owner
    return {
        "owner": owner,
        "repo": f"gitops-{app_name}",
        "base_branch": safe_get(cfg, "gitopsBaseBranch", default="main"),
        "manifest_path": f"{cluster}/{env}/values.yaml",
    }


def resolve_src_config(app_name, gitops):
    """Return the app's source repo coordinates.

    Same owner and base branch as the GitOps repo, repo named after the app,
    source at the repo root.
    """
    return {
        "owner": gitops["owner"],
        "repo": app_name,
        "base_branch": gitops["base_branch"],
        "path": "",
    }


def build_diagnosis_service_account():
    """The `diagnosis-dispatch` ServiceAccount the diagnosis Job runs as.

    Composed on every reconcile, not only when a Job is dispatched, so it
    already exists when one is. It carries no RBAC grants: the Job only makes
    an HTTP call (see build_diagnosis_job).
    """
    return {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": {"name": "diagnosis-dispatch"},
    }


# How long after dispatching a diagnosis Job we keep declaring it even if it is not
# (yet) in req.observed.resources. Crossplane prunes a composed resource the instant a
# function stops declaring it, so a lagging observed read right after dispatch must not
# delete a live Job.
DISPATCH_GRACE_SECONDS = 120


def observed_job_owner(req, job_key):
    """Return GITOPS_OWNER of an already-composed diagnosis Job.

    Re-declaring the Job without the registry at hand (a transient read gap) then
    reproduces the identical, immutable spec rather than an empty owner.
    """
    observed = req.observed.resources
    job = observed[job_key].resource if job_key in observed else None
    for c in safe_get(job, "spec", "template", "spec", "containers", default=[]) or []:
        for e in safe_get(c, "env", default=[]) or []:
            if safe_get(e, "name") == "GITOPS_OWNER":
                return safe_get(e, "value", default="") or ""
    return ""


def recently_dispatched(prev_status, now=None):
    """True if the last diagnosis Job was dispatched within DISPATCH_GRACE_SECONDS."""
    stamp = safe_get(prev_status, "lastDiagnosisTime")
    if not stamp:
        return False
    try:
        dispatched = datetime.datetime.fromisoformat(str(stamp))
    except ValueError:
        return False
    now = now or datetime.datetime.now(datetime.UTC)
    if dispatched.tzinfo is None:
        dispatched = dispatched.replace(tzinfo=datetime.UTC)
    return (now - dispatched).total_seconds() < DISPATCH_GRACE_SECONDS


def build_diagnosis_job(  # noqa: PLR0913 - a flat builder over the resolved config
    job_name, xr_namespace, diagnosis_image, xr_name, gitops, src, notifications
):
    """The diagnosis Job: a plain batch/v1 Job, composed directly for the namespaced XR.

    The Job makes one HTTP call to the cluster's HolmesGPT service
    (diagnosis-holmes-dispatch/dispatch.py). It holds no model or GitHub
    credentials (Holmes has its own) and its ServiceAccount has no RBAC grants.

    notifications is the XR's spec.notifications, resolved by the caller; only
    a "slack" key ({"channel": str}) is used. The webhook URL is a credential, so
    it is never a plain value: it comes from the notify-secrets Secret, which the
    chart's notify-external-secret.yaml syncs when notifications.slack.enabled is
    set. The secretKeyRef is optional, so a Secret that has not synced yet does
    not stop the Job; notify.py then logs that Slack was skipped.
    """
    env = [
        {"name": "ROLLOUT_NAME", "value": xr_name},
        {"name": "ROLLOUT_NAMESPACE", "value": xr_namespace},
        {"name": "GITOPS_OWNER", "value": gitops["owner"]},
        {"name": "GITOPS_REPO", "value": gitops["repo"]},
        {"name": "GITOPS_BASE_BRANCH", "value": gitops["base_branch"]},
        {"name": "GITOPS_MANIFEST_PATH", "value": gitops["manifest_path"]},
        {"name": "SRC_OWNER", "value": src["owner"]},
        {"name": "SRC_REPO", "value": src["repo"]},
        {"name": "SRC_BASE_BRANCH", "value": src["base_branch"]},
        {"name": "SRC_PATH", "value": src["path"]},
    ]
    slack = safe_get(notifications, "slack")
    if slack:
        env.append({"name": "NOTIFY_SLACK_ENABLED", "value": "true"})
        env.append(
            {
                "name": "NOTIFY_SLACK_CHANNEL",
                "value": safe_get(slack, "channel", default=""),
            }
        )
        env.append(
            {
                "name": "SLACK_WEBHOOK_URL",
                "valueFrom": {
                    "secretKeyRef": {
                        "name": "notify-secrets",
                        "key": "slack-webhook-url",
                        "optional": True,
                    }
                },
            }
        )
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": job_name},
        # Deliberately no metadata.namespace: Crossplane uses the XR's own
        # namespace for composed resources of a namespaced XR regardless of
        # what a template/function sets here.
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": 900,
            "template": {
                "metadata": {"labels": {"app": "diagnosis-holmes-dispatch"}},
                "spec": {
                    "serviceAccountName": "diagnosis-dispatch",
                    "restartPolicy": "Never",
                    "containers": [
                        {
                            "name": "diagnosis-holmes-dispatch",
                            "image": diagnosis_image,
                            # The image is pinned by tag in the Composition's
                            # diagnosisJobImage, so a cached copy is the same image.
                            "imagePullPolicy": "IfNotPresent",
                            "env": env,
                            "resources": {
                                "requests": {"cpu": "50m", "memory": "64Mi"},
                                "limits": {"cpu": "200m", "memory": "128Mi"},
                            },
                        }
                    ],
                },
            },
        },
    }


class FunctionRunner(grpcv1.FunctionRunnerService):
    """A FunctionRunner handles gRPC RunFunctionRequests."""

    def __init__(self):
        """Create the runner with a structured logger."""
        self.log = logging.get_logger()

    async def RunFunction(  # noqa: PLR0915 - one linear request->response pipeline; splitting it would scatter shared state
        self, req: fnv1.RunFunctionRequest, _: grpc.aio.ServicerContext
    ) -> fnv1.RunFunctionResponse:
        """Compose the diagnosis Job and status for one RolloutWatch reconcile."""
        log = self.log.bind(tag=req.meta.tag)
        rsp = response.to(req)

        xr = req.observed.composite.resource
        xr_name = safe_get(xr, "metadata", "name")
        xr_namespace = safe_get(xr, "metadata", "namespace")
        spec = safe_get(xr, "spec", default={}) or {}
        app_name = safe_get(spec, "appName") or xr_name
        cluster = safe_get(spec, "cluster", default="")
        env = safe_get(spec, "env", default="")

        cfg = req.input if req.input else {}
        diagnosis_image = safe_get(
            cfg, "diagnosisJobImage", default="diagnosis-job:latest"
        )

        # Always compose the diagnosis Job's ServiceAccount (see
        # build_diagnosis_service_account). Marked ready explicitly: a
        # ServiceAccount has no Ready condition, so otherwise the XR would stay
        # Ready=False ("Unready resources: diagnosis-dispatch-sa") and Argo CD
        # would show the app's Application as Progressing.
        rsp.desired.resources["diagnosis-dispatch-sa"].resource.update(
            build_diagnosis_service_account()
        )
        rsp.desired.resources["diagnosis-dispatch-sa"].ready = fnv1.READY_TRUE

        # --- The live Rollout ---
        # The chart renders it with the same name and namespace as this XR.
        # Declare the requirement on every reconcile: Crossplane calls the
        # function again until the requirements stop changing, and on the first
        # call the Rollout is not in the request yet, so phase is None.
        response.require_resources(
            rsp,
            ROLLOUT_REQUIREMENT_NAME,
            api_version="argoproj.io/v1alpha1",
            kind="Rollout",
            match_name=app_name,
            namespace=xr_namespace,
        )
        observed_rollout = request.get_required_resource(req, ROLLOUT_REQUIREMENT_NAME)
        phase = (
            safe_get(observed_rollout, "status", "phase") if observed_rollout else None
        )
        revision = (
            safe_get(observed_rollout, "status", "currentPodHash")
            if observed_rollout
            else None
        )

        # The fleet's GitHub owner, from this cluster's registry record
        # (see REGISTRY_REQUIREMENT_NAME).
        registry_owner = ""
        if cluster:
            response.require_resources(
                rsp,
                REGISTRY_REQUIREMENT_NAME,
                api_version="v1",
                kind="ConfigMap",
                match_name=cluster,
                namespace="crossplane-system",
            )
            registry_cm = request.get_required_resource(req, REGISTRY_REQUIREMENT_NAME)
            registry_owner = safe_get(registry_cm, "data", "scmOwner", default="") or ""

        prev_status = safe_get(xr, "status", default={}) or {}
        last_handled_revision = safe_get(prev_status, "lastDiagnosisRevision")

        # Carry forward only the keys this function owns, never
        # dict(prev_status): the Struct also holds Crossplane's conditions, and
        # materializing it reads every nested field, so a JSON null in a
        # condition raises "ValueError: Value not set" outside safe_get.
        new_status = {
            k: v
            for k, v in {
                "rolloutPhase": safe_get(prev_status, "rolloutPhase"),
                "lastDiagnosisRevision": last_handled_revision,
                "lastDiagnosisJob": safe_get(prev_status, "lastDiagnosisJob"),
                "lastDiagnosisTime": safe_get(prev_status, "lastDiagnosisTime"),
            }.items()
            if v is not None
        }
        # A Normal event only when the observed phase changes (and on the first
        # observation). One per reconcile buries the Warning events for
        # dispatches under thousands of identical ones.
        phase_changed = bool(phase) and phase != safe_get(prev_status, "rolloutPhase")
        if phase:
            new_status["rolloutPhase"] = phase

        owner_known = bool(safe_get(cfg, "gitopsOwner", default="") or registry_owner)
        new_degraded = (
            phase in DEGRADED_PHASES and revision and revision != last_handled_revision
        )
        if new_degraded and not owner_known:
            # No GitHub owner (no registry record for spec.cluster yet, or it lacks
            # scmOwner): dispatching would open PRs against a guessed owner. Wait;
            # lastDiagnosisRevision stays unset, so the next reconcile that has the
            # owner dispatches.
            response.warning(
                rsp,
                f"Rollout {xr_name} is {phase}, but no diagnosis was dispatched: "
                f"cluster registry record {cluster!r} has no scmOwner "
                "(add scm.owner to the hub's clusters.yaml)",
            )
        elif new_degraded:
            job_name = f"diagnosis-{app_name}-{revision}"[:63]
            gitops = resolve_gitops_config(app_name, cluster, env, cfg, registry_owner)
            src = resolve_src_config(app_name, gitops)
            notifications = safe_get(spec, "notifications", default={}) or {}
            job_manifest = build_diagnosis_job(
                job_name,
                xr_namespace,
                diagnosis_image,
                app_name,
                gitops,
                src,
                notifications,
            )
            rsp.desired.resources[f"diagnosis-job-{revision}"].resource.update(
                job_manifest
            )
            # Ready=True: the Job is an artifact of the watcher, not a dependency of
            # it. A finished or failed Job never gains a Ready condition, so without
            # this the XR's Ready sticks at False ("Unready resources:
            # diagnosis-job-...") for as long as the Rollout is Degraded.
            rsp.desired.resources[f"diagnosis-job-{revision}"].ready = fnv1.READY_TRUE
            new_status["lastDiagnosisRevision"] = revision
            new_status["lastDiagnosisJob"] = job_name
            new_status["lastDiagnosisTime"] = datetime.datetime.now(
                datetime.UTC
            ).isoformat()
            response.warning(
                rsp,
                f"Rollout {xr_name} is {phase}; dispatched diagnosis Job {job_name}",
            )
            log.info(
                "dispatched diagnosis job", job=job_name, revision=revision, phase=phase
            )
        elif phase and phase not in DEGRADED_PHASES:
            # Recovered (or never degraded). Stop declaring the prior
            # diagnosis Job, so Crossplane prunes it, and clear the tracking
            # fields so a later degradation, even back to this same revision,
            # dispatches a fresh diagnosis.
            if last_handled_revision or safe_get(prev_status, "lastDiagnosisJob"):
                new_status.pop("lastDiagnosisRevision", None)
                new_status.pop("lastDiagnosisJob", None)
                new_status.pop("lastDiagnosisTime", None)
                log.info(
                    "rollout recovered, clearing diagnosis tracking",
                    xr=xr_name,
                    phase=phase,
                )
            if phase_changed:
                response.normal(rsp, f"Rollout {xr_name} observed phase={phase}")
            log.info("watched rollout", xr=xr_name, phase=phase)
        else:
            # Still degraded on the same already-diagnosed revision, or the
            # Rollout's phase isn't known yet this reconcile (extra-resources
            # requirement not resolved yet - phase is falsy). Keep declaring an
            # already-dispatched Job every reconcile: a native composed resource is
            # pruned by Crossplane the instant a function stops including its key in
            # the response, and there is no "Observe/Create only" management policy
            # for it like the old provider-kubernetes Object wrapper had.
            #
            # Declare the FULL Job (rebuilt from the same inputs, so identical to
            # what was created), never a spec-less identity. Crossplane applies
            # composed resources with server-side apply under one field manager, and
            # SSA removes any field that manager owned but omits from a later apply,
            # so a spec-less declaration strips spec.template and the apiserver
            # rejects every reconcile ("spec.template.spec.containers: Required
            # value"). Re-applying identical values is a no-op even though
            # Job.spec.template is immutable.
            #
            # ONLY when that Job actually exists (observed) or was dispatched
            # moments ago. Re-declaring one that has since been removed
            # (ttlSecondsAfterFinished, GC, manual cleanup) would recreate it and
            # re-run the diagnosis; not re-declaring it is harmless: the revision was
            # already diagnosed, so nothing re-dispatches.
            job_key = f"diagnosis-job-{last_handled_revision}"
            job_is_live = job_key in req.observed.resources
            if (
                last_handled_revision
                and safe_get(prev_status, "lastDiagnosisJob")
                and (job_is_live or recently_dispatched(prev_status))
            ):
                gitops = resolve_gitops_config(
                    app_name,
                    cluster,
                    env,
                    cfg,
                    registry_owner or observed_job_owner(req, job_key),
                )
                src = resolve_src_config(app_name, gitops)
                notifications = safe_get(spec, "notifications", default={}) or {}
                rsp.desired.resources[job_key].resource.update(
                    build_diagnosis_job(
                        safe_get(prev_status, "lastDiagnosisJob"),
                        xr_namespace,
                        diagnosis_image,
                        app_name,
                        gitops,
                        src,
                        notifications,
                    )
                )
                rsp.desired.resources[job_key].ready = fnv1.READY_TRUE
            if phase_changed:
                response.normal(rsp, f"Rollout {xr_name} observed phase={phase}")
            log.info("watched rollout", xr=xr_name, phase=phase)

        rsp.desired.composite.resource.update({"status": new_status})

        return rsp
