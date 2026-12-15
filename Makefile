# AIOps Guardian — every pipeline stage is a make target, so each one can be
# run by hand when debugging. Targets marked "commit N" are placeholders that
# get filled in by that commit of the implementation guide.

SHELL := /bin/bash
.DEFAULT_GOAL := help

DOCKER_USER ?= changeme
TAG         ?= $(shell git rev-parse --short=12 HEAD 2>/dev/null || echo dev)
# Empty = Docker Hub. Set to e.g. localhost:5000 to try `make push` against a local registry.
REGISTRY    ?=
APP_IMAGE   := $(if $(REGISTRY),$(REGISTRY)/)$(DOCKER_USER)/booking-api
GUARD_IMAGE := $(if $(REGISTRY),$(REGISTRY)/)$(DOCKER_USER)/aiops-guardian
# The guardian image joins `make images` / `make push` once guardian/Dockerfile exists.
IMAGES      := $(APP_IMAGE) $(if $(wildcard guardian/Dockerfile),$(GUARD_IMAGE))
# Docker Compose v2 plugin if present, else the standalone binary
COMPOSE     ?= $(shell docker compose version >/dev/null 2>&1 && echo "docker compose" || echo docker-compose)
DEV_COMPOSE := $(COMPOSE) -f docker-compose.dev.yml --env-file .env
# Python code ruff checks; guardian/ and ml/ join automatically once they exist.
LINT_PATHS  := app $(wildcard guardian ml)
# Deploys (commit 21). DEFAULT_FLOOR is the HPA floor on a first install (matches
# helm/booking values); the pipeline passes DEPLOY_BY=jenkins.
KUBECTL        ?= kubectl
HELM           ?= helm
NAMESPACE      := booking
DEFAULT_FLOOR  := 2
DEPLOY_BY      ?= manual
DEPLOY_TIMEOUT ?= 5m
# Vault (commit 25). Linux: the vault role exposes Vault on this NodePort of the
# Minikube node, found through the kubeconfig. macOS/Windows: run
# `make vault-forward` and set VAULT_ADDR=http://127.0.0.1:8200 (for Jenkins:
# a global environment variable). Only evaluated by the targets that use it.
VAULT_NODEPORT ?= 30820
VAULT_ADDR     ?= http://$(shell $(KUBECTL) get nodes -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}' 2>/dev/null):$(VAULT_NODEPORT)
# Load tests (commit 32). k6 from PATH if installed, else the pinned image with
# host networking (Linux; it reaches the Minikube IP). BOOKING_URL is the
# booking-api NodePort; macOS/Windows: BOOKING_URL=$$(minikube service -n booking booking-api --url).
K6_IMAGE         ?= grafana/k6:0.54.0
K6               ?= $(shell command -v k6 >/dev/null 2>&1 && echo k6 || echo "docker run --rm -i --network host -u $$(id -u):$$(id -g) -v $(CURDIR)/load:$(CURDIR)/load:ro -w $(CURDIR) $(K6_IMAGE)")
BOOKING_NODEPORT ?= 30080
BOOKING_URL      ?= http://$(shell $(KUBECTL) get nodes -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}' 2>/dev/null):$(BOOKING_NODEPORT)

define todo
	@echo "make $@: not implemented yet (added in commit $(1))" >&2; exit 1
endef

.PHONY: help versions \
        dev-up dev-down \
        lint test ci-clean \
        train \
        images push check-docker-user check-blocked \
        deploy-booking booking-health jenkins-kube-access deploy-guardian smoke load-steady load-rush load-rush-short collect filebeat \
        vault-forward vault-dockerhub-user \
        guardian-pause guardian-resume guardian-dry-run guardian-live guardian-status \
        demo-reset

##@ General

help: ## List all targets
	@awk 'BEGIN {FS = ":.*##"; printf "\nUsage: make \033[36m<target>\033[0m [TAG=<sha>] [DOCKER_USER=<user>]\n"} \
		/^[a-zA-Z0-9_-]+:.*?##/ { printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2 } \
		/^##@/ { printf "\n\033[1m%s\033[0m\n", substr($$0, 5) }' $(MAKEFILE_LIST)
	@echo

versions: ## Print installed tool versions to compare with the README
	@for c in "python3 --version" "docker --version" "minikube version --short" \
	          "kubectl version --client" "helm version --short" \
	          "ansible --version" "k6 version"; do \
		bin=$${c%% *}; \
		if command -v $$bin >/dev/null 2>&1; then \
			printf "%-10s %s\n" "$$bin" "$$($$c 2>/dev/null | head -n1)"; \
		else \
			printf "%-10s %s\n" "$$bin" "NOT INSTALLED"; \
		fi; \
	done
	@printf "%-10s %s\n" "sklearn" "$$(python3 -c 'import sklearn; print(sklearn.__version__)' 2>/dev/null || echo 'NOT INSTALLED')"

##@ Local development

dev-up: .env ## Build and start the app + Postgres (app on localhost:8000)
	$(DEV_COMPOSE) up -d --build --wait

dev-down: ## Stop the dev compose stack (keeps the DB volume)
	$(DEV_COMPOSE) down

.env:
	@echo "No .env found: creating it from .env.example" >&2
	cp .env.example .env

##@ Quality

lint: .env ## Run ruff (rules in ruff.toml) in the test image; no DB needed
	$(DEV_COMPOSE) --profile test run --rm --build --no-deps test ruff check --no-cache $(LINT_PATHS)

test: .env ## Run tests in a Python 3.11 container with Postgres (ARGS="-k admin" to filter)
	$(DEV_COMPOSE) --profile test run --rm --build test pytest $(ARGS)

ci-clean: .env ## Remove a CI build's containers and volumes (only when COMPOSE_PROJECT_NAME=aiops-ci-*)
	@case "$$COMPOSE_PROJECT_NAME" in \
		aiops-ci-*) ;; \
		*) echo "ci-clean: refusing: COMPOSE_PROJECT_NAME must start with aiops-ci- (got '$$COMPOSE_PROJECT_NAME')." \
		        "This guard keeps it from deleting the dev database." >&2; exit 1;; \
	esac
	$(DEV_COMPOSE) --profile test down -v --remove-orphans

##@ Build and release

# The gate (commit 48): the build fails if the 4-fold cross-validated accuracy
# (ml/train.py, commit 47) is below MIN_ACCURACY. Set from the first real
# result, 0.97 ± 0.04 on 41 runs (docs/guardian.md): 0.90 is just below the
# worst fold (0.91). Training is seeded, so the same data and code always give
# the same score: the gate trips only when a change to the data, the features
# or ml/ makes the model worse. Runs in the test image (it has scikit-learn) as
# the calling user, and writes guardian/model.joblib, which `make images` bakes
# into the guardian image. A failed gate writes no model.
MIN_ACCURACY ?= 0.90

train: .env ## Train the ML model, fail if CV accuracy < MIN_ACCURACY; writes guardian/model.joblib (commit 48)
	$(DEV_COMPOSE) --profile test run --rm --build --no-deps -u $$(id -u):$$(id -g) \
		-v $(CURDIR)/guardian:/out test \
		python -m ml.train --out /out/model.joblib --min-accuracy $(MIN_ACCURACY)

images: check-docker-user ## Build app (and guardian) images tagged $(TAG) and latest
	docker build -f app/Dockerfile \
		--build-arg APP_VERSION=$(TAG) \
		--label org.opencontainers.image.revision=$$(git rev-parse HEAD 2>/dev/null || echo unknown) \
		--label org.opencontainers.image.source=https://github.com/Manav9547/AIOps-Guardian \
		-t $(APP_IMAGE):$(TAG) -t $(APP_IMAGE):latest .
ifneq ($(wildcard guardian/Dockerfile),)
	@[ -f guardian/model.joblib ] || echo "images: no guardian/model.joblib (make train): the guardian image gets no model, rules only" >&2
	docker build -f guardian/Dockerfile -t $(GUARD_IMAGE):$(TAG) -t $(GUARD_IMAGE):latest .
endif

# Where the Docker Hub token comes from, first match wins:
#   VAULT_ROLE_ID + VAULT_SECRET_ID set (Jenkins, commit 25): read from Vault,
#       secret/jenkins/dockerhub, with the read-only AppRole;
#   DOCKERHUB_TOKEN set: used as is;
#   neither: your own `docker login`.
# With a token, it logs in to a throwaway DOCKER_CONFIG that is deleted
# afterwards, so the token never stays on disk.
push: check-docker-user ## Push $(TAG) and latest to Docker Hub (token from Vault, DOCKERHUB_TOKEN or your docker login)
	@set -eu; \
	if [ -n "$${VAULT_ROLE_ID:-}" ]; then \
		echo "push: Docker Hub credentials from Vault ($(VAULT_ADDR))"; \
		{ read -r hub_user; read -r DOCKERHUB_TOKEN; } < <(VAULT_ADDR="$(VAULT_ADDR)" ci/vault-kv.sh jenkins/dockerhub username token) || true; \
		[ -n "$${DOCKERHUB_TOKEN:-}" ] || { echo "push: could not read the Docker Hub token from Vault" >&2; exit 1; }; \
		[ "$$hub_user" = "$(DOCKER_USER)" ] || { echo "push: Vault holds Docker Hub user '$$hub_user', but the images are named for '$(DOCKER_USER)'" >&2; exit 1; }; \
	fi; \
	if [ -n "$${DOCKERHUB_TOKEN:-}" ]; then \
		export DOCKER_CONFIG="$$(mktemp -d)"; \
		trap 'rm -rf "$$DOCKER_CONFIG"' EXIT; \
		printf '%s' "$$DOCKERHUB_TOKEN" | docker login $(REGISTRY) -u "$(DOCKER_USER)" --password-stdin; \
	fi; \
	for img in $(IMAGES); do \
		echo "pushing $$img:$(TAG) and $$img:latest"; \
		docker push "$$img:$(TAG)"; \
		docker push "$$img:latest"; \
	done

# Prints the Docker Hub username stored in Vault (public: it is in the image
# name). Jenkins sets DOCKER_USER from it, so the credential lives only in Vault.
vault-dockerhub-user:
	@VAULT_ADDR="$(VAULT_ADDR)" ci/vault-kv.sh jenkins/dockerhub username

check-docker-user:
	@if [ "$(DOCKER_USER)" = changeme ] || [ -z "$(DOCKER_USER)" ]; then \
		echo "Set DOCKER_USER to your Docker Hub username: make $(MAKECMDGOALS) DOCKER_USER=<user>" >&2; exit 1; \
	fi

# Commit 41. The guardian adds the tag of every release it rolls back to the
# booking/blocked-versions ConfigMap (commit 40, one key per tag). No ConfigMap
# yet = nothing blocked. Any other error stops the build: a check that cannot
# run must not let a blocked tag through.
check-blocked: ## Fail if $(TAG) is in booking/blocked-versions (the guardian rolled it back)
	@set -euo pipefail; \
	[[ "$(TAG)" =~ ^[A-Za-z0-9._-]+$$ ]] || { echo "check-blocked: odd image tag '$(TAG)'" >&2; exit 1; }; \
	if ! entry=$$($(KUBECTL) -n $(NAMESPACE) get configmap blocked-versions \
			-o "jsonpath={.data['$(TAG)']}" 2>&1); then \
		if grep -q NotFound <<<"$$entry"; then echo "check-blocked: $(TAG) ok (no blocked-versions yet)"; exit 0; fi; \
		echo "check-blocked: cannot read blocked-versions, not deploying: $$entry" >&2; exit 1; \
	fi; \
	if [ -z "$$entry" ]; then echo "check-blocked: $(TAG) ok (not blocked)"; exit 0; fi; \
	echo "check-blocked: REFUSING TO DEPLOY $(TAG): the guardian rolled this release back." >&2; \
	echo "  $$entry" >&2; \
	echo "  Fix the bug and push a new commit (new tag). To deploy this exact build anyway:" >&2; \
	echo "    kubectl -n guardian exec deploy/guardian -- python -m guardian.actions unblock $(TAG) --apply" >&2; \
	exit 1

##@ Deploy

# Commit 21. The floor is the HPA's live minReplicas: the guardian raises it under
# overload, and a deploy must hand it back to helm or the upgrade would reset it.
# Only "HPA not found" (first install) falls back to the default; any other error
# stops the deploy rather than silently undoing the guardian's floor.
deploy-booking: check-docker-user ## helm upgrade booking to $(TAG), keeping the live HPA floor; fails unless /health is 200
	@set -euo pipefail; \
	if floor=$$($(KUBECTL) -n $(NAMESPACE) get hpa booking-api -o jsonpath='{.spec.minReplicas}' 2>&1); then :; \
	elif grep -q NotFound <<<"$$floor"; then floor=$(DEFAULT_FLOOR); \
	else echo "deploy-booking: cannot read the HPA floor, not deploying: $$floor" >&2; exit 1; fi; \
	echo "deploy-booking: $(APP_IMAGE):$(TAG), HPA floor $$floor, by $(DEPLOY_BY)"; \
	$(HELM) upgrade --install booking helm/booking -n $(NAMESPACE) --create-namespace \
		--set image.repository=$(APP_IMAGE) \
		--set-string image.tag=$(TAG) \
		--set hpa.minReplicas=$$floor \
		--set-string deploy.at=$$(date +%s) \
		--set-string deploy.by=$(DEPLOY_BY) \
		--wait --timeout $(DEPLOY_TIMEOUT)
	@$(MAKE) --no-print-directory booking-health

# Goes through the Kubernetes API's service proxy, so it needs no port-forward,
# NodePort or minikube binary: only the kubeconfig the deploy already uses.
booking-health: ## GET /health of the booking-api Service in the cluster; fails unless 200
	@for i in 1 2 3 4 5; do \
		if body=$$($(KUBECTL) -n $(NAMESPACE) get --raw \
			"/api/v1/namespaces/$(NAMESPACE)/services/booking-api:http/proxy/health" 2>&1); then \
			echo "booking-health: $$body"; exit 0; \
		fi; \
		echo "booking-health: attempt $$i/5 failed: $$body" >&2; sleep 3; \
	done; \
	echo "booking-health: /health is not 200 after the deploy" >&2; exit 1

# One-time setup on Linux, where Jenkins runs as its own `jenkins` user: give it
# kubectl, helm and a copy of this machine's Minikube kubeconfig (certificates
# embedded). Run again after `minikube delete`, which creates new certificates.
jenkins-kube-access: ## (sudo) let the jenkins user run kubectl/helm against this Minikube
	@set -euo pipefail; \
	home=$$(getent passwd jenkins | cut -d: -f6); \
	[ -n "$$home" ] || { echo "no jenkins user on this machine" >&2; exit 1; }; \
	tmp=$$(mktemp); trap 'rm -f "$$tmp"' EXIT; \
	$(KUBECTL) config view --flatten --minify --context minikube > "$$tmp"; \
	sudo install -d -o jenkins -g jenkins -m 700 "$$home/.kube"; \
	sudo install -o jenkins -g jenkins -m 600 "$$tmp" "$$home/.kube/config"; \
	sudo install -m 755 "$$(command -v $(KUBECTL))" "$$(command -v $(HELM))" /usr/local/bin/; \
	echo "check as the jenkins user:"; \
	sudo -u jenkins -H kubectl get nodes; \
	sudo -u jenkins -H helm list -n $(NAMESPACE)

# Commit 39. Its own release in namespace guardian: never touches the booking
# release or its aiops/deployed-at stamp. guardian-control (pause, dry-run)
# keeps its live values (helm/guardian). Done when the new pod has logged its
# first decision, i.e. one full sense-diagnose cycle worked.
deploy-guardian: check-docker-user ## helm upgrade the guardian release to $(TAG); fails unless its loop logs a decision
	@set -euo pipefail; \
	echo "deploy-guardian: $(GUARD_IMAGE):$(TAG)"; \
	$(HELM) upgrade --install guardian helm/guardian -n guardian --create-namespace \
		--set image.repository=$(GUARD_IMAGE) \
		--set-string image.tag=$(TAG) \
		--wait --timeout $(DEPLOY_TIMEOUT); \
	for i in $$(seq 1 20); do \
		if line=$$($(KUBECTL) -n guardian logs deploy/guardian -c guardian 2>/dev/null | grep -m1 -E '"event": "decision"'); then \
			echo "deploy-guardian: first decision: $$line" | cut -c1-300; exit 0; \
		fi; sleep 3; \
	done; \
	echo "deploy-guardian: no decision logged within 60 s; last lines:" >&2; \
	$(KUBECTL) -n guardian logs deploy/guardian -c guardian --tail=15 >&2 || true; exit 1

# Commit 32. Every endpoint, zero failed requests allowed; fails the build otherwise.
# Checkpoint 3 (during a rollout): make smoke SMOKE_DURATION=3m
smoke: ## Post-deploy smoke test with k6: every endpoint, no failed request (SMOKE_DURATION=30s)
	$(K6) run --quiet -e BASE_URL=$(BOOKING_URL) \
		$(if $(SMOKE_DURATION),-e SMOKE_DURATION=$(SMOKE_DURATION)) load/smoke.js

load-steady: ## Constant load for the baseline (STEADY_RPS=8, STEADY_DURATION=5m)
	$(K6) run -e BASE_URL=$(BOOKING_URL) \
		$(if $(STEADY_RPS),-e STEADY_RPS=$(STEADY_RPS)) $(if $(STEADY_DURATION),-e STEADY_DURATION=$(STEADY_DURATION)) \
		load/steady.js

# Commit 42: before k6 starts, the run is recorded in guardian/guardian-loadprofile:
# its start is the "midnight" of the guardian's day clock, and the list of runs
# is what the seasonal pre-scaler learns from (finished runs only). Without the
# guardian namespace the load still runs.
load-rush: ## One day compressed into 10 min with a peak at 10:00 (RUSH_PEAK_RPS, RUSH_MINUTES)
	@set -euo pipefail; \
	start=$$(date +%s); secs=$$(( $(or $(RUSH_MINUTES),10) * 60 )); \
	runs=$$($(KUBECTL) -n guardian get configmap guardian-loadprofile -o jsonpath='{.data.runs}' 2>/dev/null || true); \
	runs=$$(echo $$runs $$start:$$secs | tr ' ' '\n' | tail -n 20 | xargs); \
	if $(KUBECTL) -n guardian create configmap guardian-loadprofile --dry-run=client -o yaml \
			--from-literal=day_start=$$start --from-literal=day_seconds=$$secs --from-literal=runs="$$runs" \
		| $(KUBECTL) label --local -f - app.kubernetes.io/part-of=aiops-guardian -o yaml \
		| $(KUBECTL) apply -f - >/dev/null 2>&1; then \
		echo "load-rush: day starts $$start ($$secs s); guardian-loadprofile has $$(wc -w <<<"$$runs") run(s)"; \
	else echo "load-rush: could not record the run in guardian/guardian-loadprofile (no pre-scaling)" >&2; fi
	$(K6) run -e BASE_URL=$(BOOKING_URL) \
		$(if $(RUSH_PEAK_RPS),-e RUSH_PEAK_RPS=$(RUSH_PEAK_RPS)) $(if $(RUSH_MINUTES),-e RUSH_MINUTES=$(RUSH_MINUTES)) \
		load/rush.js

# Commit 45. Not recorded in guardian-loadprofile: training runs must not teach
# the pre-scaler (commit 42) a 5-minute day.
load-rush-short: ## 5-min compressed day for ML collection: normal + overload windows (STEADY_RPS, RUSH_PEAK_RPS)
	$(K6) run -e BASE_URL=$(BOOKING_URL) \
		$(if $(STEADY_RPS),-e STEADY_RPS=$(STEADY_RPS)) $(if $(RUSH_PEAK_RPS),-e RUSH_PEAK_RPS=$(RUSH_PEAK_RPS)) \
		load/rush-short.js

collect: ## Collect labelled ML windows, ~70 min: PART=1|2 LEAK_TAG=<sha> BAD_TAG=<sha> (commit 45)
	$(or $(PYTHON),python3) -m ml.collect --part $(PART) --leak-tag $(LEAK_TAG) --bad-tag $(BAD_TAG) $(ARGS)

# For hosts that cannot reach the Minikube IP (Docker Desktop on macOS/Windows):
# keep it running in a terminal while Jenkins builds or while you use the UI.
vault-forward: ## Port-forward Vault to localhost:8200 (macOS/Windows; Linux uses NodePort $(VAULT_NODEPORT))
	@echo "Vault on http://127.0.0.1:8200 (Ctrl-C to stop). Root token for the UI:"
	@echo "  kubectl -n vault get secret vault-seed -o jsonpath='{.data.root-token}' | base64 -d; echo"
	$(KUBECTL) -n vault port-forward svc/vault 8200:8200

##@ Observability

filebeat: ## Ship booking/guardian pod logs to Logstash on this machine (commit 28; needs ELK up)
	$(KUBECTL) apply -f k8s/filebeat.yaml
	$(KUBECTL) -n monitoring rollout status daemonset/filebeat --timeout=180s

##@ Guardian control

# Commit 44. These edit guardian/guardian-control (helm/guardian); the guardian
# reads it at the start of every 10 s cycle (guardian/control.py) and logs a
# "control" event when it changes. Each target waits for that event, so when it
# returns the guardian has obeyed. An action already running (e.g. a rollback)
# finishes first. Pause also stops the seasonal pre-scaler (commit 42).
# $(1) key, $(2) value, $(3) what it means.
define guardian_control
	@set -euo pipefail; \
	cur=$$($(KUBECTL) -n guardian get configmap guardian-control -o jsonpath='{.data.$(1)}' 2>&1) \
		|| { echo "$@: cannot read guardian/guardian-control (is the guardian deployed?): $$cur" >&2; exit 1; }; \
	if [ "$$cur" = "$(2)" ]; then echo "$@: already $(1)=$(2): $(3)"; exit 0; fi; \
	since=$$(date -u +%Y-%m-%dT%H:%M:%SZ); t0=$$(date +%s); \
	$(KUBECTL) -n guardian patch configmap guardian-control --type merge -p '{"data":{"$(1)":"$(2)"}}' >/dev/null; \
	for i in $$(seq 1 30); do \
		if $(KUBECTL) -n guardian logs deploy/guardian -c guardian --since-time=$$since 2>/dev/null \
				| grep -q -E '"event": "control".*"$(1)": $(2)'; then \
			echo "$@: $(1)=$(2), confirmed by the guardian after $$(( $$(date +%s) - t0 )) s: $(3)"; exit 0; \
		fi; \
		sleep 1; \
	done; \
	echo "$@: $(1)=$(2) is set, but the guardian has not confirmed it within 30 s (is it running?)" >&2; exit 1
endef

guardian-pause: ## Stop all guardian actions within one cycle (decisions are still logged)
	$(call guardian_control,paused,true,no actions until make guardian-resume)

guardian-resume: ## Resume guardian actions
	$(call guardian_control,paused,false,acting again)

guardian-dry-run: ## Guardian only logs what it would do
	$(call guardian_control,dry_run,true,actions are only logged)

guardian-live: ## Guardian takes real actions
	$(call guardian_control,dry_run,false,actions are REAL (rollback, restart, floor, slots, cache))

guardian-status: ## Show pause/dry-run and the guardian's latest decisions and actions
	@$(KUBECTL) -n guardian get configmap guardian-control -o jsonpath='guardian-control: paused={.data.paused} dry_run={.data.dry_run}{"\n"}'
	@$(KUBECTL) -n guardian logs deploy/guardian -c guardian --tail=500 2>/dev/null \
		| grep -E '"event": "(decision|action|skipped|prescale|control|error)"' | tail -n 8 \
		| sed -E 's/.*"time": "([^"]+)".*"event": "([^"]+)", "message": "([^"]*)".*/\1  \2  \3/' | cut -c1-160

##@ Demo

demo-reset: ## Restore a clean demo state in under 2 minutes (commit 51)
	$(call todo,51)
