# Guardian image (commit 39): the control loop (guardian.main), the kubernetes
# client, and helm for `helm rollback booking` (actions.py). kubectl is there
# for debugging from the pod. Build from the repo root:
#   docker build -f guardian/Dockerfile -t aiops-guardian:dev .
#
# Commit 48: the trained model is baked in. `make train` (the Jenkins "Train
# model" stage, before "Build images") writes guardian/model.joblib, and
# `COPY guardian/` below takes it to /srv/guardian/model.joblib. An image built
# without `make train` has no model, and the guardian uses its rules only.

# --- tools: helm and kubectl, pinned and checksum-verified (same versions as the
# ansible minikube role) -----------------------------------------------------------
FROM python:3.11-slim AS tools
ARG HELM_VERSION=v3.16.4
ARG HELM_SHA256=fc307327959aa38ed8f9f7e66d45492bb022a66c3e5da6063958254b9767d179
ARG KUBECTL_VERSION=v1.31.0
ARG KUBECTL_SHA256=7c27adc64a84d1c0cc3dcf7bf4b6e916cc00f3f576a2dbac51b318d926032437
# Python instead of curl (not in the slim image); a wrong checksum fails the build.
RUN python -c "\
import hashlib, io, sys, tarfile, urllib.request; \
get = lambda url: urllib.request.urlopen(url, timeout=120).read(); \
check = lambda data, sha, what: hashlib.sha256(data).hexdigest() == sha or sys.exit(what + ': bad sha256'); \
helm = get('https://get.helm.sh/helm-${HELM_VERSION}-linux-amd64.tar.gz'); check(helm, '${HELM_SHA256}', 'helm'); \
open('/usr/local/bin/helm', 'wb').write(tarfile.open(fileobj=io.BytesIO(helm)).extractfile('linux-amd64/helm').read()); \
kubectl = get('https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl'); check(kubectl, '${KUBECTL_SHA256}', 'kubectl'); \
open('/usr/local/bin/kubectl', 'wb').write(kubectl)" \
 && chmod 755 /usr/local/bin/helm /usr/local/bin/kubectl

# --- dependencies into a venv -------------------------------------------------------
FROM python:3.11-slim AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /venv
COPY guardian/requirements.txt /tmp/requirements.txt
RUN /venv/bin/pip install -r /tmp/requirements.txt

# --- runtime: venv + tools + code, non-root ----------------------------------------------
FROM python:3.11-slim

ENV PATH="/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp

RUN groupadd --system --gid 10001 guardian \
 && useradd --system --uid 10001 --gid guardian --no-create-home --shell /usr/sbin/nologin guardian

COPY --from=tools /usr/local/bin/helm /usr/local/bin/kubectl /usr/local/bin/
COPY --from=build /venv /venv
WORKDIR /srv
COPY guardian/ ./guardian/

USER 10001:10001

# Decision log on stdout (one JSON line per event), shipped by Filebeat.
CMD ["python", "-m", "guardian.main"]
