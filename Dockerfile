# repo-guard: one image for the server and for the runner.
#
# The image is built on Renovate's own image, because the runner starts Renovate
# unchanged as a separate program. Every base image is named by tag and digest.
# The "-full" image carries the package managers, so Renovate does not download them
# from github.com (which limits anonymous requests) when it renews a lock file.
ARG RENOVATE_IMAGE=ghcr.io/renovatebot/renovate:45.16.3-full@sha256:89a18e5d6a523270b08b1290a92e778338b5a85efeed2c3f17844881507470f7
ARG NODE_IMAGE=docker.io/library/node:24-alpine@sha256:c20202e30389495313c0525dea9595a486ff2b09dda6bdf40bf95706e2498a54
ARG ALPINE_IMAGE=docker.io/library/alpine:3.22@sha256:49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f
ARG SYFT_IMAGE=ghcr.io/anchore/syft:v1.57.2@sha256:e97e20b6e6d1699c60296b66ab337941724f9bd06ac279d893eda89601fc4b2a
# "syft" puts the SBOM tool into the image; "none" leaves it out.
ARG SBOM=syft

# --- the web app -------------------------------------------------------------------
FROM ${NODE_IMAGE} AS web
WORKDIR /build/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
# The build writes to ../src/repo_guard/server/static.
RUN npm run build

# --- the relay: the one program of ours that runs inside a sandbox -------------------
FROM ${ALPINE_IMAGE} AS relay
RUN apk add --no-cache gcc musl-dev
COPY sandbox/relay.c /relay.c
RUN cc -static -O2 -Wall -Wextra -Werror -o /relay /relay.c

# --- the SBOM tool -------------------------------------------------------------------
FROM ${UV_IMAGE} AS uv
FROM ${SYFT_IMAGE} AS syft-image
FROM ${ALPINE_IMAGE} AS sbom-none
RUN mkdir /out
FROM ${ALPINE_IMAGE} AS sbom-syft
COPY --from=syft-image /syft /out/syft
FROM sbom-${SBOM} AS sbom

# --- Python and repo-guard, with the locked dependencies ---------------------------
FROM ${RENOVATE_IMAGE} AS python
USER root
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_INSTALL_DIR=/opt/repo-guard/python \
    UV_PROJECT_ENVIRONMENT=/opt/repo-guard/venv \
    UV_PYTHON_PREFERENCE=only-managed \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1
WORKDIR /build
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src/ src/
COPY --from=web /build/src/repo_guard/server/static/ src/repo_guard/server/static/
RUN uv sync --frozen --no-dev --no-editable

# --- the image -----------------------------------------------------------------------
FROM ${RENOVATE_IMAGE}
USER root
# Podman runs the sandboxes of a runner, and bubblewrap the cage around Renovate. The user "ubuntu" (12021) of Renovate's image
# gets the ids below its own and above it for the containers it starts. The two id-map
# helpers get one file capability each instead of the setuid bit: so they keep the
# caller's own user id and work in a container without extra capabilities.
# The user "nested" (12022) has no such ids: a runner started with --nested is in a
# container that forbids the helpers (no-new-privileges), and Podman must not try them.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bubblewrap podman fuse-overlayfs uidmap libcap2-bin \
    && rm -rf /var/lib/apt/lists/* \
    && chmod u-s /usr/bin/newuidmap /usr/bin/newgidmap \
    && setcap cap_setuid+ep /usr/bin/newuidmap \
    && setcap cap_setgid+ep /usr/bin/newgidmap \
    && useradd --uid 12022 --gid 0 --create-home nested \
    && printf 'ubuntu:1:12020\nubuntu:12022:53514\n' > /etc/subuid \
    && cp /etc/subuid /etc/subgid \
    && mkdir -p /data /handover /work /var/lib/repo-guard/sandboxes \
    && chown 12021:0 /data /handover /work /var/lib/repo-guard/sandboxes \
    && chmod 0770 /work /var/lib/repo-guard/sandboxes
COPY container/containers.conf container/storage.conf container/storage-nested.conf /etc/containers/
COPY --from=python /opt/repo-guard /opt/repo-guard
COPY --from=relay /relay /usr/local/libexec/repo-guard/relay
COPY --from=sbom /out/ /usr/local/bin/
RUN ln -s /opt/repo-guard/venv/bin/repo-guard /usr/local/bin/repo-guard
COPY LICENSE NOTICE /usr/share/doc/repo-guard/

USER 12021
WORKDIR /work
ENV REPO_GUARD_DATA=/data \
    REPO_GUARD_WORK=/work \
    PYTHONUNBUFFERED=1
VOLUME ["/data", "/work", "/var/lib/repo-guard/sandboxes"]
EXPOSE 8443
ENTRYPOINT ["repo-guard"]
CMD ["server"]
