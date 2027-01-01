# syntax=docker/dockerfile:1

# The two stages move together: the venv built here only starts on a runtime stage with the same Debian release and
# Python minor version (Debian 13 and python3-debian13: Python 3.13). CI starts the image (functions/smoke-image.sh).
FROM debian:13-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS build

RUN --mount=type=cache,target=/var/lib/apt/lists \
    --mount=type=cache,target=/var/cache/apt \
    rm -f /etc/apt/apt.conf.d/docker-clean \
    && apt-get update \
    && apt-get install --no-install-recommends --yes python3-venv git

# Don't write .pyc bytecode files. These speed up imports when the program is
# loaded. There's no point doing that in a container where they'll never be
# persisted across restarts.
ENV PYTHONDONTWRITEBYTECODE=true

# Build the wheel via pip's own PEP517 isolated build (which invokes
# hatchling, our [build-system].requires backend, in its own throwaway venv
# that pip manages itself) rather than `hatch build` directly. Hit a real,
# reproducible bug here: hatch 1.16.5's own build-env creation
# (hatch/env/virtual.py's activate(), which now goes through an "expose_uv"
# path) silently failed to produce a usable venv on the Debian 12 base image -
# `Creating environment: hatch-build` prints, then immediately "OSError:
# Unable to locate executables directory" - even though a plain `python3 -m
# venv` in the same image works fine, confirmed directly. Sidesteps hatch's
# own environment-management code entirely; hatchling still does the actual
# building either way, since pyproject.toml's build-system.requires names it.
WORKDIR /build
RUN --mount=target=. \
    --mount=type=cache,target=/root/.cache/pip \
    python3 -m venv /venv/build \
    && /venv/build/bin/pip wheel . --no-deps --wheel-dir /whl

# Create a fresh venv and install only the function wheel into it.
RUN --mount=type=cache,target=/root/.cache/pip \
    python3 -m venv /venv/fn \
    && /venv/fn/bin/pip install /whl/*.whl

# Copy the function venv to our runtime stage. It's important that the path be
# the same as in the build stage, to avoid shebang paths and symlinks breaking. 
FROM gcr.io/distroless/python3-debian13@sha256:d8a7b1a5a8bacc87574b8e37fafaa834f87acfca20ee2cbeddda6f4c8fa4764d AS image
WORKDIR /
COPY --from=build /venv/fn /venv/fn
EXPOSE 9443
USER nonroot:nonroot
ENTRYPOINT ["/venv/fn/bin/function"]
