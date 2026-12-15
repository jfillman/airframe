# function-dex

Crossplane Composition Function (Python). The rendering step of the `Dex`
XRD (`catalog.hangar.io`, see [`../../xrds/dex.yaml`](../../xrds/dex.yaml) /
[`../../compositions/dex`](../../compositions/dex)):

- **`mode: server`** renders the shared Dex OIDC Deployment/Service/ConfigMap/PVC/NetworkPolicy.
  Pure templating - safe to re-render identically every reconcile.
- **`mode: attach`** registers a confidential OAuth2 client for the `client_credentials` grant
  (machine-to-machine, no browser/redirect/interactive login) on an existing shared server, via
  Dex's real gRPC Admin API (`api/v2`, `CreateClient` - vendored proto in
  `function/dex_api.proto`).

## Why a custom function, not pure templating

Every other component in this catalog (Redis, PostgreSQL, RabbitMQ, MongoDB) registers a
per-app credential by rendering a real operator CRD - `function-go-templating` alone is
enough. Dex has no such CRD to render for "register a client":

- Its own internal storage CRDs (`oauth2clients.dex.coreos.com`) key the object's
  `metadata.name` on a nonstandard FNV-64 hash of the client ID (Go's `hash.Hash.Sum`
  semantics, not what it looks like at a glance) - verified against Dex's real source, not
  assumed, and rejected as too fragile to build a catalog component on.
- A static-`staticClients`-config-plus-restart approach avoids that, but creates a real
  multi-writer problem: every attach XR would need to render into the *same* shared Dex
  ConfigMap, which Crossplane's per-XR composition model doesn't do cleanly.

Dex's real, documented, stable interface for dynamic client registration is its gRPC Admin
API (`CreateClient`/`GetClient`/`DeleteClient`, `api/v2/api.proto`). `CreateClient` is idempotent
on the client **id** only: real Dex (`server/apiserver/clients.go`) answers `already_exists: true`
for a known id and leaves the stored client, secret included, untouched; `UpdateClient` cannot
change a secret either. So the function calls `CreateClient` every reconcile and, whenever the
server says the client already exists, reads it back with `GetClient` and lets the **server's**
secret win: the composed `<xr>-oauth-credentials` Secret converges on what the server holds.
A secret is generated only when the server has no client yet (the generate-once pattern
`compositions/mongodb/templates/password.yaml` established); after that the server, not the
Secret, is the source of truth. Three outcomes, all `ComponentReady=True/DexAttachReady`, told
apart by the condition message: *created* (new client, new secret), *confirmed* (server and
Secret agree) and *adopted* (they differed, the Secret now carries the server's value, plus a
Warning event). Treating `already_exists` as success would leave an app whose Secret was deleted
or recreated with credentials the server rejects, while every condition said healthy.

Rotation (SEC-12) is explicit. When `spec.rotation` differs from `status.observedRotation`, the
function reads the client (`GetClient`), deletes it (`DeleteClient`) and registers it again
(`CreateClient`) with every field carried over and a newly generated secret, writes that secret to
the Secret, records `spec.rotation` in `status.observedRotation` and reports *rotated* under
`DexAttachReady`. A failure is `False/DexRotationFailed`, records nothing and keeps the observed
Secret, so the next reconcile retries; a client that a half-finished rotation already deleted reads
as "not found" (real Dex sends `storage.ErrNotFound` as gRPC `Unknown`, message `not found`) and is
simply created. The function declares `status.observedRotation` on every attach reconcile, because
Crossplane applies the desired composite status with server-side apply.

Fail-closed cases keep the condition `False/DexAttachFailed` and, when a Secret was already
observed, re-declare it byte-for-byte rather than letting Crossplane prune it: the admin API
unreachable, `GetClient` failing after `already_exists`, or the existing client having no secret
(a public client, or one registered by something other than this XR - delete it on the server
or pick another `spec.clientId`). Not handled, by design of Crossplane rather than this function:
deleting an attach XR never calls `DeleteClient` (functions do not run on deletion), so
registrations outlive their XRs on the server until cleaned up by hand.

## Testing philosophy

`tests/test_fn.py` runs a real, in-process gRPC server implementing Dex's own `DexServicer`
interface, rather than mocking `create_dex_client`, so it exercises the generated stub, the proto
wire format and the `grpc.aio` async path. The fake mirrors real Dex: `CreateClient` answers
`already_exists` for a known id without touching the stored secret, and `GetClient` returns it.
Tests assert behaviour (readiness flips True, a secret is reused or adopted, a Secret survives an
outage) rather than that a call succeeded.

Server mode is covered too: the placeholder connector, the pinned image and grant list, the pod
running as 1001 with `fsGroup` so it can write a root-owned volume, `Recreate` for a ReadWriteOnce
claim, and the check ride Object (`spec.checkRide`).

## Build and push

CI publishes this package: `.github/workflows/function-dex-ci.yaml` at the repo root. Do not
build or push it by hand.

- **Pull requests** touching `functions/function-dex/**` (or the workflow) run lint
  (`hatch fmt --linter --check`), the unit tests (`hatch test`), and a real linux/amd64 +
  linux/arm64 runtime build and `crossplane xpkg build` for each. Nothing is pushed.
- **A release** is a `workflow_dispatch` on main with an explicit version:

  ```shell
  gh workflow run function-dex-ci.yaml --repo jfillman/airframe --ref main -f version=v0.1.11
  ```

  The push job combines both per-arch `.xpkg` files into one multi-platform tag,
  `ghcr.io/jfillman/function-dex:<version>`. Then bump the pin in apron
  (`templates/10-crds-operators/crossplane/functions.yaml`).
- **A push to main** that touches the function also publishes, under a pseudo-version
  `v0.0.0-<commit-date>-<shortsha>` that nothing pins (the same rule as
  function-rollout-watcher-ci).

Both clusters' architectures matter: the Function has to run wherever a `Dex` XR (server
or attach) lives, so every tag has to carry linux/amd64 and linux/arm64. Check a pushed tag
with `skopeo inspect --raw docker://ghcr.io/jfillman/function-dex:<tag>`.

The workflow pushes with the repo's `GITHUB_TOKEN`. Because the package was first created by
a hand push, `ghcr.io/jfillman/function-dex` has to grant jfillman/airframe **Write** under
Package settings > Manage Actions access (a one-time owner step) or the push gets `DENIED`.

New packages default to **private** on ghcr.io - Crossplane's package pull then fails with
`UNAUTHORIZED`, and there's no `packagePullSecrets` configured for this package (unlike
`function-rollout-watcher`, which is public). Flip visibility to public once, via the web UI
(`https://github.com/users/<owner>/packages/container/package/function-dex` → Package
settings) - the REST API's own visibility-update endpoint 404s for this package type, at least
as of this writing.
