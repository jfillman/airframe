"""function-rollout-watcher: the RolloutWatch composition's only step.

The airframe-application chart renders an app's Argo Rollout directly (Argo CD
applies it, Crossplane never composes it) and, next to it, a RolloutWatch XR
with the same name and namespace. For each reconcile this function:
  1. Asks for the live Rollout as a required resource (match_name = the XR's
     appName, same namespace) and reads its observed status.phase.
  2. Records the phase in status.rolloutPhase, and emits an event when it
     changes.

It composes nothing, and runs on the cluster that hosts the Rollout.

Struct-like protobuf fields are read with [] (see safe_get), as in Crossplane's
Python function guide.
"""

import grpc
from crossplane.function import logging, request, response
from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from crossplane.function.proto.v1 import run_function_pb2_grpc as grpcv1

DEGRADED_PHASES = {"Degraded", "Error"}
ROLLOUT_REQUIREMENT_NAME = "rollout"


def safe_get(d, *keys, default=None):
    """Nested [] access that tolerates missing keys/None on Struct-like or dict objects.

    ValueError is included deliberately: the underlying protobuf Struct/Value
    wrapper raises "ValueError: Value not set" (not KeyError) when reading a
    field that exists in the schema but hasn't been populated yet — e.g. on
    an XR's very first reconcile, before it has any status. Treat that the same
    as "missing" rather than crashing.
    """
    cur = d
    for k in keys:
        try:
            cur = cur[k]
        except (KeyError, TypeError, IndexError, ValueError):
            return default
    return cur


class FunctionRunner(grpcv1.FunctionRunnerService):
    """A FunctionRunner handles gRPC RunFunctionRequests."""

    def __init__(self):
        """Create the runner with a structured logger."""
        self.log = logging.get_logger()

    async def RunFunction(
        self, req: fnv1.RunFunctionRequest, _: grpc.aio.ServicerContext
    ) -> fnv1.RunFunctionResponse:
        """Report the watched Rollout's phase for one RolloutWatch reconcile."""
        log = self.log.bind(tag=req.meta.tag)
        rsp = response.to(req)

        xr = req.observed.composite.resource
        xr_name = safe_get(xr, "metadata", "name")
        xr_namespace = safe_get(xr, "metadata", "namespace")
        app_name = safe_get(xr, "spec", "appName") or xr_name

        # The chart renders the Rollout with the same name and namespace as this
        # XR. Declare the requirement on every reconcile: Crossplane calls the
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
        rollout = request.get_required_resource(req, ROLLOUT_REQUIREMENT_NAME)
        phase = safe_get(rollout, "status", "phase") if rollout else None

        # Only the key this function owns, never the whole status: it also holds
        # Crossplane's conditions. An unknown phase keeps the last one.
        previous = safe_get(xr, "status", "rolloutPhase")
        current = phase or previous
        status = {"rolloutPhase": current} if current else {}

        # An event only when the observed phase changes (and on the first
        # observation); one per reconcile would bury the Warnings.
        if phase and phase != previous:
            emit = response.warning if phase in DEGRADED_PHASES else response.normal
            emit(rsp, f"Rollout {xr_name} observed phase={phase}")
        log.info("watched rollout", xr=xr_name, phase=phase)

        rsp.desired.composite.resource.update({"status": status})
        # Nothing is composed, so say so: the XR is Ready once it has been reconciled.
        rsp.desired.composite.ready = fnv1.READY_TRUE

        return rsp
