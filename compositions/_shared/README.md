# Shared partials for the application compositions

The six application compositions (`nodejsapplication`, `springbootapplication`, `pythonapplication`,
`goapplication`, `lambdafunction`, `azurefunction`) compose the same onboarding resources in the
same way: the dev-cluster registry gate, the SecretStore request committed to the tenants repo, the
TektonCICD child, and the status step that copies the child's conditions. Copies of these drift apart
quietly, so each exists once here.

There is one file per partial here, and each composition's `templates/<step>/<file>` is a
**symlink** to it:

```
_shared/render-github-resources/00-devcluster-gate.yaml   defines $xrName $spec $devCluster $clusterOk $tenantsRepo $scmOwner; the ExtraResources request
_shared/render-github-resources/00-deploy-target.yaml     (the four app stacks) defines $deployTarget and the spec.ecs values
_shared/render-github-resources/00-scaffold-done.yaml     reads the scaffold ledger into $scaffoldDone (see "Scaffold ledger" below)
_shared/render-github-resources/secretstore-xr.yaml       the SecretStore xr-request RepositoryFile
_shared/render-github-resources/tekton-cicd-child.yaml    the TektonCICD child (gitopsRepoUrl only when $hasGitopsRepo)
_shared/render-github-resources/ecs-target-child.yaml     (the four app stacks) the AwsEcsTarget for dev when deployTarget is aws-ecs
_shared/render-github-resources/zz-scaffold-ledger.yaml   writes status.scaffold.done (see "Scaffold ledger" below)
_shared/render-target-resources/00-cloud-identity.yaml    (AwsLambdaTarget, AwsEcsTarget) defines $awsBoundaryArn
                                                          $awsAccountId $saIssuer from the control-plane cluster's
                                                          registry record; the ExtraResources request
_shared/cicd-onboarding-status/status.yaml                DevClusterReady / CicdOnboarded proxy, plus TargetReady when $targetResourceName is set
```

Per-composition differences enter through variables, not copies. Each step directory has a
`00-inputs.yaml` that only defines variables and renders nothing:

```
render-github-resources/00-inputs.yaml     <<- $hasGitopsRepo := true|false >>
cicd-onboarding-status/00-inputs.yaml      <<- $targetResourceName := "aws-lambda-target"|"" >>  <<- $targetKind := "AwsLambdaTarget"|"" >>
```

This works because `tools/build-compositions` concatenates a step's files, in name order, into ONE
Go template: a variable defined in an earlier file is visible in every later file of the same step
(and only that step). `00-inputs.yaml` sorts after `00-devcluster-gate.yaml` and before everything
that consumes it. A missing variable is a template parse error, so a composition that forgets its
inputs fails to render in `tools/test_compositions.py` rather than silently rendering less.

To change a partial: edit it here, run `tools/build-compositions` (CI runs `--check`), then
`tools/test_compositions.py --update` and review the `example/expected/` diff of every composition
that links it. That diff is the behaviour change. To add a partial, add the file here, symlink it from
each composition (`ln -s ../../../_shared/<step>/<file> compositions/<x>/templates/<step>/<file>`),
and give every linking composition whatever inputs it needs.

The symlinks are relative and committed as symlinks; `git`, the builder and the GitHub runner all
read through them. Templates that genuinely differ per stack (`src-repo.yaml`, `cicd-yaml.yaml`,
`gitops-repo.yaml`, `target-child.yaml`) stay per composition.

## Readiness rules (`readiness-context.yaml`)

function-auto-ready decides when a composed resource is ready: it knows the standard kinds (Secret,
ConfigMap, ServiceAccount, Service, Job, Deployment, ...) and otherwise expects a `Ready` condition.
Kinds that have neither (Role, RoleBinding, NetworkPolicy, MongoDBCommunity, RabbitmqCluster, Sloth's
PrometheusServiceLevel) used to be hand-marked in each template with
`gotemplating.fn.crossplane.io/ready`, and every missing or wrong mark was found live (review C7).

`readiness-context.yaml` declares those rules once, as CEL over the observed object keyed
`<group>_<version>_<kind>`, inside a `Context` document. A composition that composes one of these kinds
symlinks the file into its render step (`templates/00-readiness-context.yaml` in the flat layout) and
points its `detect-ready` step at the context:

```yaml
- step: detect-ready
  functionRef: {name: function-auto-ready}
  input:
    apiVersion: autoready.fn.crossplane.io/v1alpha1
    kind: Input
    celHealthCheckCustomizationFrom: "[hangar.io/readiness].rules"
```

The function's `CELHealthcheckCustomizations` feature gate must be on: the clusters' `function-auto-ready`
DeploymentRuntimeConfig passes `--feature-gates=CELHealthcheckCustomizations=true`, and so do the render
tools (`tools/render-pipeline` header, the `compositions` CI job). A rule that errors or returns a
non-boolean counts as not ready and raises a Warning on the XR: loud, never a false Ready. Never add a
`gotemplating.fn.crossplane.io/ready` annotation to a template again; add a rule here and a `ready` case
with an observed fixture to the composition's `example/`.

## Scaffold ledger (`render-github-resources/00-scaffold-done.yaml`, `zz-scaffold-ledger.yaml`)

Review item C4, "scaffold once, reconcile never". Every application composition's GitHub step (and
`infraservice`'s `render-infra-resources`, `applicationenvironment`'s `render-github-resources`) symlinks
both files. A *scaffold* is a `RepositoryFile` whose `managementPolicies` has no `Update`: boilerplate
source, `cicd.yaml`, READMEs, the gitops `values.yaml` - files the platform writes once and the developer
owns afterwards. Before this, every one of them stayed a managed resource for the life of the XR (161 on
kiac-dev, 101 of them scaffolds), observed by provider-github every poll and re-identified by every
composition change to the template.

- `00-scaffold-done.yaml` reads the XR's ledger, `status.scaffold.done`, into `$scaffoldDone`.
- Every scaffold document wraps itself in `<<- if not (has "<its composition-resource-name>" $scaffoldDone) >>`
  ... `<<- end >>` (right before its `apiVersion:`, closing before the next `---`/`else`/branch end).
- `zz-scaffold-ledger.yaml` emits the XR status with `scaffold.done` = observed ledger UNION every scaffold
  `RepositoryFile` observed `Ready=True` this reconcile, sorted and unique, on every reconcile.

Why a ledger: "compose until Ready, then stop" was canaried on 2026-09-23 and looped (stop composing ->
Crossplane deletes the MR -> next reconcile observes nothing -> "brand new" -> create again, ~800 GitHub
calls in 4 minutes). The ledger is the durable memory, declared in each XRD's status schema so the API
server keeps it. A file leaves the render only on the reconcile *after* it entered the ledger, so the
status write always lands before the MR is garbage-collected; with no `Delete` policy the GitHub file
stays. XR recreate or cluster rebuild: ledger empty -> everything composes -> the pinned external-name
adopts the existing file (Observe, no write) -> Ready -> ledgered -> retired. Zero writes, two reconciles,
because every scaffold also sets `overwriteOnCreate: false`: if Create is ever reached against an existing
file, terraform-provider-github refuses instead of committing the template (checked live on kiac-dev
2026-10-17). Until then the gitops README, the infraservice `cicd.yaml` stub, the app `cicd.yaml` and the
AppEnv `values.yaml` still had `true` (the first two also no external-name), and recreating the
skyport-auth/broker InfraServices rewrote `cicd.yaml` and `README.md` in both gitops-infra repos.

The harness enforces it: a create-once `RepositoryFile` named in the case XR's `status.scaffold.done`
must not render, and one that renders must pin its external-name and set `overwriteOnCreate: false`
(`tools/test_compositions.py`), and every composition has `scaffold-ready` /
`scaffold-retired` cases (nodejs also `scaffold-partial`) built from observed-Ready fixtures.

Adding a scaffold file: give it `managementPolicies: ["Create", "Observe", "LateInitialize"]`, a
`setResourceNameAnnotation`, the pinned external-name, `overwriteOnCreate: false`, and the gate line pair. Forgetting the gate is
safe (today's behaviour: composed forever, but also listed in the ledger); forgetting the policy makes
it a managed file that is never retired.
