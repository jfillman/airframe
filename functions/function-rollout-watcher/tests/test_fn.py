"""Behavioural tests for the RolloutWatch function."""

import unittest

from crossplane.function import logging, resource
from crossplane.function.proto.v1 import run_function_pb2 as fnv1

from function import fn


def make_req(phase, *, last_phase=None):
    """Build a request; phase=None leaves the Rollout out of the request."""
    xr = {
        "apiVersion": "catalog.hangar.io/v1alpha1",
        "kind": "RolloutWatch",
        "metadata": {"name": "baggage-api", "namespace": "app-baggage-api-staging"},
        "spec": {"appName": "baggage-api", "cluster": "example-prod", "env": "staging"},
        "status": {"rolloutPhase": last_phase} if last_phase else {},
    }
    req = fnv1.RunFunctionRequest(
        observed=fnv1.State(
            composite=fnv1.Resource(resource=resource.dict_to_struct(xr))
        )
    )
    if phase:
        rollout = {
            "apiVersion": "argoproj.io/v1alpha1",
            "kind": "Rollout",
            "metadata": {"name": "baggage-api"},
            "status": {"phase": phase, "currentPodHash": "7466d56885"},
        }
        req.required_resources[fn.ROLLOUT_REQUIREMENT_NAME].CopyFrom(
            fnv1.Resources(
                items=[fnv1.Resource(resource=resource.dict_to_struct(rollout))]
            )
        )
    return req


class TestRolloutWatch(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        logging.configure(level=logging.Level.DISABLED)
        self.runner = fn.FunctionRunner()

    async def run_fn(self, req):
        return await self.runner.RunFunction(req, None)

    def status(self, rsp):
        return resource.struct_to_dict(rsp.desired.composite.resource)["status"]

    def events(self, rsp):
        return [(r.severity, r.message) for r in rsp.results]

    async def test_requires_the_live_rollout(self) -> None:
        rsp = await self.run_fn(make_req(None))
        selector = rsp.requirements.resources[fn.ROLLOUT_REQUIREMENT_NAME]
        self.assertEqual(selector.kind, "Rollout")
        self.assertEqual(selector.match_name, "baggage-api")
        self.assertEqual(selector.namespace, "app-baggage-api-staging")

    async def test_composes_nothing_and_is_ready(self) -> None:
        for phase in (None, "Healthy", "Degraded"):
            rsp = await self.run_fn(make_req(phase))
            self.assertEqual(len(rsp.desired.resources), 0)
            self.assertEqual(rsp.desired.composite.ready, fnv1.READY_TRUE)

    async def test_unknown_phase_keeps_the_last_one(self) -> None:
        rsp = await self.run_fn(make_req(None, last_phase="Healthy"))
        self.assertEqual(self.status(rsp), {"rolloutPhase": "Healthy"})
        self.assertEqual(self.events(rsp), [])
        rsp = await self.run_fn(make_req(None))
        self.assertEqual(self.status(rsp), {})

    async def test_event_only_when_the_phase_changes(self) -> None:
        rsp = await self.run_fn(make_req("Healthy", last_phase="Progressing"))
        self.assertEqual(
            self.events(rsp),
            [(fnv1.SEVERITY_NORMAL, "Rollout baggage-api observed phase=Healthy")],
        )
        self.assertEqual(self.status(rsp), {"rolloutPhase": "Healthy"})
        for phase in ("Healthy", "Degraded"):
            rsp = await self.run_fn(make_req(phase, last_phase=phase))
            self.assertEqual(self.events(rsp), [])

    async def test_degraded_and_error_are_warnings(self) -> None:
        for phase in ("Degraded", "Error"):
            rsp = await self.run_fn(make_req(phase, last_phase="Progressing"))
            self.assertEqual(
                self.events(rsp),
                [
                    (
                        fnv1.SEVERITY_WARNING,
                        f"Rollout baggage-api observed phase={phase}",
                    )
                ],
            )


if __name__ == "__main__":
    unittest.main()
