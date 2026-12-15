"""function-dex tests.

Prefers a real, in-process gRPC server implementing Dex's own DexServicer interface over
mocking fn.create_dex_client - this exercises the real client stub, the real proto wire
format, and the real async grpc.aio secure-channel path (mutual TLS, SEC-4), only faking the one thing that's
actually external (the real Dex binary). See feedback_dont_mock_database-style guidance in
this project: a mock of the exact call we're testing would hide a real wire-format bug the
way a mocked DB hid a real migration bug elsewhere in this project's history.
"""

import asyncio
import base64
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import grpc

from crossplane.function import logging, resource
from crossplane.function.proto.v1 import run_function_pb2 as fnv1

from function import dex_api_pb2 as dexpb
from function import dex_api_pb2_grpc as dexgrpc
from function import fn


class Pki:
    """A throwaway CA, a server certificate for 127.0.0.1 and a client certificate, made with the
    openssl CLI (no test dependency): the same three files cert-manager writes into a Secret."""

    def __init__(self, root):
        self.root = pathlib.Path(root)

    def run(self, *args, stdin=None):
        subprocess.run(["openssl", *args], check=True, capture_output=True, cwd=self.root, input=stdin)

    def make_ca(self, name):
        self.run("req", "-x509", "-newkey", "rsa:2048", "-nodes",
                 "-keyout", f"{name}.key", "-out", f"{name}.crt", "-subj", f"/CN={name}", "-days", "2", "-sha256")

    def make_leaf(self, name, ca, usage, san=None):
        self.run("req", "-newkey", "rsa:2048", "-nodes",
                 "-keyout", f"{name}.key", "-out", f"{name}.csr", "-subj", f"/CN={name}")
        ext = f"extendedKeyUsage={usage}\n" + (f"subjectAltName={san}\n" if san else "")
        (self.root / f"{name}.ext").write_text(ext)
        self.run("x509", "-req", "-in", f"{name}.csr", "-CA", f"{ca}.crt", "-CAkey", f"{ca}.key",
                 "-CAcreateserial", "-out", f"{name}.crt", "-days", "2", "-sha256", "-extfile", f"{name}.ext")

    def client_dir(self, dest, leaf="client", ca="ca"):
        """A directory laid out like the mounted client Secret: tls.crt, tls.key, ca.crt."""
        d = self.root / dest
        d.mkdir(exist_ok=True)
        shutil.copy(self.root / f"{leaf}.crt", d / "tls.crt")
        shutil.copy(self.root / f"{leaf}.key", d / "tls.key")
        shutil.copy(self.root / f"{ca}.crt", d / "ca.crt")
        return d

    def read(self, name):
        return (self.root / name).read_bytes()


PKI = None
CLIENT_DIR = None


def setUpModule():
    global PKI, CLIENT_DIR  # noqa: PLW0603
    PKI = Pki(tempfile.mkdtemp(prefix="function-dex-pki-"))
    PKI.make_ca("ca")
    PKI.make_ca("other-ca")
    PKI.make_leaf("server", "ca", "serverAuth", san="IP:127.0.0.1")
    PKI.make_leaf("client", "ca", "clientAuth")
    PKI.make_leaf("rogue-client", "other-ca", "clientAuth")
    CLIENT_DIR = PKI.client_dir("client-tls")


def tearDownModule():
    shutil.rmtree(PKI.root, ignore_errors=True)


def refuse(context, error, resp_type):
    """Answer with an error status. A sync handler on a grpc.aio server cannot rely on context.abort
    to stop it (the aio abort is a coroutine), so set the status and return before touching state."""
    context.set_code(error[0])
    context.set_details(error[1])
    return resp_type()


class FakeDexServicer(dexgrpc.DexServicer):
    """A minimal, real gRPC server for CreateClient/GetClient - not a mock of fn.py's own call,
    a real server the real generated stub talks to over a real (loopback) socket.

    Mirrors real Dex's semantics (server/apiserver/clients.go), which an earlier version of
    this fake got wrong by overwriting the stored client on every CreateClient: a known id
    answers already_exists=true with NO client and leaves the stored secret untouched, and
    GetClient returns the stored client, secret included."""

    def __init__(self):
        self.created = {}
        self.get_client_error = None  # (grpc.StatusCode, detail) to make GetClient fail
        self.delete_client_error = None  # likewise for DeleteClient
        self.create_client_error = None  # likewise for CreateClient
        self.calls = []  # admin calls in order, e.g. [("GetClient", "my-dex"), ("DeleteClient", "my-dex")]

    def CreateClient(self, request, context):  # noqa: N802 - gRPC's own method name.
        c = request.client
        self.calls.append(("CreateClient", c.id))
        if self.create_client_error:
            return refuse(context, self.create_client_error, dexpb.CreateClientResp)
        if c.id in self.created:
            return dexpb.CreateClientResp(already_exists=True)
        self.created[c.id] = dexpb.Client()
        self.created[c.id].CopyFrom(c)
        return dexpb.CreateClientResp(client=c)

    def GetClient(self, request, context):  # noqa: N802 - gRPC's own method name.
        self.calls.append(("GetClient", request.id))
        if self.get_client_error:
            return refuse(context, self.get_client_error, dexpb.GetClientResp)
        c = self.created.get(request.id)
        if c is None:
            # Real Dex returns storage.ErrNotFound unconverted: gRPC sends it as UNKNOWN "not found".
            return refuse(context, (grpc.StatusCode.UNKNOWN, "not found"), dexpb.GetClientResp)
        return dexpb.GetClientResp(client=c)

    def DeleteClient(self, request, context):  # noqa: N802 - gRPC's own method name.
        # Real Dex answers not_found=true for an unknown id rather than an error.
        self.calls.append(("DeleteClient", request.id))
        if self.delete_client_error:
            return refuse(context, self.delete_client_error, dexpb.DeleteClientResp)
        if self.created.pop(request.id, None) is None:
            return dexpb.DeleteClientResp(not_found=True)
        return dexpb.DeleteClientResp()


class FakeDexServer:
    """Starts/stops the fake servicer on an ephemeral loopback port."""

    async def __aenter__(self):
        self.servicer = FakeDexServicer()
        self.server = grpc.aio.server()
        dexgrpc.add_DexServicer_to_server(self.servicer, self.server)
        # Like Dex with tlsCert, tlsKey and tlsClientCA set: a client without a certificate the CA
        # signed is refused at the handshake.
        creds = grpc.ssl_server_credentials(
            [(PKI.read("server.key"), PKI.read("server.crt"))],
            root_certificates=PKI.read("ca.crt"), require_client_auth=True,
        )
        self.port = self.server.add_secure_port("127.0.0.1:0", creds)
        await self.server.start()
        return self

    async def __aexit__(self, *exc):
        await self.server.stop(None)

    @property
    def address(self):
        return f"127.0.0.1:{self.port}"


def xr(mode, namespace="app-x-dev", labels=None, status=None, **spec_extra):
    spec = {"mode": mode, "environmentRef": {"name": "env-1"}, **spec_extra}
    obj = {
        "apiVersion": "catalog.hangar.io/v1alpha1",
        "kind": "Dex",
        "metadata": {"name": "my-dex", "namespace": namespace, "labels": labels or {"hangar.io/app": "x", "hangar.io/env": "dev"}},
        "spec": spec,
    }
    if status is not None:
        obj["status"] = status
    return resource.dict_to_struct(obj)


def secret_data(string_values):
    """An observed oauth-credentials Secret's `data` block from plain values (base64, like the API server stores them)."""
    return {"data": {k: base64.b64encode(v.encode()).decode() for k, v in string_values.items()}}


def rendered_secret(rsp):
    return resource.struct_to_dict(rsp.desired.resources["oauth-credentials"].resource)["stringData"]


def recorded_rotation(rsp):
    """status.observedRotation as the response declares it, or None when it declares none."""
    status = resource.struct_to_dict(rsp.desired.composite.resource).get("status") or {}
    value = status.get("observedRotation")
    return None if value is None else int(value)


def warnings_of(rsp):
    return [r.message for r in rsp.results if r.severity == fnv1.SEVERITY_WARNING]


async def run_attach(server, observed=None, address=None, extra=None, namespace="app-x-dev", labels=None, peers=None,
                     status=None):
    """One attach reconcile against the fake server (or an explicit address), optionally with an
    observed oauth-credentials Secret (a dict with a `data` block, see secret_data) and extra spec fields."""
    resources = {}
    if observed is not None:
        resources["oauth-credentials"] = fnv1.Resource(resource=resource.dict_to_struct(observed))
    req = fnv1.RunFunctionRequest(
        observed=fnv1.State(
            composite=fnv1.Resource(resource=xr(
                "attach", namespace=namespace, labels=labels, status=status,
                serverRef={"name": "srv", "namespace": "srv-ns"}, **(extra or {}),
            )),
            resources=resources,
        ),
        required_resources={"dex-peers": fnv1.Resources(items=[fnv1.Resource(resource=resource.dict_to_struct(p)) for p in peers])} if peers else {},
    )
    target = address or server.address
    orig = fn.dex_grpc_address
    fn.dex_grpc_address = lambda ref: target  # noqa: ARG005 - point at the fake instead of the DNS-derived address
    try:
        return await asyncio.wait_for(fn.FunctionRunner().RunFunction(req, None), timeout=10)
    finally:
        fn.dex_grpc_address = orig


class TestFunctionDex(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        logging.configure(level=logging.Level.DISABLED)
        patcher = mock.patch.dict(os.environ, {fn.CLIENT_TLS_DIR_ENV: str(CLIENT_DIR)})
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_server_mode_renders_deployment_service_configmap_pvc_networkpolicy(self):
        req = fnv1.RunFunctionRequest(observed=fnv1.State(composite=fnv1.Resource(resource=xr("server"))))
        rsp = await fn.FunctionRunner().RunFunction(req, None)
        names = set(rsp.desired.resources.keys())
        self.assertEqual(names, {"config", "pvc", "deployment", "service", "networkpolicy", "grpc-tls"})
        deploy = resource.struct_to_dict(rsp.desired.resources["deployment"].resource)
        self.assertEqual(deploy["kind"], "Deployment")
        self.assertEqual(deploy["spec"]["replicas"], 1)
        conditions = list(rsp.conditions)
        self.assertEqual(len(conditions), 1)
        self.assertEqual(conditions[0].reason, "DexServerProvisioning")  # no observed Deployment yet

    async def test_server_mode_grpc_block_requires_a_client_certificate(self):
        import yaml as _yaml

        req = fnv1.RunFunctionRequest(observed=fnv1.State(composite=fnv1.Resource(resource=xr("server"))))
        rsp = await fn.FunctionRunner().RunFunction(req, None)
        cm = resource.struct_to_dict(rsp.desired.resources["config"].resource)
        grpc_block = _yaml.safe_load(cm["data"]["config.yaml"])["grpc"]
        self.assertEqual(grpc_block, {
            "addr": "0.0.0.0:5557",
            "tlsCert": "/etc/dex-grpc-tls/tls.crt",
            "tlsKey": "/etc/dex-grpc-tls/tls.key",
            "tlsClientCA": "/etc/dex-grpc-tls/ca.crt",
        })
        # The paths are the Secret mounted read-only into the dex container.
        deploy = resource.struct_to_dict(rsp.desired.resources["deployment"].resource)
        pod = deploy["spec"]["template"]["spec"]
        mount = next(m for m in pod["containers"][0]["volumeMounts"] if m["mountPath"] == "/etc/dex-grpc-tls")
        self.assertTrue(mount["readOnly"])
        volume = next(v for v in pod["volumes"] if v["name"] == mount["name"])
        self.assertEqual(volume["secret"]["secretName"], "my-dex-grpc-tls")

    async def test_server_mode_renders_a_cluster_ca_certificate_for_the_service_names(self):
        req = fnv1.RunFunctionRequest(observed=fnv1.State(composite=fnv1.Resource(resource=xr("server"))))
        rsp = await fn.FunctionRunner().RunFunction(req, None)
        cert = resource.struct_to_dict(rsp.desired.resources["grpc-tls"].resource)
        self.assertEqual(cert["apiVersion"], "cert-manager.io/v1")
        self.assertEqual(cert["kind"], "Certificate")
        self.assertEqual(cert["metadata"]["namespace"], "app-x-dev")
        spec = cert["spec"]
        self.assertEqual(spec["secretName"], "my-dex-grpc-tls")
        self.assertEqual(spec["issuerRef"], {"name": "hangar-cluster-ca", "kind": "ClusterIssuer", "group": "cert-manager.io"})
        self.assertIn("my-dex.app-x-dev.svc.cluster.local", spec["dnsNames"])
        self.assertEqual(spec["usages"], ["digital signature", "key encipherment", "server auth"])
        # cert-manager's own Ready condition is what auto-ready judges, so it is not forced ready.
        self.assertNotEqual(rsp.desired.resources["grpc-tls"].ready, fnv1.READY_TRUE)

    async def test_server_pod_is_replaced_when_cert_manager_renews_the_grpc_certificate(self):
        # Dex reads its gRPC certificate once, at start.
        async def revision_annotation(observed_revision):
            resources = {}
            if observed_revision is not None:
                resources["grpc-tls"] = fnv1.Resource(resource=resource.dict_to_struct(
                    {"status": {"revision": observed_revision}}))
            req = fnv1.RunFunctionRequest(observed=fnv1.State(
                composite=fnv1.Resource(resource=xr("server")), resources=resources))
            rsp = await fn.FunctionRunner().RunFunction(req, None)
            deploy = resource.struct_to_dict(rsp.desired.resources["deployment"].resource)
            return deploy["spec"]["template"]["metadata"]["annotations"][fn.GRPC_TLS_REVISION_ANNOTATION]

        self.assertEqual(await revision_annotation(None), "0")
        self.assertEqual(await revision_annotation(1), "1")
        self.assertEqual(await revision_annotation(2), "2")

    async def test_server_mode_gRPC_port_admits_only_function_dex_pods(self):
        req = fnv1.RunFunctionRequest(observed=fnv1.State(composite=fnv1.Resource(resource=xr("server"))))
        rsp = await fn.FunctionRunner().RunFunction(req, None)
        policy = resource.struct_to_dict(rsp.desired.resources["networkpolicy"].resource)
        rule = next(r for r in policy["spec"]["ingress"] if r["ports"][0]["port"] == 5557)
        self.assertEqual(rule["from"], [{
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "crossplane-system"}},
            "podSelector": {"matchLabels": {"pkg.crossplane.io/function": "function-dex"}},
        }])

    async def test_server_mode_marks_non_deployment_resources_explicitly_ready(self):
        # config/pvc/service/networkpolicy have no status.conditions for
        # function-auto-ready's generic detection - without this the XR's generic Ready
        # condition sticks at False forever (caught live: real pod Running, ComponentReady
        # True, but Ready stayed "Creating").
        req = fnv1.RunFunctionRequest(observed=fnv1.State(composite=fnv1.Resource(resource=xr("server"))))
        rsp = await fn.FunctionRunner().RunFunction(req, None)
        for name in ("config", "pvc", "service", "networkpolicy"):
            self.assertEqual(rsp.desired.resources[name].ready, fnv1.READY_TRUE, name)
        self.assertNotEqual(rsp.desired.resources["deployment"].ready, fnv1.READY_TRUE)

    async def test_server_mode_config_has_at_least_one_connector(self):
        # Real Dex requirement, not style: server.go refuses to start with zero connectors,
        # even for a client_credentials-only deployment - caught live (a real pod crashed on
        # this before the fix). Regression guard so it can't silently come back.
        import yaml as _yaml

        req = fnv1.RunFunctionRequest(observed=fnv1.State(composite=fnv1.Resource(resource=xr("server"))))
        rsp = await fn.FunctionRunner().RunFunction(req, None)
        cm = resource.struct_to_dict(rsp.desired.resources["config"].resource)
        config = _yaml.safe_load(cm["data"]["config.yaml"])
        self.assertTrue(config.get("connectors"), "Dex config must declare at least one connector")

    async def test_server_mode_pins_a_release_and_lists_client_credentials(self):
        # Dex v2.46.0 enables client_credentials only when oauth2.grantTypes lists it (its
        # default list adds it behind a feature flag), and :master floats - guard both.
        import yaml as _yaml

        req = fnv1.RunFunctionRequest(observed=fnv1.State(composite=fnv1.Resource(resource=xr("server"))))
        rsp = await fn.FunctionRunner().RunFunction(req, None)
        cm = resource.struct_to_dict(rsp.desired.resources["config"].resource)
        config = _yaml.safe_load(cm["data"]["config.yaml"])
        self.assertIn("client_credentials", config["oauth2"]["grantTypes"])
        deploy = resource.struct_to_dict(rsp.desired.resources["deployment"].resource)
        image = deploy["spec"]["template"]["spec"]["containers"][0]["image"]
        self.assertRegex(image, r"^ghcr\.io/dexidp/dex:v\d+\.\d+\.\d+$")

    async def test_server_mode_pod_can_write_a_root_owned_volume(self):
        # A fresh EBS volume mounts root-owned; dex runs as 1001 and crash-looped on eks-dev
        # with "unable to open database file" until the pod set fsGroup to dex's own group.
        # The hardening only holds if dex's two write paths stay writable: the PVC and /tmp,
        # where docker-entrypoint renders the config before exec'ing dex.
        req = fnv1.RunFunctionRequest(observed=fnv1.State(composite=fnv1.Resource(resource=xr("server"))))
        rsp = await fn.FunctionRunner().RunFunction(req, None)
        deploy = resource.struct_to_dict(rsp.desired.resources["deployment"].resource)
        pod = deploy["spec"]["template"]["spec"]
        self.assertEqual(pod["securityContext"], {
            "runAsNonRoot": True, "runAsUser": 1001, "runAsGroup": 1001, "fsGroup": 1001,
            "seccompProfile": {"type": "RuntimeDefault"},
        })
        container = pod["containers"][0]
        self.assertEqual(container["securityContext"], {
            "allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]},
            "readOnlyRootFilesystem": True,
        })
        mounts = {m["mountPath"]: m for m in container["volumeMounts"]}
        self.assertEqual(set(mounts), {"/etc/dex", "/var/dex", "/tmp", "/etc/dex-grpc-tls"})
        self.assertTrue(mounts["/etc/dex"].get("readOnly"))
        self.assertFalse(mounts["/var/dex"].get("readOnly", False))
        volumes = {v["name"]: v for v in pod["volumes"]}
        self.assertIn("persistentVolumeClaim", volumes[mounts["/var/dex"]["name"]])
        self.assertIn("emptyDir", volumes[mounts["/tmp"]["name"]])

    async def test_server_mode_recreates_because_the_pod_mounts_a_readwriteonce_claim(self):
        # The default RollingUpdate (1 replica: surge 1, unavailable 0) deadlocked on eks-dev:
        # the new pod sat in ContainerCreating with FailedAttachVolume while the old one held
        # the EBS volume. Recreate stops the old pod first; rollingUpdate must be an explicit
        # null so server-side apply clears the API server's defaulted 25%/25% block.
        req = fnv1.RunFunctionRequest(observed=fnv1.State(composite=fnv1.Resource(resource=xr("server"))))
        rsp = await fn.FunctionRunner().RunFunction(req, None)
        deploy = resource.struct_to_dict(rsp.desired.resources["deployment"].resource)
        pvc = resource.struct_to_dict(rsp.desired.resources["pvc"].resource)
        self.assertEqual(pvc["spec"]["accessModes"], ["ReadWriteOnce"])
        claims = [v["persistentVolumeClaim"]["claimName"]
                  for v in deploy["spec"]["template"]["spec"]["volumes"] if "persistentVolumeClaim" in v]
        self.assertEqual(claims, [pvc["metadata"]["name"]])
        self.assertEqual(deploy["spec"]["strategy"], {"type": "Recreate", "rollingUpdate": None})
        # sqlite is single-writer: one replica, whatever the spec says.
        req = fnv1.RunFunctionRequest(observed=fnv1.State(composite=fnv1.Resource(resource=xr("server", replicas=3))))
        rsp = await fn.FunctionRunner().RunFunction(req, None)
        self.assertEqual(resource.struct_to_dict(rsp.desired.resources["deployment"].resource)["spec"]["replicas"], 1)

    def test_deployment_strategy_follows_the_claims_access_modes(self):
        pod = {"volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "d"}}, {"name": "tmp", "emptyDir": {}}]}
        rwo = {"metadata": {"name": "d"}, "spec": {"accessModes": ["ReadWriteOnce"]}}
        rwop = {"metadata": {"name": "d"}, "spec": {"accessModes": ["ReadWriteOncePod"]}}
        rwx = {"metadata": {"name": "d"}, "spec": {"accessModes": ["ReadWriteMany"]}}
        recreate = {"type": "Recreate", "rollingUpdate": None}
        self.assertEqual(fn.deployment_strategy(pod, [rwo]), recreate)
        self.assertEqual(fn.deployment_strategy(pod, [rwop]), recreate)
        self.assertEqual(fn.deployment_strategy(pod, []), recreate)  # unknown claim: assume single attach
        self.assertEqual(fn.deployment_strategy(pod, [rwx]), {"type": "RollingUpdate"})
        self.assertEqual(fn.deployment_strategy({"volumes": [{"name": "tmp", "emptyDir": {}}]}, [rwo]), {"type": "RollingUpdate"})

    async def test_server_mode_ready_once_deployment_has_available_replicas(self):
        req = fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=fnv1.Resource(resource=xr("server")),
                resources={
                    "deployment": fnv1.Resource(resource=resource.dict_to_struct(
                        {"status": {"availableReplicas": 1}},
                    )),
                },
            ),
        )
        rsp = await fn.FunctionRunner().RunFunction(req, None)
        self.assertEqual(rsp.conditions[0].reason, "DexServerReady")
        self.assertEqual(rsp.conditions[0].status, fnv1.STATUS_CONDITION_TRUE)

    async def test_attach_mode_registers_a_real_client_over_a_real_grpc_call(self):
        async with FakeDexServer() as server:
            req = fnv1.RunFunctionRequest(
                observed=fnv1.State(
                    composite=fnv1.Resource(resource=xr(
                        "attach", serverRef={"name": "srv", "namespace": "srv-ns"},
                    )),
                ),
            )
            # Point the function at our fake server instead of the real DNS-derived address.
            orig = fn.dex_grpc_address
            fn.dex_grpc_address = lambda ref: server.address  # noqa: ARG005
            try:
                rsp = await fn.FunctionRunner().RunFunction(req, None)
            finally:
                fn.dex_grpc_address = orig

            self.assertEqual(rsp.conditions[0].reason, "DexAttachReady")
            secret = resource.struct_to_dict(rsp.desired.resources["oauth-credentials"].resource)
            self.assertEqual(secret["stringData"]["client-id"], "my-dex")
            self.assertTrue(secret["stringData"]["client-secret"])
            self.assertIn("my-dex", server.servicer.created)
            self.assertFalse(server.servicer.created["my-dex"].public)

    async def test_attach_usage_is_declared_with_the_secret_and_names_it_as_by(self):
        # C13: deleting the server must be blocked while an attacher holds credentials. Crossplane refuses a
        # cross-namespace `of` without a `by` (hangar-dev, 2026-10-21), and `by` must not be the XR itself (a
        # foreground delete deadlocks, 2026-10-19): it is the composed credentials Secret, declared together.
        observed = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "my-dex-oauth-credentials"},
                    **secret_data({"client-id": "my-dex", "client-secret": "s3cret"})}
        cases = {"reachable": None, "down with credentials": observed}
        for label, obs in cases.items():
            with self.subTest(label):
                if label == "reachable":
                    async with FakeDexServer() as server:
                        rsp = await run_attach(server)
                else:
                    rsp = await run_attach(None, observed=obs, address="127.0.0.1:1")
                self.assertIn("oauth-credentials", rsp.desired.resources)
                usage = resource.struct_to_dict(rsp.desired.resources["server-usage"].resource)
                self.assertEqual(usage["kind"], "Usage")
                self.assertEqual(usage["spec"]["of"]["resourceRef"], {"name": "srv", "namespace": "srv-ns"})
                self.assertEqual(
                    usage["spec"]["by"],
                    {"apiVersion": "v1", "kind": "Secret", "resourceRef": {"name": "my-dex-oauth-credentials"}},
                )
                self.assertEqual(usage["metadata"]["namespace"], "app-x-dev")

    # --- check ride credentials (spec.checkRide) ---------------------------------------------------
    # The XR is my-dex in namespace app-x-dev; airframe-application stamps hangar.io/app=x, hangar.io/env=dev.
    RIDE = {"checkRide": {"namespace": "app-x-cicd"}}

    @staticmethod
    def peer(namespace, name, app="x", cicd="app-x-cicd"):
        return {"metadata": {"namespace": namespace, "name": name, "labels": {"hangar.io/app": app}},
                "spec": {"mode": "attach", "checkRide": {"namespace": cicd}}}

    async def test_check_ride_off_by_default_composes_nothing(self):
        async with FakeDexServer() as server:
            rsp = await run_attach(server)
        self.assertNotIn("check-ride-credentials", rsp.desired.resources)

    async def test_check_ride_publishes_an_object_that_copies_the_three_keys_into_the_cicd_namespace(self):
        async with FakeDexServer() as server:
            rsp = await run_attach(server, extra=self.RIDE)
        obj = resource.struct_to_dict(rsp.desired.resources["check-ride-credentials"].resource)
        self.assertEqual(obj["kind"], "Object")
        self.assertEqual(obj["apiVersion"], "kubernetes.m.crossplane.io/v1alpha1")
        self.assertEqual(obj["metadata"]["name"], "my-dex-check-ride-credentials")
        self.assertEqual(obj["metadata"]["namespace"], "app-x-dev")
        self.assertEqual(obj["spec"]["managementPolicies"], ["*"])  # deleting the XR deletes the copy
        manifest = obj["spec"]["forProvider"]["manifest"]
        self.assertEqual(manifest["kind"], "Secret")
        self.assertEqual(manifest["metadata"]["name"], "dex-check-ride-credentials")
        self.assertEqual(manifest["metadata"]["namespace"], "app-x-cicd")
        self.assertEqual(set(manifest["data"]), {"DEX_TOKEN_URL", "DEX_CLIENT_ID", "DEX_CLIENT_SECRET"})
        self.assertNotIn("stringData", manifest)
        # Each key is copied server side from the real credentials Secret; no value is in the manifest.
        self.assertEqual(set(manifest["data"].values()), {""})
        refs = {r["toFieldPath"]: r["patchesFrom"] for r in obj["spec"]["references"]}
        self.assertEqual(set(refs), {"data.DEX_TOKEN_URL", "data.DEX_CLIENT_ID", "data.DEX_CLIENT_SECRET"})
        for to, key in (("DEX_TOKEN_URL", "token-url"), ("DEX_CLIENT_ID", "client-id"), ("DEX_CLIENT_SECRET", "client-secret")):
            self.assertEqual(refs[f"data.{to}"], {
                "apiVersion": "v1", "kind": "Secret", "name": "my-dex-oauth-credentials",
                "namespace": "app-x-dev", "fieldPath": f"data[{key}]",
            })

    async def test_check_ride_survives_a_dex_outage_when_credentials_are_kept(self):
        observed = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "my-dex-oauth-credentials"},
                    **secret_data({"client-id": "my-dex", "client-secret": "s3cret"})}
        rsp = await run_attach(None, observed=observed, address="127.0.0.1:1", extra=self.RIDE)
        self.assertIn("check-ride-credentials", rsp.desired.resources)

    async def test_check_ride_not_declared_before_any_credentials_exist(self):
        rsp = await run_attach(None, address="127.0.0.1:1", extra=self.RIDE)
        self.assertNotIn("check-ride-credentials", rsp.desired.resources)

    async def assert_refused(self, label, **kw):
        async with FakeDexServer() as server:
            rsp = await run_attach(server, **kw)
        self.assertNotIn("check-ride-credentials", rsp.desired.resources, label)
        self.assertTrue(any("Check ride credentials not published" in w for w in warnings_of(rsp)), (label, warnings_of(rsp)))
        self.assertEqual(rsp.conditions[0].reason, "DexAttachReady")  # the OAuth client itself is unaffected

    async def test_check_ride_refuses_another_apps_namespace(self):
        await self.assert_refused("another app", extra={"checkRide": {"namespace": "app-y-cicd"}})
        await self.assert_refused("not a ci namespace", extra={"checkRide": {"namespace": "kube-system"}})
        await self.assert_refused("an env namespace", extra={"checkRide": {"namespace": "app-x-dev"}})

    async def test_check_ride_hyphenated_app_names_are_not_ambiguous(self):
        # App foo-bar (namespace app-foo-bar-dev) aiming at app foo's CI namespace: the old prefix test passed this.
        await self.assert_refused(
            "foo-bar aims at foo", namespace="app-foo-bar-dev",
            labels={"hangar.io/app": "foo-bar", "hangar.io/env": "dev"}, extra={"checkRide": {"namespace": "app-foo-cicd"}},
        )
        # ... even when the tenant also forges environmentRef to fit.
        await self.assert_refused(
            "foo-bar aims at foo, environmentRef forged", namespace="app-foo-bar-dev",
            labels={"hangar.io/app": "foo-bar", "hangar.io/env": "dev"},
            extra={"checkRide": {"namespace": "app-foo-cicd"}, "environmentRef": {"name": "foo-x-bar-dev"}},
        )
        # App foo (namespace app-foo-dev) aiming at foo-bar.
        await self.assert_refused(
            "foo aims at foo-bar", namespace="app-foo-dev",
            labels={"hangar.io/app": "foo", "hangar.io/env": "dev"}, extra={"checkRide": {"namespace": "app-foo-bar-cicd"}},
        )
        # The legitimate cases publish into exactly their own app's namespace.
        for ns, app, env, cicd in (("app-foo-bar-dev", "foo-bar", "dev", "app-foo-bar-cicd"), ("app-foo-bar-dev", "foo", "bar-dev", "app-foo-cicd")):
            async with FakeDexServer() as server:
                rsp = await run_attach(server, namespace=ns, labels={"hangar.io/app": app, "hangar.io/env": env}, extra={"checkRide": {"namespace": cicd}})
            obj = resource.struct_to_dict(rsp.desired.resources["check-ride-credentials"].resource)
            self.assertEqual(obj["spec"]["forProvider"]["manifest"]["metadata"]["namespace"], cicd)

    async def test_check_ride_refuses_an_xr_without_the_platform_labels(self):
        await self.assert_refused("no labels", labels={"hangar.io/app": "x"}, extra=self.RIDE)
        await self.assert_refused("label disagrees with namespace", labels={"hangar.io/app": "x", "hangar.io/env": "qa"}, extra=self.RIDE)

    async def test_check_ride_requires_its_peers_and_yields_to_a_lower_one(self):
        async with FakeDexServer() as server:
            rsp = await run_attach(server, extra=self.RIDE)
        sel = rsp.requirements.resources["dex-peers"]
        self.assertEqual((sel.kind, dict(sel.match_labels.labels)), ("Dex", {"hangar.io/app": "x"}))
        # A peer in app-x-qa also publishing to app-x-cicd: app-x-dev < app-x-qa, so this XR still publishes...
        async with FakeDexServer() as server:
            rsp = await run_attach(server, extra=self.RIDE, peers=[self.peer("app-x-qa", "my-dex")])
        self.assertIn("check-ride-credentials", rsp.desired.resources)
        # ... and from qa's side (lower peer in app-x-dev), qa publishes nothing and warns.
        async with FakeDexServer() as server:
            rsp = await run_attach(server, extra=self.RIDE, namespace="app-x-qa", labels={"hangar.io/app": "x", "hangar.io/env": "qa"},
                                   peers=[self.peer("app-x-dev", "my-dex")])
        self.assertNotIn("check-ride-credentials", rsp.desired.resources)
        self.assertTrue(any("app-x-dev/my-dex also sets checkRide" in w for w in warnings_of(rsp)), warnings_of(rsp))
        # A peer without checkRide, or aimed elsewhere, is no rival.
        async with FakeDexServer() as server:
            rsp = await run_attach(server, extra=self.RIDE, namespace="app-x-qa", labels={"hangar.io/app": "x", "hangar.io/env": "qa"},
                                   peers=[{"metadata": {"namespace": "app-x-dev", "name": "a", "labels": {"hangar.io/app": "x"}}, "spec": {"mode": "attach"}},
                                          self.peer("app-x-dev", "b", cicd="app-y-cicd")])
        self.assertIn("check-ride-credentials", rsp.desired.resources)

    async def test_server_mode_never_composes_check_ride(self):
        req = fnv1.RunFunctionRequest(observed=fnv1.State(composite=fnv1.Resource(resource=xr("server", **self.RIDE))))
        rsp = await fn.FunctionRunner().RunFunction(req, None)
        self.assertNotIn("check-ride-credentials", rsp.desired.resources)

    async def test_attach_declares_no_usage_before_any_credentials_exist(self):
        # Server down on the very first reconcile: no Secret, so nothing to protect and nothing for `by` to name.
        rsp = await run_attach(None, address="127.0.0.1:1")
        self.assertNotIn("oauth-credentials", rsp.desired.resources)
        self.assertNotIn("server-usage", rsp.desired.resources)

    async def test_sidecar_secret_and_service_match_the_function(self):
        # xrds/dex.meta.yaml is what the chart's fromComponent, the contract bundle and airframe-verify
        # trust for this kind's names; tools/test_sidecars.py points its `checkedBy` here because this
        # function, not a go-template, renders them. Every secretKeyRef output must name a key the
        # attach Secret really carries, and the server-discovery verify step must hit a real port.
        import pathlib

        import yaml as _yaml

        sidecar = _yaml.safe_load((pathlib.Path(__file__).resolve().parents[3] / "xrds" / "dex.meta.yaml").read_text())
        name = "my-dex"
        async with FakeDexServer() as server:
            rsp = await run_attach(server)
        secret = resource.struct_to_dict(rsp.desired.resources["oauth-credentials"].resource)
        source = next(s["object"] for s in sidecar["sources"] if s["object"]["kind"] == "Secret")
        self.assertEqual(secret["metadata"]["name"], source["name"].replace("{name}", name))
        for out, spec in sidecar["outputs"].items():
            self.assertEqual(spec["secret"].replace("{name}", name), secret["metadata"]["name"], out)
            self.assertTrue(secret["stringData"].get(spec["key"]), f"output {out}: key {spec['key']} missing")

        req = fnv1.RunFunctionRequest(observed=fnv1.State(composite=fnv1.Resource(resource=xr("server"))))
        rsp = await fn.FunctionRunner().RunFunction(req, None)
        svc = resource.struct_to_dict(rsp.desired.resources["service"].resource)
        source = next(s["object"] for s in sidecar["sources"] if s["object"]["kind"] == "Service")
        self.assertEqual(svc["metadata"]["name"], source["name"].replace("{name}", name))
        step = next(v["run"] for v in sidecar["verify"] if v["id"] == "server-discovery")
        self.assertIn(step["port"], [p["port"] for p in svc["spec"]["ports"]])

    async def test_attach_mode_reuses_the_observed_secret_instead_of_rotating_it(self):
        async with FakeDexServer() as server:
            observed_secret_data = {"client-secret": base64.b64encode(b"already-set-secret").decode()}
            req = fnv1.RunFunctionRequest(
                observed=fnv1.State(
                    composite=fnv1.Resource(resource=xr(
                        "attach", serverRef={"name": "srv", "namespace": "srv-ns"},
                    )),
                    resources={
                        "oauth-credentials": fnv1.Resource(resource=resource.dict_to_struct(
                            {"data": observed_secret_data},
                        )),
                    },
                ),
            )
            orig = fn.dex_grpc_address
            fn.dex_grpc_address = lambda ref: server.address  # noqa: ARG005
            try:
                rsp = await fn.FunctionRunner().RunFunction(req, None)
            finally:
                fn.dex_grpc_address = orig

            secret = resource.struct_to_dict(rsp.desired.resources["oauth-credentials"].resource)
            self.assertEqual(secret["stringData"]["client-secret"], "already-set-secret")

    async def test_attach_mode_calling_create_client_twice_is_idempotent(self):
        async with FakeDexServer() as server:
            r1 = await run_attach(server)
            s1 = rendered_secret(r1)
            # Second reconcile sees the Secret it wrote: confirmed, same secret, no rotation.
            r2 = await run_attach(server, observed=secret_data(s1))
            self.assertEqual(r1.conditions[0].reason, "DexAttachReady")
            self.assertEqual(r2.conditions[0].reason, "DexAttachReady")
            self.assertEqual(rendered_secret(r2)["client-secret"], s1["client-secret"])
            self.assertEqual(len(server.servicer.created), 1)  # one client, registered twice
            self.assertEqual(server.servicer.created["my-dex"].secret, s1["client-secret"])
            self.assertFalse(warnings_of(r2))

    async def test_attach_mode_adopts_the_servers_secret_when_the_secret_is_gone_but_the_client_remains(self):
        # The C1 scenario: the XR (or just its Secret) is deleted and recreated while the client
        # stays registered. Real Dex answers already_exists and keeps its secret; before this fix
        # the function wrote a fresh secret the server would never accept and reported Ready.
        async with FakeDexServer() as server:
            r1 = await run_attach(server)
            original = rendered_secret(r1)["client-secret"]
            r2 = await run_attach(server)  # no observed Secret this time
            self.assertEqual(r2.conditions[0].reason, "DexAttachReady")
            self.assertEqual(r2.conditions[0].status, fnv1.STATUS_CONDITION_TRUE)
            self.assertEqual(rendered_secret(r2)["client-secret"], original)
            self.assertEqual(server.servicer.created["my-dex"].secret, original)
            self.assertIn("adopted", r2.conditions[0].message)
            self.assertTrue(any("adopted" in w for w in warnings_of(r2)))

    async def test_attach_mode_converges_a_drifted_secret_back_to_the_server(self):
        async with FakeDexServer() as server:
            server.servicer.created["my-dex"] = dexpb.Client(id="my-dex", secret="server-held", name="my-dex")
            rsp = await run_attach(server, observed=secret_data({"client-id": "my-dex", "client-secret": "stale"}))
            self.assertEqual(rsp.conditions[0].reason, "DexAttachReady")
            self.assertEqual(rendered_secret(rsp)["client-secret"], "server-held")
            self.assertTrue(any("adopted" in w for w in warnings_of(rsp)))

    async def test_attach_mode_confirms_a_matching_secret_without_a_warning(self):
        async with FakeDexServer() as server:
            server.servicer.created["my-dex"] = dexpb.Client(id="my-dex", secret="same", name="my-dex")
            rsp = await run_attach(server, observed=secret_data({"client-id": "my-dex", "client-secret": "same"}))
            self.assertEqual(rsp.conditions[0].reason, "DexAttachReady")
            self.assertEqual(rendered_secret(rsp)["client-secret"], "same")
            self.assertFalse(warnings_of(rsp))

    async def test_attach_mode_fails_closed_when_the_existing_client_has_no_secret(self):
        async with FakeDexServer() as server:
            server.servicer.created["my-dex"] = dexpb.Client(id="my-dex", public=True, name="someone-elses")
            rsp = await run_attach(server)
            self.assertEqual(rsp.conditions[0].reason, "DexAttachFailed")
            self.assertEqual(rsp.conditions[0].status, fnv1.STATUS_CONDITION_FALSE)
            self.assertNotIn("oauth-credentials", rsp.desired.resources)

    async def test_attach_mode_fails_closed_when_getclient_fails_after_already_exists(self):
        async with FakeDexServer() as server:
            server.servicer.created["my-dex"] = dexpb.Client(id="my-dex", secret="server-held", name="my-dex")
            server.servicer.get_client_error = (grpc.StatusCode.INTERNAL, "storage down")
            rsp = await run_attach(server)
            self.assertEqual(rsp.conditions[0].reason, "DexAttachFailed")
            self.assertIn("storage down", rsp.conditions[0].message)
            self.assertNotIn("oauth-credentials", rsp.desired.resources)

    async def test_attach_without_a_client_certificate_is_refused_by_the_server(self):
        async with FakeDexServer() as server:
            creds = grpc.ssl_channel_credentials(root_certificates=PKI.read("ca.crt"))  # no client identity
            async with grpc.aio.secure_channel(server.address, creds) as channel:
                with self.assertRaises(grpc.aio.AioRpcError) as caught:
                    await dexgrpc.DexStub(channel).GetClient(dexpb.GetClientReq(id="x"), timeout=5)
            self.assertEqual(caught.exception.code(), grpc.StatusCode.UNAVAILABLE)
            self.assertEqual(server.servicer.created, {})

    async def test_attach_with_a_certificate_from_another_ca_fails_closed(self):
        async with FakeDexServer() as server:
            rogue = PKI.client_dir("rogue-tls", leaf="rogue-client", ca="ca")  # trusts the server, but not signed by its CA
            with mock.patch.dict(os.environ, {fn.CLIENT_TLS_DIR_ENV: str(rogue)}):
                rsp = await run_attach(server)
            self.assertEqual(rsp.conditions[0].reason, "DexAttachFailed")
            self.assertEqual(server.servicer.created, {})

    async def test_attach_refuses_a_server_the_cluster_ca_did_not_sign(self):
        async with FakeDexServer() as server:
            other = PKI.client_dir("other-tls", ca="other-ca")  # client cert fine, but the server is not signed by other-ca
            with mock.patch.dict(os.environ, {fn.CLIENT_TLS_DIR_ENV: str(other)}):
                rsp = await run_attach(server)
            self.assertEqual(rsp.conditions[0].reason, "DexAttachFailed")

    async def test_attach_reports_failure_when_the_client_certificate_is_not_mounted(self):
        async with FakeDexServer() as server:
            with mock.patch.dict(os.environ, {fn.CLIENT_TLS_DIR_ENV: str(PKI.root / "missing")}):
                rsp = await run_attach(server)
            self.assertEqual(rsp.conditions[0].reason, "DexAttachFailed")
            self.assertIn("ca.crt", rsp.conditions[0].message)
            self.assertEqual(server.servicer.created, {})  # never falls back to a plaintext channel

    async def test_attach_refuses_an_empty_client_certificate_file_before_reaching_grpc(self):
        # grpc aborts the process on b"" (null pointer); an empty file must raise OSError first.
        async with FakeDexServer() as server:
            for name in ("tls.key", "tls.crt", "ca.crt"):
                with self.subTest(empty=name):
                    broken = PKI.client_dir(f"empty-{name}")
                    (broken / name).write_bytes(b"")
                    with mock.patch.dict(os.environ, {fn.CLIENT_TLS_DIR_ENV: str(broken)}):
                        with mock.patch.object(fn.grpc, "ssl_channel_credentials") as creds:
                            with self.assertRaises(OSError):
                                fn.dex_channel_credentials()
                            creds.assert_not_called()
                        rsp = await run_attach(server)
                    self.assertEqual(rsp.conditions[0].reason, "DexAttachFailed")
                    self.assertIn(name, rsp.conditions[0].message)
                    self.assertEqual(server.servicer.created, {})

    async def test_client_certificate_files_are_read_on_every_call(self):
        # cert-manager renews the Secret in place; the next call must use the new files, no restart.
        async with FakeDexServer() as server:
            live = PKI.client_dir("live-tls")
            with mock.patch.dict(os.environ, {fn.CLIENT_TLS_DIR_ENV: str(live)}):
                first = await run_attach(server)
                self.assertEqual(first.conditions[0].reason, "DexAttachReady")
                shutil.copy(PKI.root / "rogue-client.crt", live / "tls.crt")  # "renewed" to a cert the CA did not sign
                shutil.copy(PKI.root / "rogue-client.key", live / "tls.key")
                rejected = await run_attach(server)
                self.assertEqual(rejected.conditions[0].reason, "DexAttachFailed")
                shutil.copy(PKI.root / "client.crt", live / "tls.crt")
                shutil.copy(PKI.root / "client.key", live / "tls.key")
                again = await run_attach(server)
                self.assertEqual(again.conditions[0].reason, "DexAttachReady")

    async def test_attach_mode_reports_failure_when_the_server_is_unreachable(self):
        rsp = await run_attach(None, address="127.0.0.1:1")  # nothing listens here
        self.assertEqual(rsp.conditions[0].reason, "DexAttachFailed")
        self.assertEqual(rsp.conditions[0].status, fnv1.STATUS_CONDITION_FALSE)
        self.assertNotIn("oauth-credentials", rsp.desired.resources)

    async def test_attach_mode_keeps_the_observed_secret_declared_when_the_server_is_unreachable(self):
        # A transient admin-API failure must not prune the credentials an app is using: the
        # observed Secret is re-declared byte-for-byte (the WHOLE object - Crossplane applies
        # with server-side apply), only the condition goes False.
        observed = secret_data({
            "client-id": "my-dex", "client-secret": "in-use", "issuer": "http://srv/dex",
            "token-url": "http://srv/dex/token", "jwks-url": "http://srv/dex/keys",
        })
        rsp = await run_attach(None, address="127.0.0.1:1", observed=observed)
        self.assertEqual(rsp.conditions[0].reason, "DexAttachFailed")
        kept = resource.struct_to_dict(rsp.desired.resources["oauth-credentials"].resource)
        self.assertEqual(kept["data"], observed["data"])
        self.assertEqual(kept["metadata"]["name"], "my-dex-oauth-credentials")
        self.assertEqual(rsp.desired.resources["oauth-credentials"].ready, fnv1.READY_TRUE)


    # ---- SEC-12: rotation through spec.rotation ----

    async def rotation_setup(self, server, recorded=0):
        """A registered client (with fields a rotation must keep) and its observed Secret."""
        server.servicer.created["my-dex"] = dexpb.Client(
            id="my-dex", secret="old-secret", name="my-dex", redirect_uris=["https://cb.example/one"],
            trusted_peers=["peer-a"],
        )
        observed = secret_data({
            "client-id": "my-dex", "client-secret": "old-secret", "issuer": "http://srv/dex",
            "token-url": "http://srv/dex/token", "jwks-url": "http://srv/dex/keys",
        })
        status = None if recorded is None else {"observedRotation": recorded}
        return observed, status

    async def test_rotation_unchanged_counter_makes_no_rotation_call(self):
        async with FakeDexServer() as server:
            observed, status = await self.rotation_setup(server, recorded=2)
            rsp = await run_attach(server, observed=observed, status=status, extra={"rotation": 2})
            self.assertEqual(rsp.conditions[0].reason, "DexAttachReady")
            self.assertEqual(rendered_secret(rsp)["client-secret"], "old-secret")
            # The ordinary confirm path only: no DeleteClient, the client is never recreated.
            self.assertEqual(server.servicer.calls, [("CreateClient", "my-dex"), ("GetClient", "my-dex")])
            self.assertEqual(server.servicer.created["my-dex"].secret, "old-secret")
            self.assertEqual(recorded_rotation(rsp), 2)

    async def test_rotation_default_zero_with_nothing_recorded_does_not_rotate(self):
        # An XR from before SEC-12: spec.rotation defaulted to 0, no status.observedRotation yet.
        async with FakeDexServer() as server:
            observed, status = await self.rotation_setup(server, recorded=None)
            rsp = await run_attach(server, observed=observed, status=status, extra={"rotation": 0})
            self.assertNotIn(("DeleteClient", "my-dex"), server.servicer.calls)
            self.assertEqual(rendered_secret(rsp)["client-secret"], "old-secret")
            self.assertEqual(recorded_rotation(rsp), 0)

    async def test_rotation_raised_counter_deletes_then_creates_with_a_new_secret(self):
        async with FakeDexServer() as server:
            observed, status = await self.rotation_setup(server, recorded=0)
            rsp = await run_attach(server, observed=observed, status=status, extra={"rotation": 1})
            self.assertEqual(server.servicer.calls, [
                ("GetClient", "my-dex"), ("DeleteClient", "my-dex"), ("CreateClient", "my-dex"),
            ])
            new = rendered_secret(rsp)["client-secret"]
            self.assertNotEqual(new, "old-secret")
            self.assertTrue(new)
            stored = server.servicer.created["my-dex"]
            self.assertEqual(stored.secret, new)
            # Same client otherwise: id, name, redirect URIs, trusted peers carried over.
            self.assertEqual(stored.name, "my-dex")
            self.assertEqual(list(stored.redirect_uris), ["https://cb.example/one"])
            self.assertEqual(list(stored.trusted_peers), ["peer-a"])
            self.assertFalse(stored.public)
            self.assertEqual(recorded_rotation(rsp), 1)
            self.assertEqual(rsp.conditions[0].reason, "DexAttachReady")
            self.assertEqual(rsp.conditions[0].status, fnv1.STATUS_CONDITION_TRUE)
            self.assertIn("Rotated", rsp.conditions[0].message)
            self.assertIn("0 -> 1", rsp.conditions[0].message)
            # The secret is in the Secret only: never in a condition, event or warning.
            for text in [c.message for c in rsp.conditions] + [r.message for r in rsp.results]:
                self.assertNotIn(new, text)
                self.assertNotIn("old-secret", text)

            # The next reconcile sees the Secret it wrote and the recorded counter: nothing more happens.
            server.servicer.calls.clear()
            again = await run_attach(
                server, observed=secret_data(rendered_secret(rsp)), status={"observedRotation": 1},
                extra={"rotation": 1},
            )
            self.assertNotIn(("DeleteClient", "my-dex"), server.servicer.calls)
            self.assertEqual(rendered_secret(again)["client-secret"], new)
            self.assertFalse(warnings_of(again))

    async def test_rotation_failed_delete_leaves_the_counter_unrecorded(self):
        async with FakeDexServer() as server:
            observed, status = await self.rotation_setup(server, recorded=0)
            server.servicer.delete_client_error = (grpc.StatusCode.UNAVAILABLE, "storage down")
            rsp = await run_attach(server, observed=observed, status=status, extra={"rotation": 1})
            self.assertEqual(rsp.conditions[0].reason, "DexRotationFailed")
            self.assertEqual(rsp.conditions[0].status, fnv1.STATUS_CONDITION_FALSE)
            self.assertIn("DeleteClient failed", rsp.conditions[0].message)
            self.assertIn("storage down", rsp.conditions[0].message)
            self.assertEqual(recorded_rotation(rsp), 0)  # still the old value: the next reconcile retries
            self.assertNotIn(("CreateClient", "my-dex"), server.servicer.calls)
            self.assertEqual(server.servicer.created["my-dex"].secret, "old-secret")
            # The Secret in use is kept, byte for byte.
            kept = resource.struct_to_dict(rsp.desired.resources["oauth-credentials"].resource)
            self.assertEqual(kept["data"], observed["data"])

            # The retry, once DeleteClient works, rotates and records.
            server.servicer.delete_client_error = None
            retry = await run_attach(server, observed=observed, status=status, extra={"rotation": 1})
            self.assertEqual(retry.conditions[0].reason, "DexAttachReady")
            self.assertNotEqual(rendered_secret(retry)["client-secret"], "old-secret")
            self.assertEqual(recorded_rotation(retry), 1)

    async def test_rotation_failed_delete_with_nothing_recorded_declares_no_counter(self):
        async with FakeDexServer() as server:
            observed, status = await self.rotation_setup(server, recorded=None)
            server.servicer.delete_client_error = (grpc.StatusCode.UNAVAILABLE, "storage down")
            rsp = await run_attach(server, observed=observed, status=status, extra={"rotation": 1})
            self.assertEqual(rsp.conditions[0].reason, "DexRotationFailed")
            self.assertIsNone(recorded_rotation(rsp))

    async def test_rotation_create_failure_after_delete_recreates_the_client_on_the_next_reconcile(self):
        async with FakeDexServer() as server:
            observed, status = await self.rotation_setup(server, recorded=3)
            server.servicer.create_client_error = (grpc.StatusCode.INTERNAL, "write failed")
            rsp = await run_attach(server, observed=observed, status=status, extra={"rotation": 4})
            self.assertEqual(rsp.conditions[0].reason, "DexRotationFailed")
            self.assertIn("CreateClient failed", rsp.conditions[0].message)
            self.assertIn("not registered until the retry", rsp.conditions[0].message)
            self.assertEqual(recorded_rotation(rsp), 3)
            self.assertNotIn("my-dex", server.servicer.created)  # the delete went through

            server.servicer.create_client_error = None
            server.servicer.calls.clear()
            retry = await run_attach(server, observed=observed, status=status, extra={"rotation": 4})
            # Client absent: GetClient answers "not found", no delete, straight to CreateClient.
            self.assertEqual(server.servicer.calls, [("GetClient", "my-dex"), ("CreateClient", "my-dex")])
            self.assertEqual(retry.conditions[0].reason, "DexAttachReady")
            new = rendered_secret(retry)["client-secret"]
            self.assertNotEqual(new, "old-secret")
            self.assertEqual(server.servicer.created["my-dex"].secret, new)
            self.assertEqual(recorded_rotation(retry), 4)

    async def test_rotation_lowered_counter_also_rotates(self):
        async with FakeDexServer() as server:
            observed, status = await self.rotation_setup(server, recorded=5)
            rsp = await run_attach(server, observed=observed, status=status, extra={"rotation": 4})
            self.assertIn(("DeleteClient", "my-dex"), server.servicer.calls)
            self.assertNotEqual(rendered_secret(rsp)["client-secret"], "old-secret")
            self.assertEqual(recorded_rotation(rsp), 4)

    async def test_rotation_refuses_a_client_without_a_secret(self):
        async with FakeDexServer() as server:
            server.servicer.created["my-dex"] = dexpb.Client(id="my-dex", public=True, name="someone-elses")
            rsp = await run_attach(server, status={"observedRotation": 0}, extra={"rotation": 1})
            self.assertEqual(rsp.conditions[0].reason, "DexRotationFailed")
            self.assertNotIn(("DeleteClient", "my-dex"), server.servicer.calls)
            self.assertIn("my-dex", server.servicer.created)
            self.assertEqual(recorded_rotation(rsp), 0)

    async def test_rotation_getclient_failure_deletes_nothing(self):
        async with FakeDexServer() as server:
            observed, status = await self.rotation_setup(server, recorded=0)
            server.servicer.get_client_error = (grpc.StatusCode.UNAVAILABLE, "down")
            rsp = await run_attach(server, observed=observed, status=status, extra={"rotation": 1})
            self.assertEqual(rsp.conditions[0].reason, "DexRotationFailed")
            self.assertIn("GetClient failed", rsp.conditions[0].message)
            self.assertEqual(server.servicer.calls, [("GetClient", "my-dex")])
            self.assertEqual(recorded_rotation(rsp), 0)

    async def test_rotation_treats_only_not_found_as_an_absent_client(self):
        async with FakeDexServer() as server:
            observed, status = await self.rotation_setup(server, recorded=0)
            # An UNKNOWN error that is not "not found" is a failure, never "absent, create it".
            server.servicer.get_client_error = (grpc.StatusCode.UNKNOWN, "database is locked")
            rsp = await run_attach(server, observed=observed, status=status, extra={"rotation": 1})
            self.assertEqual(rsp.conditions[0].reason, "DexRotationFailed")
            self.assertEqual(server.servicer.calls, [("GetClient", "my-dex")])
            # Real Dex's "not found" (and a NOT_FOUND code) both mean absent.
            for err in [(grpc.StatusCode.UNKNOWN, "not found"), (grpc.StatusCode.NOT_FOUND, "client gone")]:
                with self.subTest(err=err):
                    server.servicer.created.clear()
                    server.servicer.calls.clear()
                    server.servicer.get_client_error = err
                    rsp = await run_attach(server, observed=observed, status=status, extra={"rotation": 1})
                    self.assertEqual(rsp.conditions[0].reason, "DexAttachReady")
                    self.assertEqual(server.servicer.calls, [("GetClient", "my-dex"), ("CreateClient", "my-dex")])
                    self.assertEqual(recorded_rotation(rsp), 1)

    async def test_server_mode_declares_no_rotation_status(self):
        req = fnv1.RunFunctionRequest(observed=fnv1.State(composite=fnv1.Resource(resource=xr("server", rotation=0))))
        rsp = await fn.FunctionRunner().RunFunction(req, None)
        self.assertIsNone(recorded_rotation(rsp))

    def test_xrd_declares_rotation_and_its_status(self):
        import yaml

        root = pathlib.Path(__file__).resolve().parents[3]
        xrd = yaml.safe_load((root / "xrds" / "dex.yaml").read_text())
        schema = xrd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]
        rotation = schema["properties"]["spec"]["properties"]["rotation"]
        self.assertEqual(rotation["type"], "integer")
        self.assertEqual(rotation["default"], 0)
        self.assertEqual(rotation["minimum"], 0)
        self.assertEqual(schema["properties"]["status"]["properties"]["observedRotation"]["type"], "integer")
        meta = yaml.safe_load((root / "xrds" / "dex.meta.yaml").read_text())
        reasons = {r["reason"] for c in meta["conditions"] for r in c["reasons"]}
        self.assertIn("DexRotationFailed", reasons)

if __name__ == "__main__":
    unittest.main()
