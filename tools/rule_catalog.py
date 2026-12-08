"""CON-1: the catalog of every rule id `tools/airframe-validate` can emit, with a title and a description.

Published in contract/airframe-contract.json under the optional `rules` key (tools/contract.py). The ids
themselves are emitted by tools/airframe-validate and tools/deadend_rules.py; tools/test_rule_catalog.py
reads those two files, collects every rule id they emit, and fails if one is missing here (or if an entry
here is no longer emitted anywhere).
"""

RULES = {
    "AF-CLUSTER-001": {
        "title": "devClusterName was removed",
        "description": "A values file still sets devClusterName. The chart no longer compares cluster names; the dev-vs-upper "
                       "decision is clusterType, the cluster's registry type. Delete the key.",
    },
    "AF-COMP-001": {
        "title": "Unknown component type",
        "description": "A components[] entry has a type that is not one of the chart's known component kinds.",
    },
    "AF-COMP-002": {
        "title": "fromComponent reference does not resolve",
        "description": "An env[].fromComponent reference names a components[] entry that does not exist, or an output the "
                       "component type does not declare.",
    },
    "AF-COMP-003": {
        "title": "Hand-written reference to a component's own output (warning)",
        "description": "A valueFrom secretKeyRef or configMapKeyRef name matches the naming convention of a components[] "
                       "entry's own output. Use fromComponent instead.",
    },
    "AF-ENV-001": {
        "title": "envName looks like a pipeline stage",
        "description": "envName is build, test, deploy or release. Name the environment (dev, staging, prod, a PR number), "
                       "not a stage of the release process.",
    },
    "AF-OWNER-001": {
        "title": "Release-owned key in a human-owned file, or the reverse",
        "description": "release, releaseTracking and the deprecated rollout.image belong in the release file the release "
                       "pipeline writes; a release file holds nothing else.",
    },
    "AF-RENDER-001": {
        "title": "Helm render failed",
        "description": "The chart failed to render with the values file. The message names the value to fix.",
    },
    "AF-SCHEMA-001": {
        "title": "Unknown key",
        "description": "A key is not in the schema (values.schema.json for a values file, the XRD for an XR request). The hint "
                       "names the closest real key.",
    },
    "AF-SCHEMA-002": {
        "title": "Wrong type or value, or not valid YAML",
        "description": "A value does not satisfy its schema (type, enum, required), or the file is not valid YAML.",
    },
    "AF-SECRET-001": {
        "title": "Secret-shaped literal",
        "description": "An env value or configMaps entry looks like a secret (cloud access key, token, private key, JWT). "
                       "Secrets are references, never literal values.",
    },
    "AF-SVC-001": {
        "title": "Hand-written in-cluster Service URL (warning)",
        "description": "An env value hand-writes another app's in-cluster Service URL. Use fromService (or fromComponent "
                       "for a component's own Service) so the platform resolves it.",
    },
    "AF-XR-001": {
        "title": "Wrong XR apiVersion",
        "description": "An XR request's apiVersion is not catalog.hangar.io/v1alpha1; the retired catalog.idp.io group is "
                       "named when it is the cause.",
    },
    "AF-XR-002": {
        "title": "Unknown XR kind",
        "description": "An XR request's kind is not a kind any Airframe XRD serves. The hint names the closest real kind.",
    },
    "AF-XR-003": {
        "title": "Malformed XR request",
        "description": "An XR request is not a YAML mapping, holds no document, or has no metadata.name.",
    },
    "AF-XR-004": {
        "title": "XR metadata.namespace is not set (warning)",
        "description": "Fine under the xr-requests Application, which supplies the namespace; set it if the file is ever "
                       "applied by hand.",
    },
}
