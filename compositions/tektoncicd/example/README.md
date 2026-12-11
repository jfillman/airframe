# TektonCICD Composition: render cases

`cases.yaml` lists the render cases `tools/test_compositions.py` runs against `../composition.yaml`
and compares with `expected/<case>.yaml`. No cluster is needed.

- `gate-fail`: no cluster-registry record for `example-dev`, so nothing is composed. The XR reports
  `DevClusterReady: False` and `CicdOnboarded: False` and stays vacuously Ready.
- `widget-service`: the registry record (`cluster-registry-dev-ready.yaml`) passes the gate, so the
  identity-file RepositoryFile renders and `DevClusterReady` is True.

After editing `../templates/`, run `tools/build-compositions tektoncicd`, then
`tools/test_compositions.py --update tektoncicd` and review the diff in `expected/`.

An offline render does not apply the XRD's defaults, so `type` and `registerPipelinesAsCode`, which the
fixture XR leaves unset, render as `<no value>` in `expected/widget-service.yaml`. On a cluster the API
server fills them in (`app`, `true`). Nothing here talks to GitHub; whether the file reconciles needs a
cluster with provider-github.
