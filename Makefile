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

define todo
	@echo "make $@: not implemented yet (added in commit $(1))" >&2; exit 1
endef

.PHONY: help versions \
        dev-up dev-down \
        lint test ci-clean \
        train \
        images push check-docker-user check-blocked \
        deploy-booking deploy-guardian smoke \
        vault-forward \
        guardian-pause guardian-resume guardian-dry-run guardian-live \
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

train: ## Train and gate the ML model (commit 48)
	$(call todo,48)

images: check-docker-user ## Build app (and guardian) images tagged $(TAG) and latest
	docker build -f app/Dockerfile \
		--build-arg APP_VERSION=$(TAG) \
		--label org.opencontainers.image.revision=$$(git rev-parse HEAD 2>/dev/null || echo unknown) \
		--label org.opencontainers.image.source=https://github.com/Manav9547/AIOps-Guardian \
		-t $(APP_IMAGE):$(TAG) -t $(APP_IMAGE):latest .
ifneq ($(wildcard guardian/Dockerfile),)
	docker build -f guardian/Dockerfile -t $(GUARD_IMAGE):$(TAG) -t $(GUARD_IMAGE):latest .
endif

# With DOCKERHUB_TOKEN set (Jenkins), logs in to a throwaway DOCKER_CONFIG that is
# deleted afterwards, so the token never stays on disk. Without it, uses your own
# `docker login`. Credentials come from Vault instead of Jenkins in commit 25.
push: check-docker-user ## Push $(TAG) and latest to Docker Hub (needs `docker login` or DOCKERHUB_TOKEN)
	@set -eu; \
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

check-docker-user:
	@if [ "$(DOCKER_USER)" = changeme ] || [ -z "$(DOCKER_USER)" ]; then \
		echo "Set DOCKER_USER to your Docker Hub username: make $(MAKECMDGOALS) DOCKER_USER=<user>" >&2; exit 1; \
	fi

check-blocked: ## Fail if $(TAG) is in booking/blocked-versions (commit 41)
	$(call todo,41)

##@ Deploy

deploy-booking: ## helm upgrade booking, keeping the live HPA floor (commit 21)
	$(call todo,21)

deploy-guardian: ## helm upgrade the separate guardian release (commit 39)
	$(call todo,39)

smoke: ## Post-deploy smoke test with k6 (commit 32)
	$(call todo,32)

vault-forward: ## Port-forward Vault to localhost:8200 (commit 25)
	$(call todo,25)

##@ Guardian control

guardian-pause: ## Stop all guardian actions within one cycle (commit 44)
	$(call todo,44)

guardian-resume: ## Resume guardian actions (commit 44)
	$(call todo,44)

guardian-dry-run: ## Guardian only logs what it would do (commit 44)
	$(call todo,44)

guardian-live: ## Guardian takes real actions (commit 44)
	$(call todo,44)

##@ Demo

demo-reset: ## Restore a clean demo state in under 2 minutes (commit 51)
	$(call todo,51)
