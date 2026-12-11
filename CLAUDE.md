# airframe

Airframe is Hangar's service catalog: Crossplane XRDs (twenty-six kinds in `catalog.hangar.io`), their compositions,
three custom composition functions and the `airframe-application` Helm chart every app environment installs.

Hangar is an internal developer platform: a Crossplane control plane, Argo CD/GitOps delivery, a Backstage portal
(the Tower plugin plus the backstage app), the Glidepath CI/CD engine, Apron (installs it onto clusters), Airframe
(XRDs, compositions and the app chart) and Autopilot (bounded AI agent workloads).

Read `AGENTS.md` and `llms.txt` first; they hold the detailed do/do-not rules and the generated contract. This file
only adds the standing rules and the commands.

## Layout

- `xrds/` the XRDs, each with a `<kind>.meta.yaml` sidecar (outputs, conditions, verify steps).
- `compositions/` one folder per kind; `_shared/` holds pieces symlinked into the application compositions.
- `charts/` `airframe-application` (schema in `values.schema.json`; `values.yaml` is generated) and `cluster-registry`.
- `functions/` the custom functions (`function-dex`, `function-rollout-watcher`, `function-agentrun`, a dispatch helper).
- `contract/` the generated contract bundle and the AppSpec schema; never hand-edit.
- `tools/` generators, validators and tests (`airframe-validate`, `airframe-verify`, `airframe-capabilities`).
- `docs/user/`, `docs/admin/` guides; `examples/` sample XRs.

## Build, test, lint

CI is `.github/workflows/airframe-chart-ci.yaml` (pull requests and pushes to main on chart, XRD, composition and
contract paths; plus `function-dex-ci.yaml` and `function-rollout-watcher-ci.yaml`). It runs, and you should run:

- `helm lint charts/airframe-application` and `charts/airframe-application/tests/run.sh`
- the generators with `--check`: `python3 tools/build-compositions --check`, `python3 tools/gen_airframe_schema.py
  --check --coverage`, `tools/gen_component_outputs.py`, `tools/gen_contract.py`, `tools/gen_appspec_schema.py`,
  `tools/gen_component_agents.py` (regenerate without `--check`; `gen_airframe_schema.py --write-values` for values)
- `python3 tools/test_compositions.py --renderer render-pipeline` (needs the functions running; see the workflow),
  and the other `tools/test_*.py` files the workflow lists (sidecars, xr_validate, appspec_schema, airframe_verify, ...).

## Releases and versioning

A release is a git tag `vX.Y.Z` (latest `v0.3.179`) cut by a human; Apron's `versions.yaml` and each cluster pin the
tag. A tag push builds `ghcr.io/<owner>/airframe-validate:<tag>` (`airframe-validate-image.yaml`). Chart `version`
fields stay `0.3.0`; the tag is the version.

## Rules

- Work from an approved spec (its status line says `approved` and gives the date). If your task does not trace to
  one, or the spec does not answer a question you need answered, stop and ask: open an issue in this repository
  labelled `needs-architect` with the question, what you checked and what you would do if you had to choose.
  Decisions that belong to the owner are labelled `needs-james`.
- One task, one pull request. Branch from `main`, never push to `main`, do not merge your own pull request. Follow
  CONTRIBUTING.md, including the sign-off where it asks for it (`git commit -s`).
- No hardcoded cluster names or GitHub owners in code or config: they are configuration.
- Clearance is a separate product. Use it only through its published images, charts, APIs and clients, at a pinned
  version. Never vendor its code or rely on an unpublished detail. Needing a change there goes to the architect.
- Say what is true: done means demonstrated by the acceptance criteria. Name checks you skipped or that fail, and
  separate what you verified from what you assume.
- This repository is public: no account ids, bucket names, real identifiers or business reasoning in files, commit
  messages, pull request text or issues.

## Gotchas

- GitHub Releases lag the tags: the latest Release is `v0.3.59` while tags reach `v0.3.179`. Use tags.
- Generated files (`values.yaml`, `contract/*`, each `compositions/*/composition.yaml`, built from `templates/` by `tools/build-compositions`) fail CI if hand-edited.
- Argo CD self-heal reverts an in-place edit of a shared XRD or composition; test through a copy (AGENTS.md).
- Humans cut tags; an agent does not tag or push to a shared checkout.
