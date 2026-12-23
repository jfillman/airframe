# cluster-registry

Renders the fleet's `clusters.yaml` into one ConfigMap per cluster (and per alias) in `crossplane-system`. Every Airframe
composition reads them as its cluster gate. The keys each ConfigMap carries are listed at the top of
`templates/configmaps.yaml`; the input format is documented in `values.yaml`.

## scm

The top-level `scm:` block of `clusters.yaml`:

| Key | Required | Rendered as | Meaning |
| --- | --- | --- | --- |
| `scm.owner` | yes, once any cluster is set | `scmOwner` | The GitHub user or organization every app, gitops and tenants repo lives under. |
| `scm.rulesetBypassApps` | no, default `[]` | `rulesetBypassApps` | GitHub App ids that may bypass the ruleset the app compositions create on each app repository. |

`rulesetBypassApps` renders as a comma-separated string (`"123,456"`), empty (`""`) when the list is empty. Each entry must
be a positive integer (the App's numeric id); anything else fails the render.

Which Apps belong in the list: the CI App that pushes to app repos, if there is one. Never a person: every session acts
with the owner's token, so a person's bypass would be every session's bypass.

## Tests

`tests/*.bad.yaml` must fail to render; `tests/clusters.example.golden.yaml` is the byte-for-byte render of
`tests/clusters.example.yaml` (blank lines ignored). Both run in `.github/workflows/airframe-chart-ci.yaml`.
