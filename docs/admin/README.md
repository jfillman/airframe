# Airframe: admin guide

Documentation for people **running** this catalog — understanding the composition
graph, the plumbing each XRD talks to, and why it's built the way it is. If you're
an application developer using an already-running catalog, see
[../user/](../user/) instead.

## Start here

| Doc | Read this when... |
|---|---|
| [architecture.md](architecture.md) | You want the current-state system overview: every XRD's inputs/outputs, the composition graph, tiering, and the plumbing underneath. |
| [governance.md](governance.md) | You are an architect or security reviewer asking where a policy is enforced, or a platform engineer turning one into catalog code: who owns which decision, the enforcement ladder from XRD schema to management policies, what is enforced today versus convention, and how a policy change ships. |
| [api-versioning.md](api-versioning.md) | You are changing an XRD's schema or adding a version: what v1alpha1 promises, which changes are breaking, how a new version ships without a conversion webhook, and the constraints every kind carries. |
| [cloud-credentials.md](cloud-credentials.md) | You are creating or rotating the cloud identities behind the cloud targets: the Crossplane provider identity versus the Glidepath deployer in AWS and Azure, the exact IAM policy or Azure role each gets, where each secret lives, who can read it, and what each one can and cannot do. |
| [agent.md](agent.md) | You are pinning an Autopilot agent definition or reviewing one: what the `Agent` XR pins, what admission and Clearance each refuse, how the two Backstage templates make a pin, and what to check when Clearance did not load it. |
| [agentrun.md](agentrun.md) | You are installing or reviewing Autopilot's `AgentRun`: what a run gets, the guardrails (hard deadline, immutable spec, fail closed, confined provider), the lifecycle, and what a cluster needs before runs can land there. |
| [known-gaps.md](known-gaps.md) | You want what is still wrong or unproven in the catalog today: each open gap, its evidence and the proposed direction. |

The full design history and open decisions live in `hangar`'s own
[`docs/service-catalog-design.md`](https://github.com/jfillman/hangar/blob/main/docs/service-catalog-design.md)
and [`docs/gitops-strategy.md`](https://github.com/jfillman/hangar/blob/main/docs/gitops-strategy.md) — this repo's
`architecture.md` is the as-built distillation of those, kept in sync with what's
actually in `xrds/` and `compositions/`, not the running design log.

## Illustrated version

The same architecture, as a fully illustrated interactive reference with worked
diagrams:
**[Airframe Service Catalog](https://claude.ai/artifact/TBhiiN1TPjAbiwTTcctnK2)**
