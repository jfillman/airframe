#!/usr/bin/env bash
# Starts a function's runtime image and fails unless it serves gRPC's port.
# usage: functions/smoke-image.sh <image tar> <platform, e.g. linux/arm64>
set -euo pipefail
tar="$1" platform="$2" port=9443

# An untagged image loads as "Loaded image ID: sha256:...", a tagged one as "Loaded image: name:tag".
image="$(docker load -i "${tar}" | sed -nE 's/^Loaded image( ID)?: //p' | tail -1)"
[ -n "${image}" ] || { echo "::error::docker load named no image"; exit 1; }

# The entry point imports the function, grpc and protobuf before it prints its help.
docker run --rm --platform "${platform}" "${image}" --help

# main.py catches a failed start and exits 0, so look at the port, not the exit code. Host network: with a published port,
# Docker's own proxy would accept the connection whether or not the function listens.
if (exec 3<>"/dev/tcp/127.0.0.1/${port}") 2>/dev/null; then echo "::error::port ${port} is already in use"; exit 1; fi
id="$(docker run -d --network host --platform "${platform}" "${image}" --insecure --address "127.0.0.1:${port}")"
trap 'docker rm -f "${id}" >/dev/null' EXIT
for _ in $(seq 60); do
  if (exec 3<>"/dev/tcp/127.0.0.1/${port}") 2>/dev/null; then echo "ok: ${platform} serves on ${port}"; exit 0; fi
  [ "$(docker inspect -f '{{.State.Running}}' "${id}")" = true ] || break
  sleep 1
done
docker logs "${id}"
echo "::error::the ${platform} image does not serve on ${port}"
exit 1
