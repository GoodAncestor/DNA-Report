# syntax=docker/dockerfile:1.7
# DNA-Report web front door. Built by GitHub Actions and pushed to a registry;
# Coolify on the Hetzner box pulls the finished image so the mild-CPU box never
# runs a build.
#
# biocore, methylask and geneask are PUBLIC repos (verified 2026-08-03), so the
# git-source installs below need no authentication. The token plumbing is kept
# anyway: it is guarded by `[ -s /run/secrets/git_token ]` and no-ops when unset,
# so it costs nothing today and is what keeps this build working the moment any
# of them goes private again. Do not read its presence as evidence that they are
# private — this comment said they were long after they stopped being.
#
# SECURITY (still load-bearing if a token is ever supplied): it is passed as a
# BuildKit SECRET (--mount=type=secret), NOT a build-arg. A build-arg's resolved
# value is recorded in the image's layer-history metadata (visible via
# `docker history --no-trunc`) even after being unset in the same layer — so a
# build-arg token leaks the moment the image is public. A secret mount is exposed
# only as a tmpfs file for the duration of that one RUN and never lands in any
# layer or the history. The image is therefore safe to publish publicly.
FROM python:3.12-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

# git: resolve the git-source deps at build time.
# bcftools: GeneAsk's trait-table screen shells out to it (the ClinVar screen uses
#   pysam and needs no system tool; bcftools is here for the rsid trait path).
RUN apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends git bcftools \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . /app

# Install the app + its web extra. The three sibling deps (biocore, methylask,
# geneask) resolve via git — unauthenticated while those repos are public, and
# via the mounted secret if one is supplied. git's insteadOf rewrite is scoped to
# a throwaway HOME under the mount so no credential config persists into the
# image either.
RUN --mount=type=secret,id=git_token \
    sh -c 'set -e; \
      if [ -s /run/secrets/git_token ]; then \
        export HOME=/tmp/gitcfg; mkdir -p "$HOME"; \
        git config --global url."https://x-access-token:$(cat /run/secrets/git_token)@github.com/".insteadOf "https://github.com/"; \
      fi; \
      pip install --no-cache-dir --constraint requirements-web.lock ".[web]"; \
      python tools/lock_runtime.py web --verify requirements-web.lock; \
      pip check; \
      rm -rf /tmp/gitcfg'

# Build identity, surfaced by /health so a deploy can be confirmed with one
# request. Declared AFTER the pip install on purpose: BUILD_TIME changes on every
# build, so an ARG placed above would invalidate the install layer and force a
# full dependency rebuild on each workflow_dispatch re-run of the same commit.
ARG GIT_COMMIT=unknown
ARG BUILD_TIME=unknown
ENV DNAREPORT_COMMIT=$GIT_COMMIT \
    DNAREPORT_BUILD_TIME=$BUILD_TIME \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
LABEL org.opencontainers.image.revision=$GIT_COMMIT

RUN groupadd --gid 10001 dnareport \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin dnareport \
    && install -d -o 10001 -g 10001 /data/annotation_cache /data/ewas_cache /data/alphagenome
USER 10001:10001

EXPOSE 8000
# the light front door; heavy work is enqueued to workers, so 2 workers is plenty.
# Port 8000 matches the cloudflared tunnel ingress target (service: http://app:8000).
CMD ["uvicorn", "dnareport.web:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2", "--no-access-log", "--limit-concurrency", "40"]
