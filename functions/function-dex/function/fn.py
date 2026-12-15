"""function-dex

Single-step Composition pipeline for the `Dex` XRD (`xrds/dex.yaml`), both modes:

  server  renders the shared Dex OIDC Deployment/Service/ConfigMap/PVC (pure templating -
          no live call needed). ComponentReady is computed from the observed Deployment's
          own availableReplicas, same "read the real composed resource's status" pattern
          function-rollout-watcher already uses for its Rollout.

  attach  registers a confidential OAuth2 client on the shared server for the
          client_credentials grant. This is the one piece that genuinely needs a custom
          function rather than pure templating: Dex has no CRD a Composition can render for
          "register a client" (its own internal storage CRDs are keyed by a nonstandard
          FNV-64 hash of the client ID, not a stable interface to build on), so registration goes through
          Dex's real gRPC Admin API (api/v2, CreateClient) instead. CreateClient is
          idempotent on the client ID only (real Dex answers already_exists for a known id and
          leaves the stored secret untouched - it never adopts the one we send), so this function
          calls it every reconcile and, on already_exists, reads the server's client back with
          GetClient and lets the SERVER's secret win: the composed Secret converges on what the
          server actually holds. The secret is generated only when the server has no client yet,
          the same generate-once-then-reuse pattern as compositions/mongodb/templates/password.yaml,
          with the server rather than the Secret as the source of truth after that. A transient admin-API failure keeps the previously observed Secret
          declared (never pruned), so an app's credentials do not vanish while the server restarts.

          Rotation (SEC-12): because the server's secret wins, the only way to change it is an
          explicit trigger. When spec.rotation differs from status.observedRotation (the value this
          function last acted on), it calls GetClient, DeleteClient, then CreateClient with the same
          client fields and a newly generated secret, writes that secret to the credentials Secret and
          records spec.rotation. A failure records nothing, so the next reconcile retries; a client
          already deleted by a half-finished rotation is simply created.

Follows the same SDK patterns as ../function-rollout-watcher/function/fn.py.
"""

import base64
import os
import secrets as pysecrets

import grpc
from crossplane.function import logging, resource, response
from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from crossplane.function.proto.v1 import run_function_pb2_grpc as grpcv1

from function import dex_api_pb2 as dexpb
from function import dex_api_pb2_grpc as dexgrpc

GRPC_PORT = 5557
HTTP_PORT = 5556
# The dex image's own user and group (dex:dex in its /etc/passwd and /etc/group). Recheck
# them whenever the image tag in build_server_resources changes.
DEX_UID = 1001
DEX_GID = 1001
DEX_CALL_TIMEOUT_SECONDS = 5.0

# SEC-4: the Admin API (gRPC) takes mutual TLS. Dex serves a cert-manager Certificate this function
# renders next to the Deployment, signed by the platform's cluster CA, and trusts only clients that
# CA signed (`tlsClientCA`). The function itself is the client: its own short-lived Certificate is
# issued from the same CA by the platform (apron) and mounted into the function pod through its
# DeploymentRuntimeConfig. The issuer is a platform-wide name (the cluster CA every lab cluster
# has), so the XRD takes no issuer field.
GRPC_TLS_ISSUER = {"name": "hangar-cluster-ca", "kind": "ClusterIssuer", "group": "cert-manager.io"}
GRPC_TLS_MOUNT = "/etc/dex-grpc-tls"  # in the Dex pod; the Secret's tls.crt, tls.key, ca.crt
GRPC_TLS_DURATION = "2160h"
GRPC_TLS_RENEW_BEFORE = "720h"
GRPC_TLS_REVISION_ANNOTATION = "hangar.io/grpc-tls-revision"
# In the function pod: where the platform mounts the function's client certificate. Overridable
# through the environment, read on every call (never cached), so a renewal needs no restart.
CLIENT_TLS_DIR_ENV = "DEX_CLIENT_TLS_DIR"
CLIENT_TLS_DEFAULT_DIR = "/etc/function-dex/tls"
# The pods of this function, as Crossplane labels them (pkg.crossplane.io/function = Function name).
FUNCTION_POD_LABEL = {"pkg.crossplane.io/function": "function-dex"}

SIZES = {
    "small": {"cpu_req": "50m", "mem_req": "64Mi", "cpu_lim": "200m", "mem_lim": "128Mi"},
    "medium": {"cpu_req": "100m", "mem_req": "128Mi", "cpu_lim": "500m", "mem_lim": "256Mi"},
    "large": {"cpu_req": "250m", "mem_req": "256Mi", "cpu_lim": "1", "mem_lim": "512Mi"},
}


def safe_get(d, *keys, default=None):
    """Nested [] access that tolerates missing keys/None on Struct-like or dict objects.

    Same rationale as function-rollout-watcher's identical helper: the underlying protobuf
    Struct/Value wrapper raises ValueError ("Value not set"), not KeyError, for a schema field
    that exists but hasn't been populated yet.
    """
    cur = d
    for k in keys:
        try:
            cur = cur[k]
        except (KeyError, TypeError, IndexError, ValueError):
            return default
    return cur


def hangar_labels(xr):
    """Every `hangar.io/`-prefixed label on the XR, passed through to composed resources -
    same convention every other Composition in this catalog uses (see e.g.
    compositions/rabbitmq/templates/*.yaml)."""
    out = {}
    for k, v in (safe_get(xr, "metadata", "labels", default={}) or {}).items():
        if k.startswith("hangar.io/"):
            out[k] = v
    return out


def dex_host(ref):
    """The shared Dex server's in-cluster DNS name, from a serverRef {name, namespace} - same
    deterministic-from-a-Ref construction RabbitMQ's attach mode already uses for its broker
    (compositions/rabbitmq/composition.yaml's ConfigMap `host` field), no live lookup needed."""
    return f"{ref['name']}.{ref['namespace']}.svc.cluster.local"


def dex_grpc_address(ref):
    return f"{dex_host(ref)}:{GRPC_PORT}"


def dex_issuer(ref):
    return f"http://{dex_host(ref)}:{HTTP_PORT}/dex"


def grpc_tls_secret_name(xr_name):
    return f"{xr_name}-grpc-tls"


def build_grpc_certificate(xr_name, xr_namespace, labels):
    """The Dex Admin API's serving certificate, from the cluster CA. The Service's own DNS names
    are what the function dials (dex_grpc_address), so they are what it verifies. The Secret
    carries tls.crt, tls.key and ca.crt; Dex gets ca.crt as the client CA."""
    host = dex_host({"name": xr_name, "namespace": xr_namespace})
    return {
        "apiVersion": "cert-manager.io/v1",
        "kind": "Certificate",
        "metadata": {"name": f"{xr_name}-grpc-tls", "namespace": xr_namespace, "labels": labels},
        "spec": {
            "secretName": grpc_tls_secret_name(xr_name),
            "dnsNames": [xr_name, f"{xr_name}.{xr_namespace}", f"{xr_name}.{xr_namespace}.svc", host],
            "usages": ["digital signature", "key encipherment", "server auth"],
            "duration": GRPC_TLS_DURATION,
            "renewBefore": GRPC_TLS_RENEW_BEFORE,
            "privateKey": {"algorithm": "ECDSA", "size": 256, "rotationPolicy": "Always"},
            "issuerRef": dict(GRPC_TLS_ISSUER),
        },
    }


def build_server_config(issuer):
    """Dex's own config.yaml - sqlite storage (no external DB for this scope), the
    client_credentials grant enabled cluster-wide (real, documented Dex feature -
    server/grants/clientcredentials.go - not per-client), gRPC Admin API enabled on
    GRPC_PORT for function-dex's own CreateClient calls, mutual TLS only (SEC-4: Dex requires a
    client certificate once tlsClientCA is set).

    The `connectors` entry is a real Dex requirement, not a design choice: Dex's own
    server.go refuses to start with zero connectors ("server: no connectors specified"),
    even though this server only ever issues client_credentials tokens and no interactive
    login ever reaches it. `mockCallback` is Dex's own placeholder connector for this
    situation (its real examples/grpc-client/config.yaml, a Dex-authored example of gRPC
    client management, uses the same connector for the same reason) - it's a real Dex
    connector type, but nothing ever drives it, since nothing here initiates a browser login
    flow."""
    return f"""\
issuer: {issuer}
storage:
  type: sqlite3
  config:
    file: /var/dex/dex.db
web:
  http: 0.0.0.0:{HTTP_PORT}
grpc:
  addr: 0.0.0.0:{GRPC_PORT}
  tlsCert: {GRPC_TLS_MOUNT}/tls.crt
  tlsKey: {GRPC_TLS_MOUNT}/tls.key
  tlsClientCA: {GRPC_TLS_MOUNT}/ca.crt
oauth2:
  grantTypes:
    - client_credentials
staticClients: []
connectors:
  - type: mockCallback
    id: unused-placeholder
    name: Unused placeholder (this server only issues client_credentials tokens)
"""


SINGLE_ATTACH_ACCESS_MODES = {"ReadWriteOnce", "ReadWriteOncePod"}


def deployment_strategy(pod_spec, pvcs):
    """The Deployment strategy for a pod spec, given the PVC manifests it may mount.

    A pod that mounts a single-attach claim (ReadWriteOnce, ReadWriteOncePod) gets Recreate.
    The default RollingUpdate with one replica rounds to surge 1, unavailable 0: the new pod
    is created while the old one still holds the volume, so an EBS (or any block) volume
    cannot attach to it and the rollout never finishes: the new pod sits in ContainerCreating
    with FailedAttachVolume. Volumes that do not enforce single attach (local-path) hide this.
    Recreate stops the old pod before the new one starts, at the price of a short outage per
    rollout. A single-writer sqlite server has to take that outage anyway.

    `rollingUpdate: None` is deliberate. The API server defaults rollingUpdate (25%/25%)
    onto a Deployment created without a strategy, and validation forbids rollingUpdate
    alongside Recreate. The explicit null clears that defaulted block when server-side
    apply switches an existing Deployment over, instead of failing the apply."""
    claims = {
        safe_get(p, "metadata", "name"): set(safe_get(p, "spec", "accessModes", default=[]) or [])
        for p in pvcs
    }
    for volume in pod_spec.get("volumes") or []:
        claim = safe_get(volume, "persistentVolumeClaim", "claimName")
        if not claim:
            continue
        # A claim this function did not render has unknown access modes: assume single attach.
        modes = claims.get(claim)
        if modes is None or modes & SINGLE_ATTACH_ACCESS_MODES:
            return {"type": "Recreate", "rollingUpdate": None}
    return {"type": "RollingUpdate"}


def build_server_resources(xr_name, xr_namespace, spec, labels, grpc_tls_revision=None):
    """server mode: Deployment + Service + ConfigMap + PVC. Pure templating - safe to
    re-render identically every reconcile, no live state needed.

    One replica, always: the XRD has no replicas field, and sqlite on a ReadWriteOnce
    volume is single-writer, so the count is fixed here rather than read from spec.

    `grpc_tls_revision` is the observed Certificate's status.revision. Dex reads its gRPC
    certificate once, at start, so the revision goes on the pod template: a renewal changes it and
    the Deployment replaces the pod, which then serves the new certificate (otherwise the old pod
    would serve an expired one after the renewal window)."""
    size = safe_get(spec, "size", default="small") or "small"
    sizing = SIZES[size]
    storage_size = safe_get(spec, "storageSize", default="1Gi") or "1Gi"
    issuer = dex_issuer({"name": xr_name, "namespace": xr_namespace})

    resources = {}

    resources["config"] = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": f"{xr_name}-config", "namespace": xr_namespace, "labels": labels},
        "data": {"config.yaml": build_server_config(issuer)},
    }

    resources["grpc-tls"] = build_grpc_certificate(xr_name, xr_namespace, labels)

    resources["pvc"] = {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": f"{xr_name}-data", "namespace": xr_namespace, "labels": labels},
        "spec": {
            "accessModes": ["ReadWriteOnce"],
            "resources": {"requests": {"storage": storage_size}},
        },
    }

    resources["deployment"] = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": xr_name, "namespace": xr_namespace, "labels": labels},
        "spec": {
            "replicas": 1,  # sqlite storage - a second replica would corrupt the file; a
                            # real HA story needs a shared DB backend, out of scope here.
            "selector": {"matchLabels": {"app.kubernetes.io/name": xr_name}},
            "template": {
                "metadata": {
                    "labels": {**labels, "app.kubernetes.io/name": xr_name},
                    "annotations": {GRPC_TLS_REVISION_ANNOTATION: str(grpc_tls_revision or 0)},
                },
                "spec": {
                    # The image runs as dex:dex, which its /etc/passwd and /etc/group map to
                    # 1001:1001 (Dockerfile at v2.46.0: `addgroup -g 1001`, `adduser -u 1001`).
                    # The UID is set numerically because the image's USER is a name, and
                    # runAsNonRoot can't verify a name. fsGroup is what lets dex create
                    # /var/dex/dex.db on a fresh volume: an EBS (or any block) PVC mounts
                    # root-owned, so without it dex crash-loops with "unable to open database
                    # file". World-writable volumes (local-path) hide this.
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": DEX_UID,
                        "runAsGroup": DEX_GID,
                        "fsGroup": DEX_GID,
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "containers": [{
                        "name": "dex",
                        # v2.46.0 is the first stable release with the client_credentials
                        # grant (dexidp/dex#4583); every release through v2.45.1 400s it with
                        # "unsupported_grant_type". In v2.46.0 the grant is off unless listed:
                        # the default grant list adds it only behind a feature flag, so
                        # build_server_config's explicit `oauth2.grantTypes` is what enables
                        # it (cmd/dex/serve.go).
                        "image": "ghcr.io/dexidp/dex:v2.46.0",
                        "args": ["dex", "serve", "/etc/dex/config.yaml"],
                        "ports": [
                            {"name": "http", "containerPort": HTTP_PORT},
                            {"name": "grpc", "containerPort": GRPC_PORT},
                        ],
                        # A read-only root filesystem works because dex writes only two
                        # places: its sqlite file under /var/dex (the PVC) and /tmp, where the
                        # image's docker-entrypoint renders the .yaml config through gomplate
                        # (os.CreateTemp("/tmp", ...)) before exec'ing dex. Hence the emptyDir.
                        "securityContext": {
                            "allowPrivilegeEscalation": False,
                            "capabilities": {"drop": ["ALL"]},
                            "readOnlyRootFilesystem": True,
                        },
                        "volumeMounts": [
                            {"name": "config", "mountPath": "/etc/dex", "readOnly": True},
                            {"name": "data", "mountPath": "/var/dex"},
                            {"name": "tmp", "mountPath": "/tmp"},
                            {"name": "grpc-tls", "mountPath": GRPC_TLS_MOUNT, "readOnly": True},
                        ],
                        "resources": {
                            "requests": {"cpu": sizing["cpu_req"], "memory": sizing["mem_req"]},
                            "limits": {"cpu": sizing["cpu_lim"], "memory": sizing["mem_lim"]},
                        },
                        # /dex/healthz: server.go registers /healthz under the issuer's path
                        # prefix, not at the root. /ready and /live exist only on Dex's
                        # telemetry listener, a port this Deployment does not expose.
                        "readinessProbe": {
                            "httpGet": {"path": "/dex/healthz", "port": HTTP_PORT},
                            "initialDelaySeconds": 5,
                        },
                        "livenessProbe": {
                            "httpGet": {"path": "/dex/healthz", "port": HTTP_PORT},
                            "initialDelaySeconds": 10,
                        },
                    }],
                    "volumes": [
                        {"name": "config", "configMap": {"name": f"{xr_name}-config"}},
                        {"name": "data", "persistentVolumeClaim": {"claimName": f"{xr_name}-data"}},
                        {"name": "tmp", "emptyDir": {"sizeLimit": "16Mi"}},
                        {"name": "grpc-tls", "secret": {"secretName": grpc_tls_secret_name(xr_name)}},
                    ],
                },
            },
        },
    }
    deployment_spec = resources["deployment"]["spec"]
    deployment_spec["strategy"] = deployment_strategy(deployment_spec["template"]["spec"], [resources["pvc"]])

    resources["service"] = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": xr_name, "namespace": xr_namespace, "labels": labels},
        "spec": {
            "selector": {"app.kubernetes.io/name": xr_name},
            "ports": [
                {"name": "http", "port": HTTP_PORT, "targetPort": HTTP_PORT},
                {"name": "grpc", "port": GRPC_PORT, "targetPort": GRPC_PORT},
            ],
        },
    }

    allowed = safe_get(spec, "allowedNamespaces", default=[]) or []
    ingress_rules = [
        # The gRPC Admin port is for function-dex's own CreateClient calls only: its pods, in
        # crossplane-system (a namespaceSelector and a podSelector in one `from` entry are ANDed).
        # The client certificate is the real gate; this keeps every other pod from even dialling.
        {
            "from": [{
                "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "crossplane-system"}},
                "podSelector": {"matchLabels": dict(FUNCTION_POD_LABEL)},
            }],
            "ports": [{"protocol": "TCP", "port": GRPC_PORT}],
        },
    ]
    if allowed:
        ingress_rules.append({
            "from": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": n}}} for n in allowed],
            "ports": [{"protocol": "TCP", "port": HTTP_PORT}],
        })
    resources["networkpolicy"] = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": f"{xr_name}-dex-access", "namespace": xr_namespace, "labels": labels},
        "spec": {
            "podSelector": {"matchLabels": {"app.kubernetes.io/name": xr_name}},
            "policyTypes": ["Ingress"],
            "ingress": ingress_rules,
        },
    }

    return resources


def server_component_ready(req):
    """server mode's ComponentReady, from the observed Deployment's availableReplicas, the
    same "read the composed resource, not a proxy" rule as every component's status.yaml."""
    deploy = req.observed.resources.get("deployment")
    # fnv1.Resource is a real protobuf message (.resource, .ready are attributes), not a
    # Struct - only the Struct itself (deploy.resource) supports [] access. Same distinction
    # crossplane.function.resource.get_condition's own docstring calls out.
    available = safe_get(deploy.resource, "status", "availableReplicas", default=0) if deploy else 0
    available = available or 0
    if available >= 1:
        return resource.Condition(
            typ="ComponentReady", status="True", reason="DexServerReady",
            message="The Dex Deployment has at least one available replica.",
        )
    return resource.Condition(
        typ="ComponentReady", status="False", reason="DexServerProvisioning",
        message="The Dex Deployment has not reported an available replica yet.",
    )


def observed_credentials(req):
    """The composed `oauth-credentials` Secret's `data` as observed this reconcile (base64
    values, every key), or None when there is no such Secret: the XR is brand new, or the
    Secret was removed (XR recreated, namespace rebuilt, deleted by hand) while the client may
    well still be registered on the server - the case the attach branch must not get wrong."""
    existing = req.observed.resources.get("oauth-credentials")
    if existing is None:
        return None
    try:
        data = resource.struct_to_dict(existing.resource).get("data")
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or not data:
        return None
    return {k: v for k, v in data.items() if isinstance(v, str)}


def observed_client_secret(data):
    """Decoded client-secret from observed_credentials(), or None."""
    b64 = (data or {}).get("client-secret")
    if not b64:
        return None
    return base64.b64decode(b64).decode()


def dex_channel_credentials():
    """Channel credentials from the function's client certificate files, read afresh on every
    call: cert-manager renews the Secret in place and the kubelet swaps the mounted files, so a
    renewal needs no restart. `ca.crt` verifies the server; tls.crt/tls.key are the client's
    identity. A missing or unreadable file raises OSError, which the caller reports as a failed
    attach (never a silent insecure fallback). An empty file is refused the same way: grpc turns
    b"" into a null pointer and aborts the whole process instead of raising."""
    tls_dir = os.environ.get(CLIENT_TLS_DIR_ENV) or CLIENT_TLS_DEFAULT_DIR

    def read(name):
        with open(os.path.join(tls_dir, name), "rb") as f:
            data = f.read()
        if not data:
            raise OSError(f"{name} is empty")
        return data

    root, key, chain = read("ca.crt"), read("tls.key"), read("tls.crt")
    return grpc.ssl_channel_credentials(root_certificates=root, private_key=key, certificate_chain=chain)


def dex_channel(grpc_address):
    return grpc.aio.secure_channel(grpc_address, dex_channel_credentials())


async def create_dex_client(grpc_address, client_id, client_secret, name):
    """Register a confidential OAuth2 client on the shared Dex server via its real Admin gRPC
    API. NOT idempotent on (id, secret), only on id: real Dex (server/apiserver/clients.go)
    answers `already_exists: true` for a known id and leaves the stored client - secret
    included - exactly as it was, and UpdateClient cannot change a secret either. The caller
    treats already_exists as "the server's secret wins" and reads it back with get_dex_client,
    never as confirmation that the secret it just sent is the one in use."""
    async with dex_channel(grpc_address) as channel:
        stub = dexgrpc.DexStub(channel)
        req = dexpb.CreateClientReq(
            client=dexpb.Client(id=client_id, secret=client_secret, public=False, name=name),
        )
        return await stub.CreateClient(req, timeout=DEX_CALL_TIMEOUT_SECONDS)


async def get_dex_client(grpc_address, client_id):
    """Read a registered client back, secret included - Dex's GetClient returns the stored
    secret - so the composed Secret can converge on the server's truth instead of the other
    way round."""
    async with dex_channel(grpc_address) as channel:
        stub = dexgrpc.DexStub(channel)
        return await stub.GetClient(dexpb.GetClientReq(id=client_id), timeout=DEX_CALL_TIMEOUT_SECONDS)


async def delete_dex_client(grpc_address, client_id):
    """Delete a registered client (SEC-12 rotation). Real Dex answers `not_found: true` rather than an
    error for an unknown id; the caller treats that as "already gone", which is what a retry after a
    DeleteClient that succeeded and a CreateClient that did not looks like."""
    async with dex_channel(grpc_address) as channel:
        stub = dexgrpc.DexStub(channel)
        return await stub.DeleteClient(dexpb.DeleteClientReq(id=client_id), timeout=DEX_CALL_TIMEOUT_SECONDS)


def is_client_not_found(err):
    """True when a GetClient error means "no such client". Real Dex (server/apiserver/clients.go)
    returns the storage error unconverted, storage.ErrNotFound = errors.New("not found"), which gRPC
    sends as code UNKNOWN with exactly that message; a NOT_FOUND code is accepted too, in case Dex
    starts converting it. Anything else is a real failure."""
    code = err.code() if hasattr(err, "code") else None
    details = (err.details() if hasattr(err, "details") else "") or ""
    return code == grpc.StatusCode.NOT_FOUND or (code == grpc.StatusCode.UNKNOWN and details == "not found")


class RotationRefused(Exception):  # noqa: N818 - a refusal, not an error in the function.
    """A rotation the function will not carry out; the message is safe for a condition (no secret)."""


class RotationCallFailed(Exception):  # noqa: N818
    """A rotation's admin API call failed; `step` names the call (GetClient, DeleteClient, CreateClient)."""

    def __init__(self, step, detail):
        super().__init__(f"{step} failed: {detail}")
        self.step = step
        self.detail = detail


async def rotate_dex_client(grpc_address, client_id, name):
    """SEC-12: replace the client's secret. Dex cannot change a stored secret (UpdateClient has no
    secret field and CreateClient keeps an existing client as it is), so the only way is DeleteClient
    then CreateClient with a newly generated secret. Every other field of the client (name, redirect
    URIs, trusted peers, ...) is read with GetClient first and carried over unchanged; only the secret
    differs.

    Returns (new_secret, deleted). A client that is not on the server (a retry after DeleteClient
    succeeded and CreateClient did not, or a brand-new XR created with rotation set) is simply created.
    Raises RotationCallFailed for a failed call (which call, and the server's detail), and
    RotationRefused for a client this XR must not touch (no secret: public, or not registered by an
    attach XR). The new secret never appears in an exception message."""
    step = "GetClient"
    try:
        existing = None
        try:
            got = await get_dex_client(grpc_address, client_id)
            existing = got.client
        except grpc.RpcError as e:
            if not is_client_not_found(e):
                raise
        if existing is not None and (existing.public or not existing.secret):
            raise RotationRefused(
                f"Client {client_id} exists on the Dex server without a secret (a public client, or one "
                "registered by something other than this XR) - not rotating it."
            )

        deleted = False
        if existing is not None:
            step = "DeleteClient"
            resp = await delete_dex_client(grpc_address, client_id)
            deleted = not resp.not_found

        client = dexpb.Client()
        if existing is not None:
            client.CopyFrom(existing)
        else:
            client.id, client.public, client.name = client_id, False, name
        old_secret = existing.secret if existing is not None else None
        new_secret = pysecrets.token_urlsafe(32)
        while new_secret == old_secret:  # astronomically unlikely; a rotation must change the secret
            new_secret = pysecrets.token_urlsafe(32)
        client.secret = new_secret

        step = "CreateClient"
        created = await create_dex_client_from(grpc_address, client)
        if created.already_exists:
            raise RotationRefused(
                f"Client {client_id} was registered again by something else between DeleteClient and "
                "CreateClient; the next reconcile retries the rotation."
            )
        return new_secret, deleted
    except (grpc.RpcError, OSError) as e:
        detail = e.details() if hasattr(e, "details") else str(e)
        raise RotationCallFailed(step, detail) from e


async def create_dex_client_from(grpc_address, client):
    """CreateClient with a whole Client message (rotation carries every field of the old one over)."""
    async with dex_channel(grpc_address) as channel:
        stub = dexgrpc.DexStub(channel)
        return await stub.CreateClient(dexpb.CreateClientReq(client=client), timeout=DEX_CALL_TIMEOUT_SECONDS)


def as_rotation(value):
    """A rotation counter from a protobuf Struct (numbers arrive as floats), or None when unset or not a
    number. Booleans are not counters."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def server_usage(xr, server_ref):
    """A Crossplane Usage that blocks deleting the Dex server XR while this attacher exists. Without
    it, deleting a server strands every attacher: its credentials Secret points at an issuer that is
    gone. Cross-namespace via of.resourceRef.namespace.

    `by` is this XR's own composed credentials Secret, the thing that actually needs the server.
    Crossplane refuses a cross-namespace `of` without a `by` ("cross-namespace spec.of is not allowed
    without spec.by"). It must not be the XR itself: a composed Usage whose `by` is its own composite
    deadlocks a foreground delete (the Usage controller waits for `by` to be gone while the XR waits
    for the Usage, which carries its blockOwnerDeletion controller ref). A sibling has no such ref,
    and a Secret has no finalizer, so the XR's delete removes it and the Usage is released - the same
    shape as the RabbitMQ attach Usage's composed User.

    So it is declared exactly when the Secret is: on success, and on a failed reconcile that re-declares
    an observed Secret (a Dex outage never prunes either). Before the first registration there are no
    credentials to protect, and nothing for `by` to name."""
    xr_name = safe_get(xr, "metadata", "name")
    xr_namespace = safe_get(xr, "metadata", "namespace")
    api_version = safe_get(xr, "apiVersion") or "catalog.hangar.io/v1alpha1"
    return {
        "apiVersion": "protection.crossplane.io/v1beta1",
        "kind": "Usage",
        "metadata": {"name": f"{xr_name}-server-usage", "namespace": xr_namespace},
        "spec": {
            "by": {
                "apiVersion": "v1",
                "kind": "Secret",
                "resourceRef": {"name": f"{xr_name}-oauth-credentials"},
            },
            "of": {
                "apiVersion": api_version,
                "kind": "Dex",
                "resourceRef": {
                    "name": safe_get(server_ref, "name"),
                    "namespace": safe_get(server_ref, "namespace") or xr_namespace,
                },
            },
            "reason": (
                f"Dex {xr_namespace}/{xr_name} attaches to this server via spec.serverRef"
                " - delete the attachers first"
            ),
            "replayDeletion": True,
        },
    }


def credentials_secret(xr_name, xr_namespace, labels, *, data=None, string_data=None):
    """The composed Secret manifest. `string_data` renders fresh values; `data` re-declares an
    observed Secret byte-for-byte (used to keep it alive through a transient server failure -
    Crossplane prunes any composed resource a function stops declaring, and applies with
    server-side apply, so it must be the WHOLE object, never a sparse identity)."""
    manifest = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": f"{xr_name}-oauth-credentials",
            "namespace": xr_namespace,
            "labels": labels,
        },
        "type": "Opaque",
    }
    if data is not None:
        manifest["data"] = data
    else:
        manifest["stringData"] = string_data
    return manifest


CHECK_RIDE_SECRET = "dex-check-ride-credentials"

# check ride key -> key in {xr}-oauth-credentials. Glidepath's test stage forwards these into the
# Testkube namespace; a check ride reads them as optional env (see docs/user/dex-check-ride-credentials.md).
CHECK_RIDE_KEYS = {
    "DEX_TOKEN_URL": "token-url",
    "DEX_CLIENT_ID": "client-id",
    "DEX_CLIENT_SECRET": "client-secret",
}


def check_ride_namespace_problem(xr_namespace, labels, cicd_namespace):
    """Why `cicd_namespace` may not receive this XR's credentials, or None when it may.

    The composed Object is applied by provider-kubernetes with its own rights, so the XR must not be able
    to aim it at another app's namespace. App names contain hyphens, so app-<app>-<env> cannot be parsed
    back into an app (app foo-bar env dev and app foo env bar-dev are the same string), and nothing the
    tenant writes in spec (checkRide.namespace, environmentRef) may name the app. The app comes from the
    `hangar.io/app` and `hangar.io/env` labels airframe-application stamps on every object it renders
    (charts/airframe-application/templates/_helpers.tpl, labels), from values.appName / envName, which are
    x-hangar-owner: platform and which Glidepath injects as Helm parameters for the app
    (glidepath charts/glidepath-app/templates/_helpers.tpl, valuesObject appName / envName). The single
    allowed target is then derived by EQUALITY from those, and must also be this XR's own namespace
    (which Argo CD's destination, not the tenant, fixes) read back the same way."""
    app = labels.get("hangar.io/app")
    env = labels.get("hangar.io/env")
    if not app or not env:
        return "the XR carries no hangar.io/app and hangar.io/env labels (it was not rendered by airframe-application), so the app it belongs to is unknown"
    if xr_namespace != f"app-{app}-{env}":
        return f"the XR's namespace {xr_namespace!r} is not app-{app}-{env} (its hangar.io/app and hangar.io/env labels)"
    expected = f"app-{app}-cicd"
    if cicd_namespace != expected:
        return f"checkRide.namespace {cicd_namespace!r} is not this app's CI namespace ({expected!r})"
    return None


def check_ride_rival(req, xr_name, xr_namespace, app, cicd_namespace):
    """The Dex XR that wins the CI namespace's one Secret when another XR of the same app also sets
    checkRide to it, else None. Two XRs (dev and qa) would write one Secret name with different clients:
    the Objects would fight. The XR with the lowest (namespace, name) publishes; the others publish
    nothing and warn. Peers come from the `dex-peers` requirement (Dex XRs labelled with this app)."""
    peers = req.required_resources["dex-peers"].items if "dex-peers" in req.required_resources else []
    rivals = []
    for item in peers:
        peer = resource.struct_to_dict(item.resource)
        meta = peer.get("metadata") or {}
        key = (meta.get("namespace") or "", meta.get("name") or "")
        if key == (xr_namespace, xr_name):
            continue
        if ((peer.get("spec") or {}).get("checkRide") or {}).get("namespace") != cicd_namespace:
            continue
        if (meta.get("labels") or {}).get("hangar.io/app") != app:
            continue
        rivals.append(key)
    winner = min(rivals + [(xr_namespace, xr_name)])
    return None if winner == (xr_namespace, xr_name) else winner


def check_ride_object(xr_name, xr_namespace, labels, cicd_namespace):
    """A provider-kubernetes Object that keeps Secret dex-check-ride-credentials in the app's CI
    namespace equal to this XR's own credentials. Crossplane v2 will not let a namespaced XR compose
    into another namespace directly; the Object is the same indirection compositions/secretstore uses
    for its token-reviewer Secret. `references.patchesFrom` copies each value server side at apply time,
    on every reconcile: nothing secret is in this manifest or in any function payload, a rotated
    client-secret reaches the copy on the Object's next poll, and deleting the XR deletes the Object
    (managementPolicies `*`) and with it the copy."""
    refs = [
        {
            "patchesFrom": {
                "apiVersion": "v1",
                "kind": "Secret",
                "name": f"{xr_name}-oauth-credentials",
                "namespace": xr_namespace,
                "fieldPath": f"data[{src}]",
            },
            "toFieldPath": f"data.{dst}",
        }
        for dst, src in CHECK_RIDE_KEYS.items()
    ]
    return {
        "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
        "kind": "Object",
        "metadata": {"name": f"{xr_name}-check-ride-credentials", "namespace": xr_namespace, "labels": labels},
        "spec": {
            "references": refs,
            "forProvider": {
                "manifest": {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {
                        "name": CHECK_RIDE_SECRET,
                        "namespace": cicd_namespace,
                        "labels": {**labels, "hangar.io/subcomponent": "check-ride-credentials"},
                    },
                    "type": "Opaque",
                    # data, never stringData (provider-kubernetes cannot observe stringData); the
                    # empty values are the placeholders patchesFrom overwrites.
                    "data": {dst: "" for dst in CHECK_RIDE_KEYS},
                },
            },
            "managementPolicies": ["*"],
        },
    }


class FunctionRunner(grpcv1.FunctionRunnerService):
    """A FunctionRunner handles gRPC RunFunctionRequests."""

    def __init__(self):
        self.log = logging.get_logger()

    async def RunFunction(  # noqa: N802 - gRPC requires this PascalCase name.
        self, req: fnv1.RunFunctionRequest, _: grpc.aio.ServicerContext
    ) -> fnv1.RunFunctionResponse:
        log = self.log.bind(tag=req.meta.tag)
        rsp = response.to(req)

        xr = req.observed.composite.resource
        xr_name = safe_get(xr, "metadata", "name")
        xr_namespace = safe_get(xr, "metadata", "namespace")
        spec = safe_get(xr, "spec", default={}) or {}
        mode = safe_get(spec, "mode")
        labels = hangar_labels(xr)

        if mode == "server":
            # config/pvc/service/networkpolicy have no status.conditions for
            # function-auto-ready to read, so they are marked ready here. Only the
            # Deployment has a real Available condition, so it's the one resource left
            # for auto-ready to judge.
            cert = req.observed.resources.get("grpc-tls")
            # A protobuf Struct number is a float; the annotation is a plain integer string.
            revision = int(safe_get(cert.resource, "status", "revision", default=0) or 0) if cert else 0
            for name, manifest in build_server_resources(xr_name, xr_namespace, spec, labels, revision).items():
                rsp.desired.resources[name].resource.update(manifest)
                # The Certificate has a Ready condition auto-ready reads, like the Deployment.
                if name not in ("deployment", "grpc-tls"):
                    rsp.desired.resources[name].ready = fnv1.READY_TRUE
            response.set_conditions(rsp, server_component_ready(req))
            response.normal(rsp, f"Dex server {xr_name} rendered")
            log.info("rendered dex server", xr=xr_name)
            return rsp

        if mode == "attach":
            server_ref = safe_get(spec, "serverRef", default={}) or {}
            client_id = safe_get(spec, "clientId") or xr_name
            grpc_address = dex_grpc_address(server_ref)
            observed = observed_credentials(req)
            observed_secret = observed_client_secret(observed)
            client_secret = observed_secret or pysecrets.token_urlsafe(32)
            outcome = "created"
            # SEC-12: spec.rotation is an explicit trigger. status.observedRotation is the value this
            # function last acted on; unset reads as 0, the spec default, so an XR that never set
            # rotation is never rotated. Any difference (raised, or lowered) rotates once.
            desired_rotation = as_rotation(safe_get(spec, "rotation")) or 0
            recorded_rotation = as_rotation(safe_get(xr, "status", "observedRotation"))
            acted_rotation = recorded_rotation if recorded_rotation is not None else 0
            rotate = desired_rotation != acted_rotation

            def record_rotation(value):
                # Declared on every attach reconcile: Crossplane applies the desired composite status
                # with server-side apply, so a field the function stops declaring is removed.
                if value is not None:
                    rsp.desired.composite.resource.update({"status": {"observedRotation": value}})

            def declare_usage():
                if safe_get(server_ref, "name"):
                    rsp.desired.resources["server-usage"].resource.update(server_usage(xr, server_ref))
                declare_check_ride()

            def declare_check_ride():
                # Off unless spec.checkRide.namespace is set. Declared exactly when the credentials
                # Secret is (success, or a failed reconcile that keeps an observed one), so the copy
                # is neither created before there is anything to copy nor pruned by a Dex outage.
                cicd_namespace = safe_get(spec, "checkRide", "namespace")
                if not cicd_namespace:
                    return
                problem = check_ride_namespace_problem(xr_namespace, labels, cicd_namespace)
                if problem:
                    response.warning(rsp, f"Check ride credentials not published: {problem}")
                    return
                app = labels["hangar.io/app"]
                response.require_resources(
                    rsp, "dex-peers", "catalog.hangar.io/v1alpha1", "Dex", match_labels={"hangar.io/app": app},
                )
                winner = check_ride_rival(req, xr_name, xr_namespace, app, cicd_namespace)
                if winner:
                    response.warning(rsp, (
                        f"Check ride credentials not published: Dex {winner[0]}/{winner[1]} also sets checkRide to "
                        f"{cicd_namespace} and publishes there (lowest namespace/name wins). One Secret, one writer: "
                        "set checkRide on one environment."
                    ))
                    return
                rsp.desired.resources["check-ride-credentials"].resource.update(
                    check_ride_object(xr_name, xr_namespace, labels, cicd_namespace),
                )

            def fail(reason, message):
                # Fail closed on the CONDITION, but never prune a Secret an app is already
                # using: re-declare the observed one unchanged. Otherwise a Dex restart (or a
                # 5 s timeout) would delete every attacher's credentials for a reconcile, and
                # the next pass, seeing no Secret, would generate a secret the server refuses.
                response.set_conditions(rsp, resource.Condition(
                    typ="ComponentReady", status="False", reason=reason, message=message,
                ))
                response.warning(rsp, message)
                # A failure never records a rotation: the next reconcile still sees the difference
                # and retries.
                record_rotation(recorded_rotation)
                if observed is not None:
                    rsp.desired.resources["oauth-credentials"].resource.update(
                        credentials_secret(xr_name, xr_namespace, labels, data=observed),
                    )
                    rsp.desired.resources["oauth-credentials"].ready = fnv1.READY_TRUE
                    declare_usage()
                log.info("dex attach not ready", xr=xr_name, reason=reason, message=message)
                return rsp

            if rotate:
                try:
                    client_secret, deleted = await rotate_dex_client(grpc_address, client_id, xr_name)
                except RotationRefused as e:
                    return fail(
                        "DexRotationFailed",
                        f"Rotation of client {client_id} (spec.rotation {acted_rotation} -> {desired_rotation}) "
                        f"refused: {e} status.observedRotation stays {acted_rotation}.",
                    )
                except RotationCallFailed as e:
                    after_delete = (
                        " DeleteClient had succeeded, so the client is not registered until the retry creates it."
                        if e.step == "CreateClient" else ""
                    )
                    return fail(
                        "DexRotationFailed",
                        f"Rotation of client {client_id} (spec.rotation {acted_rotation} -> {desired_rotation}) "
                        f"failed: {e.step} failed: {e.detail}.{after_delete} status.observedRotation stays "
                        f"{acted_rotation}; the next reconcile retries.",
                    )
                outcome = "rotated"
            else:
                try:
                    dex_resp = await create_dex_client(grpc_address, client_id, client_secret, xr_name)
                    if dex_resp.already_exists:
                        # The server kept whatever secret it already had for this id; the one we
                        # sent is only right if it came from a Secret this function wrote earlier
                        # and nothing has drifted since. Read the server's and let it win.
                        got = await get_dex_client(grpc_address, client_id)
                        server_secret = got.client.secret
                        if not server_secret:
                            return fail(
                                "DexAttachFailed",
                                f"Client {client_id} exists on the Dex server without a secret (a public "
                                "client, or one registered by something other than this XR) - refusing "
                                "to render credentials. Delete that client on the server or set "
                                "spec.clientId to an unused id.",
                            )
                        if server_secret == client_secret:
                            outcome = "confirmed"
                        else:
                            outcome = "adopted"
                            client_secret = server_secret
                except (grpc.RpcError, OSError) as e:
                    detail = e.details() if hasattr(e, "details") else str(e)
                    return fail(
                        "DexAttachFailed",
                        f"The Dex server's gRPC Admin API call failed for client {client_id}: {detail}",
                    )

            issuer = dex_issuer(server_ref)
            rsp.desired.resources["oauth-credentials"].resource.update(
                credentials_secret(xr_name, xr_namespace, labels, string_data={
                    "client-id": client_id,
                    "client-secret": client_secret,
                    "issuer": issuer,
                    "token-url": f"{issuer}/token",
                    "jwks-url": f"{issuer}/keys",
                }),
            )
            # Explicit ready=True: a plain Secret has no status.conditions for
            # function-auto-ready to read.
            rsp.desired.resources["oauth-credentials"].ready = fnv1.READY_TRUE
            declare_usage()
            if outcome == "created":
                message = f"Registered client {client_id} on the Dex server with a newly generated secret."
            elif outcome == "confirmed":
                message = f"The Dex server holds client {client_id} with the secret in this XR's Secret."
            elif outcome == "rotated":
                how = (
                    "DeleteClient then CreateClient with a newly generated secret"
                    if deleted else "the client was not on the server, so CreateClient with a newly generated secret"
                )
                message = (
                    f"Rotated the secret of client {client_id} (spec.rotation {acted_rotation} -> "
                    f"{desired_rotation}): {how}, written to {xr_name}-oauth-credentials."
                )
            else:
                message = (
                    f"The Dex server already held client {client_id} with a different secret; adopted "
                    "the server's secret into this XR's Secret (not rotated). A deleted or recreated "
                    "Secret is the usual cause - nothing to do unless that was not expected."
                )
                response.warning(rsp, message)
            response.set_conditions(rsp, resource.Condition(
                typ="ComponentReady", status="True", reason="DexAttachReady", message=message,
            ))
            record_rotation(desired_rotation)
            response.normal(rsp, f"Dex client {client_id} {outcome}")
            log.info("dex attach ready", xr=xr_name, client_id=client_id, outcome=outcome)
            return rsp

        response.fatal(rsp, f"unknown Dex mode {mode!r}; must be 'server' or 'attach'")
        log.info("unknown mode", xr=xr_name, mode=mode)
        return rsp
